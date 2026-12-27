"""The key that names one hand-off of a result to the Communications Agent (#232).

The agent returns what it wrote before when it sees the same key again, so two things matter here: a
retry carries the key of the first try, and a study that is read again carries a new one.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

pytest.importorskip("temporalio", reason="temporalio not installed")
from temporalio import activity  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from orchestrator.state import TASK_QUEUE  # noqa: E402
from orchestrator.workflow import StudyWorkflow  # noqa: E402

_CONTRACT = Path(__file__).resolve().parents[2] / "contracts" / "skills" / "comms.dispatch.schema.json"
_INPUT = Draft202012Validator(json.loads(_CONTRACT.read_text())["$defs"]["input"])

CONTEXT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_key",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc", "modality": "CR"},
    "patient": {"fhirPatientId": "Patient/1"},
    "order": {"fhirServiceRequestId": "ServiceRequest/1"},
    "meta": {"traceId": "t", "emittedAt": "2026-01-02T00:00:00Z", "source": "test"},
}


def _activities(sent: list, lost_answers: int):
    """Every agent answers at once, except that the first `lost_answers` dispatches fail after the
    agent was called, the way a lost answer looks to the workflow."""
    @activity.defn(name="call_agent_skill_activity")
    async def call_agent(agent: str, skill: str, payload: dict) -> dict:
        if skill == "comms.dispatch":
            sent.append(payload)
            if len(sent) <= lost_answers:
                raise RuntimeError("the answer was lost")
        if skill == "triage.score":
            return {"priorityTier": "ROUTINE", "priorityScore": 50}
        if skill == "report.verify":
            return {"verificationStatus": "PASS", "requiresHumanReview": False, "issues": []}
        return {"ok": True}

    @activity.defn(name="publish_priority_activity")
    async def publish_priority(workflow_id: str, study_uid: str, triage: dict) -> None:
        return None

    @activity.defn(name="publish_findings_activity")
    async def publish_findings(workflow_id: str, study_uid: str, ai: dict) -> None:
        return None

    @activity.defn(name="publish_state_activity")
    async def publish_state(workflow_id: str, study_uid: str, read_state: str | None, changed_at: str,
                            step: str | None = None, rule_ids: list | None = None,
                            deadline: str | None = None, ack_task_id: str | None = None) -> None:
        return None

    return [call_agent, publish_priority, publish_findings, publish_state]


def _read_study(times: int = 1, lost_answers: int = 0) -> tuple[list, list]:
    """The study read `times` times under one workflow id: (dispatch payloads, run ids)."""
    sent, runs = [], []

    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[StudyWorkflow],
                              activities=_activities(sent, lost_answers), max_cached_workflows=0):
                for _ in range(times):
                    handle = await env.client.start_workflow(
                        StudyWorkflow.run, CONTEXT, id="wf_key", task_queue=TASK_QUEUE)
                    runs.append(handle.first_execution_run_id)
                    await handle.signal(StudyWorkflow.report_finalized,
                                        {"diagnosticReportId": "DiagnosticReport/1"})
                    assert (await handle.result())["finalState"] == "ARCHIVED"
    asyncio.run(scenario())
    return sent, runs


def test_the_dispatch_names_itself_by_its_run_and_its_number():
    (payload,), (run,) = _read_study()
    assert payload["dispatchKey"] == f"{run}/1"
    _INPUT.validate(payload)


def test_a_retry_carries_the_key_of_the_first_try():
    sent, _ = _read_study(lost_answers=2)
    assert len(sent) == 3 and sent[0] == sent[1] == sent[2]


def test_a_study_read_again_under_the_same_workflow_id_has_a_new_key():
    """Its result has to go out again, so the agent must not take it for a repeat."""
    sent, runs = _read_study(times=2)
    assert len(set(runs)) == 2
    assert [p["dispatchKey"] for p in sent] == [f"{run}/1" for run in runs]
