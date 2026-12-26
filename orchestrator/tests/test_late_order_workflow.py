"""The workflow of a study that arrived without its order (see test_late_order.py).

It asks the RIS again while it waits for its read, and runs the pre-read steps a second time once it
has the order. If the report is signed first, it asks once more and then goes on, with or without.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from time import monotonic

import pytest

pytest.importorskip("temporalio", reason="temporalio not installed")
from temporalio import activity  # noqa: E402
from temporalio.client import WorkflowHistory  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, Worker  # noqa: E402

from orchestrator.state import TASK_QUEUE, UNRESOLVED_PATIENT  # noqa: E402
from orchestrator.tests.test_ack_replay import _decoded_payloads  # noqa: E402
from orchestrator.workflow import FollowUpCheckWorkflow, StudyWorkflow  # noqa: E402

# Recorded with this file's fakes on the commit before the lookup existed: an archived study that
# arrived without its order. Synthetic ids only.
_PRE_LOOKUP_HISTORY = Path(__file__).parent / "fixtures" / "late_order_before_lookup_history.json"

CONTEXT = {
    "schemaVersion": "1.0.0",
    "workflowId": "wf_late",
    "study": {"studyInstanceUID": "1.2.3", "accessionNumber": "ACC-1", "orthancStudyId": "abc123",
              "modality": "CR"},
    "patient": {"fhirPatientId": UNRESOLVED_PATIENT},
    "order": {},
    "meta": {"traceId": "t", "emittedAt": "2026-01-02T00:00:00Z", "source": "test"},
}
FOUND = {"patient": {"fhirPatientId": "Patient/p1"},
         "order": {"fhirServiceRequestId": "ServiceRequest/o1", "priority": "stat"}}
REPORT = {"diagnosticReportId": "DiagnosticReport/r1", "status": "final"}
DOWN = "down"


class _World:
    """The fakes of one run. `ris` holds the RIS's answers in order; its last one repeats."""

    def __init__(self, ris, fail_again=()):
        self.ris, self.fail_again = list(ris), set(fail_again)
        self.lookups, self.calls, self.published, self.drafts = 0, [], [], []

    def payloads(self, skill):
        return [p for s, p in self.calls if s == skill]

    def orders(self, skill):
        return [p["studyContext"]["order"].get("fhirServiceRequestId") for p in self.payloads(skill)]

    def activities(self):
        world = self

        @activity.defn(name="find_order_activity")
        async def find_order(workflow_id: str, accession: str) -> dict | None:
            assert (workflow_id, accession) == ("wf_late", "ACC-1")
            world.lookups += 1
            answer = world.ris.pop(0) if len(world.ris) > 1 else world.ris[0]
            if answer == DOWN:
                raise RuntimeError("the RIS is down")
            return answer

        @activity.defn(name="call_agent_skill_activity")
        async def call_agent(agent: str, skill: str, payload: dict) -> dict:
            has_order = bool(payload["studyContext"]["order"])
            if has_order and skill in world.fail_again:
                raise RuntimeError(f"{agent} is down")
            world.calls.append((skill, payload))
            if skill == "triage.score":
                return {"priorityTier": "STAT" if has_order else "ROUTINE",
                        "priorityScore": 90 if has_order else 40}
            if skill == "interpretation.runTools":
                return {"findings": [{"toolId": "t", "label": "l", "status": "COMPLETE"}],
                        "overallStatus": "COMPLETE", "withOrder": has_order}
            if skill == "impression.generate":
                return {"impressionText": "draft"}
            if skill == "report.verify":
                return {"verificationStatus": "PASS", "requiresHumanReview": False, "issues": []}
            return {"withOrder": has_order}

        @activity.defn(name="publish_priority_activity")
        async def publish_priority(workflow_id: str, study_uid: str, triage: dict) -> None:
            world.published.append(triage["priorityTier"])

        @activity.defn(name="publish_findings_activity")
        async def publish_findings(workflow_id: str, study_uid: str, ai: dict) -> None:
            world.published.append(ai["withOrder"])

        @activity.defn(name="publish_state_activity")
        async def publish_state(workflow_id: str, study_uid: str, read_state: str | None,
                                changed_at: str, step: str | None = None, rule_ids: list | None = None,
                                deadline: str | None = None, ack_task_id: str | None = None) -> None:
            return None

        @activity.defn(name="write_presign_impression_activity")
        async def write_draft(order_ref: str, patient_ref: str, text: str) -> str:
            world.drafts.append((order_ref, patient_ref))
            return "draft-1"

        return [find_order, call_agent, publish_priority, publish_findings, publish_state, write_draft]


async def _until(done, timeout: float = 30.0) -> None:
    deadline = monotonic() + timeout
    while not done():
        assert monotonic() < deadline, "the workflow never got there"
        await asyncio.sleep(0.02)


def _run(world, workflow_id, *, sign_when, context=CONTEXT):
    """One study to its end. The report is signed as soon as `sign_when()` is true."""
    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[StudyWorkflow],
                              activities=world.activities(), max_cached_workflows=0):
                handle = await env.client.start_workflow(
                    StudyWorkflow.run, context, id=workflow_id, task_queue=TASK_QUEUE)
                await _until(sign_when)
                await handle.signal(StudyWorkflow.report_finalized, REPORT)
                result = await handle.result()
                return result, _decoded_payloads(json.loads((await handle.fetch_history()).to_json()))
    return asyncio.run(scenario())


def test_the_pre_read_runs_again_once_the_ris_is_back():
    world = _World([DOWN, DOWN, FOUND])
    result, _ = _run(world, "wf-late-outage", sign_when=lambda: world.drafts)
    assert world.lookups == 3
    # First without the order, as before, and then a second time with it.
    for skill in ("triage.score", "ehr.assembleContext", "interpretation.runTools"):
        assert world.orders(skill) == [None, "ServiceRequest/o1"]
    assert world.published == ["ROUTINE", False, "STAT", True]
    assert world.drafts == [("ServiceRequest/o1", "Patient/p1")]
    # Everything after the sign has the order and the second answers.
    verify, = world.payloads("report.verify")
    assert verify["ehrContext"] == {"withOrder": True} and verify["aiFindings"]["withOrder"] is True
    dispatch, = world.payloads("comms.dispatch")
    assert dispatch["studyContext"]["patient"] == FOUND["patient"]
    assert dispatch["studyContext"]["order"] == FOUND["order"]
    assert result["finalState"] == "ARCHIVED" and result["triage"]["priorityTier"] == "STAT"


def test_a_signed_report_is_not_held_up_by_a_ris_that_never_answers():
    world = _World([DOWN])
    result, _ = _run(world, "wf-late-never", sign_when=lambda: world.lookups >= 1)
    assert result["finalState"] == "ARCHIVED"
    assert world.orders("comms.dispatch") == [None] and world.drafts == []
    assert world.orders("triage.score") == [None]


def test_an_order_entered_after_the_images_is_found_when_the_report_is_signed():
    """The RIS had no such order while the study waited. By the sign it has, and the result must go
    to the physician who ordered the study. There is no draft for a report that is already signed."""
    world = _World([None, FOUND])
    result, _ = _run(world, "wf-late-entered", sign_when=lambda: world.lookups >= 1)
    assert world.lookups == 2
    assert world.orders("comms.dispatch") == ["ServiceRequest/o1"] and world.drafts == []
    assert result["triage"]["priorityTier"] == "STAT"


def test_a_step_that_fails_the_second_time_keeps_its_first_answer():
    world = _World([FOUND], fail_again={"triage.score", "ehr.assembleContext"})
    result, _ = _run(world, "wf-late-partial", sign_when=lambda: world.drafts)
    assert result["triage"]["priorityTier"] == "ROUTINE"
    verify, = world.payloads("report.verify")
    assert verify["ehrContext"] == {"withOrder": False} and verify["aiFindings"]["withOrder"] is True


@pytest.mark.parametrize("name,context", [
    ("has-its-order", {**CONTEXT, **FOUND}),
    ("no-accession", {**CONTEXT, "study": {**CONTEXT["study"], "accessionNumber": None}}),
])
def test_other_studies_ask_nothing_and_their_history_is_unchanged(name, context):
    world = _World([FOUND])
    result, payloads = _run(world, f"wf-late-{name}", context=context,
                            sign_when=lambda: world.payloads("impression.generate"))
    assert result["finalState"] == "ARCHIVED"
    assert world.lookups == 0 and len(world.payloads("triage.score")) == 1
    assert "presign-impression-v1" in payloads and "late-order" not in payloads


def test_a_study_archived_before_the_lookup_existed_still_replays():
    """Closed histories are replayed (a query, a reset). This one has a study without its order and
    no lookup in it, so without the two markers the replay finds commands it never recorded."""
    history = json.loads(_PRE_LOOKUP_HISTORY.read_text())
    payloads = _decoded_payloads(history)
    assert UNRESOLVED_PATIENT in payloads and "ACC-1" in payloads
    assert "presign-impression-v1" in payloads and "late-order" not in payloads
    assert history["events"][-1]["eventType"] == "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED"
    asyncio.run(Replayer(workflows=[StudyWorkflow, FollowUpCheckWorkflow]).replay_workflow(
        WorkflowHistory.from_json("wf-late-before", history)))
