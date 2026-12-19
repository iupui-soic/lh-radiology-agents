"""#158: the workflow tells the worklist which step a study is at, not only that it archived.

Before this the worklist heard one thing after READY_FOR_READ: ARCHIVED, which comes after the ack
window. A signed STAT study read "to read" for up to an hour under Cat1, 24 hours under Cat2, and
for as long as it was held at the sign-off gate. Now each step a reader acts on is published:
AI_DRAFT_READY (the pre-sign draft was written), SIGNED, HELD (with the holding rule ids) and
AWAITING_ACK (with the deadline, re-published when an escalation opens a new clock). ARCHIVED stays
the #108 readState publish.

Two properties matter beyond the order:
- no step publish carries a readState: an older worklist-api reads ANY readState as "read", so a
  draft-ready publish there would sink a study nobody has read;
- a failed publish never fails the study.

Replay safety. Every publish is a new activity command, so each sits behind its own patch marker.
The fixtures are REAL histories recorded at the parent commit (origin/main 12841ae, before this
change) with this module's own fakes, one per population the change meets: an archived critical
study (draft, sign, an escalated ack), a study parked at AWAITING_RADIOLOGIST after its draft, and
one parked on the sign-off gate's first rung after its draft. Synthetic ids only. Re-record only if a
recorded shape legitimately changes, by calling `_record_fixtures()` at the parent commit.

Verified by re-introducing the bug: with any one `patched()` guard removed, the archived or the
in-gate replay fails (each guard is caught by at least one). The AWAITING_RADIOLOGIST replay cannot
catch the draft guard, by Temporal's design: replay matches a task's commands against the command
events recorded after it, and a history parked on a wait has none after the draft. That study would
run such a command late, as a live continuation when the sign arrives, so it is not at risk; the
fixture stays as the population check for everything before the draft.
"""
from __future__ import annotations

import asyncio
from time import monotonic
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("temporalio", reason="temporalio not installed")

from temporalio import activity  # noqa: E402
from temporalio.api.enums.v1 import EventType  # noqa: E402
from temporalio.client import WorkflowHistory  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, Worker  # noqa: E402

from orchestrator.state import TASK_QUEUE  # noqa: E402
from orchestrator.tests.test_ack_replay import _decoded_payloads  # noqa: E402
from orchestrator.workflow import FollowUpCheckWorkflow, StudyWorkflow  # noqa: E402

# Literal, not imported: the worklist renders these exact strings, and this module must also import
# at the parent commit, where the constants do not exist yet (see _record_fixtures).
DRAFT, SIGNED, HELD, AWAITING_ACK = "AI_DRAFT_READY", "SIGNED", "HELD", "AWAITING_ACK"
_MARKERS = ("step-state-draft-ready-v1", "step-state-signed-v1", "step-state-held-v1",
            "step-state-awaiting-ack-v1")

STUDY_CONTEXT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_steps",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc", "modality": "CR"},
    "patient": {"fhirPatientId": "Patient/1"},
    "order": {"fhirServiceRequestId": "ServiceRequest/sr-1"},
    "meta": {"traceId": "t", "emittedAt": "2026-11-28T00:00:00Z", "source": "test"},
}
ACK_MINUTES = 60
# What holds the study, and one INFO issue that does not.
HOLDING_ISSUES = [
    {"ruleId": "critical-comm-required", "severity": "FAIL", "message": "m", "location": "l"},
    {"ruleId": "impression-section-present", "severity": "WARN", "message": "m", "location": "l"},
    {"ruleId": "nodule-followup-missing", "severity": "INFO", "message": "m", "location": "l"},
]
_LADDER = [{"level": 1, "afterMinutes": 240, "targetRole": "reading-radiologist",
            "channels": ["in-app"], "urgency": "routine"}]

_STATE: dict = {}


def _reset(script: dict) -> None:
    _STATE.clear()
    _STATE.update(script=script, publishes=[], writes=[], calls=[], escalation_deadlines=[])


def _deadline_in(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


@activity.defn(name="call_agent_skill_activity")
async def _mock_call(agent: str, skill_id: str, payload: dict) -> dict:
    script = _STATE["script"]
    _STATE["calls"].append(skill_id)
    if skill_id == "triage.score":
        return {"priorityTier": "STAT", "priorityScore": 95}
    if skill_id == "interpretation.runTools":
        status = "COMPLETE" if script.get("draft") else "STUBBED"
        return {"findings": [{"toolId": "cxr-detect", "label": "pneumothorax", "status": status}],
                "overallStatus": status}
    if skill_id == "impression.generate":
        return {"impressionText": "Synthetic impression.", "criticalFlags": [], "recommendations": []}
    if skill_id == "report.verify":
        if script.get("held"):
            return {"verificationStatus": "FAIL", "requiresHumanReview": True, "issues": HOLDING_ISSUES}
        return {"verificationStatus": "PASS", "requiresHumanReview": False, "issues": []}
    if skill_id == "comms.dispatch":
        if not script.get("critical"):
            return {"dispatchStatus": "SENT", "channelResults": []}
        _STATE["dispatch_deadline"] = _deadline_in(ACK_MINUTES)
        return {"dispatchStatus": "SENT", "acrCategory": "Cat1", "communicationId": "c1",
                "taskId": "t1", "deadline": _STATE["dispatch_deadline"]}
    if skill_id == "comms.checkAck":
        escalations = _STATE["calls"].count("comms.escalate")
        if escalations >= (script.get("acked_after_escalations") or 0):
            return {"taskId": payload["taskId"], "ackStatus": "COMPLETED",
                    "deadline": _deadline_in(0), "overdue": False}
        return {"taskId": payload["taskId"], "ackStatus": "OVERDUE",
                "deadline": _deadline_in(0), "overdue": True}
    if skill_id == "comms.escalate":
        new_deadline = _deadline_in(ACK_MINUTES)
        _STATE["escalation_deadlines"].append(new_deadline)
        n = _STATE["calls"].count("comms.escalate")
        return {"escalated": True, "newCommunicationId": f"c{n + 1}", "newTaskId": f"t{n + 1}",
                "newDeadline": new_deadline}
    return {}


@activity.defn(name="publish_priority_activity")
async def _mock_publish_priority(workflow_id: str, study_instance_uid: str, triage: dict) -> None:
    return None


@activity.defn(name="publish_findings_activity")
async def _mock_publish_findings(workflow_id: str, study_instance_uid: str, ai_result: dict) -> None:
    return None


@activity.defn(name="publish_state_activity")
async def _mock_publish_state(workflow_id: str, study_instance_uid: str, read_state: str | None,
                              changed_at: str, step: str | None = None,
                              rule_ids: list | None = None, deadline: str | None = None,
                              ack_task_id: str | None = None) -> None:
    _STATE["publishes"].append({"readState": read_state, "step": step, "ruleIds": rule_ids,
                                "deadline": deadline, "changedAt": changed_at})
    if read_state is None and _STATE["script"].get("publish_fails"):
        raise RuntimeError("worklist-api unreachable")


@activity.defn(name="write_presign_impression_activity")
async def _mock_write_presign(service_request_ref: str, patient_ref: str, impression_text: str) -> str:
    _STATE["writes"].append(service_request_ref)
    if _STATE["script"].get("write_fails"):
        raise RuntimeError("fhir2 write down")
    return "presign-draft-1"


@activity.defn(name="escalate_activity")
async def _mock_escalate(workflow_id: str, reason: str, escalation: dict | None = None) -> dict:
    return {}


@activity.defn(name="load_escalation_policy_activity")
async def _mock_load_policy(tier: str | None) -> list[dict]:
    return _LADDER


@activity.defn(name="record_signoff_abandoned_activity")
async def _mock_record_abandoned(workflow_id: str, tier: str | None, pages: int) -> None:
    return None


@activity.defn(name="record_policy_failure_activity")
async def _mock_record_policy_failure(workflow_id: str, tier: str | None, reason: str,
                                      attempts: int) -> None:
    return None


@activity.defn(name="load_followup_policy_activity")
async def _mock_load_followup_policy() -> dict:
    return {}  # the follow-up check is off, its default


_ACTIVITIES = [_mock_call, _mock_publish_priority, _mock_publish_findings, _mock_publish_state,
               _mock_write_presign, _mock_escalate, _mock_load_policy, _mock_record_abandoned,
               _mock_record_policy_failure, _mock_load_followup_policy]


async def _wait_state(handle, target: str, timeout: float = 30.0) -> None:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if await handle.query(StudyWorkflow.current_state) == target:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"workflow never reached {target}")


async def _wait_on_gate_timer(handle, timeout: float = 30.0) -> None:
    """Parked means sitting on the gate's first rung timer, not merely having set the state."""
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        history = await handle.fetch_history()
        if any(e.event_type == EventType.EVENT_TYPE_TIMER_STARTED for e in history.events):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("never parked on the sign-off gate's timer")


def test_gate_timer_can_start_after_six_seconds(monkeypatch):
    elapsed = 0.0
    polls = 0

    async def advance_clock(seconds):
        nonlocal elapsed
        elapsed += seconds

    async def fetch_history():
        nonlocal polls
        polls += 1
        events = []
        if elapsed >= 7.0:
            events.append(SimpleNamespace(event_type=EventType.EVENT_TYPE_TIMER_STARTED))
        return SimpleNamespace(events=events)

    monkeypatch.setattr(f"{__name__}.monotonic", lambda: elapsed)
    monkeypatch.setattr(asyncio, "sleep", advance_clock)
    asyncio.run(_wait_on_gate_timer(SimpleNamespace(fetch_history=fetch_history)))
    assert 7.0 <= elapsed < 8.0
    assert polls > 300


async def _run(script: dict, wf_id: str, *, park_at: str | None = None, want_history: bool = False):
    """Drive one study. park_at stops at AWAITING_RADIOLOGIST or AWAITING_SIGNOFF and returns
    (None, history) with the workflow still open; want_history returns (result, history)."""
    _reset(script)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[StudyWorkflow],
                          activities=_ACTIVITIES, max_cached_workflows=0):
            handle = await env.client.start_workflow(
                StudyWorkflow.run, {**STUDY_CONTEXT, "workflowId": wf_id}, id=wf_id,
                task_queue=TASK_QUEUE)
            await _wait_state(handle, "AWAITING_RADIOLOGIST")
            if park_at == "AWAITING_RADIOLOGIST":
                return None, await handle.fetch_history()
            await handle.signal(StudyWorkflow.report_finalized,
                                {"diagnosticReportId": "DiagnosticReport/1"})
            if script.get("held"):
                await _wait_state(handle, "AWAITING_SIGNOFF")
                await _wait_on_gate_timer(handle)
                if park_at == "AWAITING_SIGNOFF":
                    return None, await handle.fetch_history()
                await handle.signal(StudyWorkflow.signoff_acknowledged,
                                    {"acknowledgedBy": "Practitioner/rad-1", "reason": "reviewed"})
            result = await handle.result()
            return (result, await handle.fetch_history()) if want_history else result


def _steps() -> list[dict]:
    return [p for p in _STATE["publishes"] if p["readState"] is None]


def _iso(value: str) -> str:
    return datetime.fromisoformat(value).isoformat()


# --- what a new study publishes ------------------------------------------------------


def test_a_critical_study_publishes_each_step_in_order():
    result = asyncio.run(_run({"draft": True, "critical": True, "acked_after_escalations": 1},
                              "wf-steps-critical"))
    assert result["finalState"] == "ARCHIVED"
    assert [p["step"] for p in _steps()] == [DRAFT, SIGNED, AWAITING_ACK, AWAITING_ACK]
    first_clock, escalated_clock = _steps()[2:]
    assert first_clock["deadline"] == _iso(_STATE["dispatch_deadline"])
    # The escalation opened a new clock on a new person; the time left follows it.
    assert escalated_clock["deadline"] == _iso(_STATE["escalation_deadlines"][0])
    assert all(p["changedAt"] for p in _steps())
    # ARCHIVED is still the one readState publish, and the last thing published.
    assert [p["readState"] for p in _STATE["publishes"] if p["readState"]] == ["ARCHIVED"]
    assert _STATE["publishes"][-1]["readState"] == "ARCHIVED"


def test_no_step_publish_ever_carries_a_read_state():
    """An older worklist-api reads any readState as "read": a draft-ready step there would sink a
    study nobody has read. Steps travel in `state` alone; readState is set only at ARCHIVED."""
    asyncio.run(_run({"draft": True, "critical": True, "acked_after_escalations": 0},
                     "wf-steps-readstate"))
    assert [p["step"] for p in _steps()] == [DRAFT, SIGNED, AWAITING_ACK]
    assert all(p["readState"] is None for p in _STATE["publishes"] if p["step"])
    assert all(p["step"] is None for p in _STATE["publishes"] if p["readState"])


def test_a_held_study_publishes_the_rules_that_hold_it_and_ids_only():
    result = asyncio.run(_run({"held": True}, "wf-steps-held"))
    assert result["finalState"] == "ARCHIVED"
    assert [p["step"] for p in _steps()] == [SIGNED, HELD]
    # WARN and FAIL hold the study; INFO does not. Ids only: never a message, which can quote the
    # report, nor a location.
    assert _steps()[1]["ruleIds"] == ["critical-comm-required", "impression-section-present"]


def test_no_draft_step_when_no_draft_was_written():
    asyncio.run(_run({"draft": True, "write_fails": True}, "wf-steps-write-failed"))
    assert _STATE["writes"], "the pre-sign write was attempted"
    assert [p["step"] for p in _steps()] == [SIGNED]


def test_no_draft_step_when_there_was_nothing_to_draft():
    asyncio.run(_run({}, "wf-steps-no-finding"))
    assert _STATE["writes"] == []
    assert [p["step"] for p in _steps()] == [SIGNED]


def test_a_worklist_that_rejects_every_step_never_fails_the_study():
    result = asyncio.run(_run({"draft": True, "critical": True, "acked_after_escalations": 0,
                               "publish_fails": True}, "wf-steps-worklist-down"))
    assert result["finalState"] == "ARCHIVED"
    assert result["ack"]["ackStatus"] == "COMPLETED"
    assert {p["step"] for p in _steps()} == {DRAFT, SIGNED, AWAITING_ACK}   # tried, and dropped


# --- studies already in flight when this deploys --------------------------------------

_FIXTURES = Path(__file__).parent / "fixtures"
_ARCHIVED = _FIXTURES / "steps_pre158_archived_history.json"
_AT_READ = _FIXTURES / "steps_pre158_awaiting_read_history.json"
_IN_GATE = _FIXTURES / "steps_pre158_in_gate_history.json"


def _events(path: Path) -> list[dict]:
    return json.loads(path.read_text())["events"]


def test_the_fixtures_predate_the_markers_and_reach_every_publish_point():
    """Guard the guard: each replay below proves something only if its history carries none of the
    new markers and really walked the points the new commands sit on."""
    for path in (_ARCHIVED, _AT_READ, _IN_GATE):
        raw = path.read_text()
        assert not [m for m in _MARKERS if m in raw], path.name
        assert "write_presign_impression_activity" in raw, path.name        # the draft point

    archived = json.loads(_ARCHIVED.read_text())
    assert archived["events"][-1]["eventType"] == "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED"
    payloads = _decoded_payloads(archived)
    assert "comms.checkAck" in payloads and "comms.escalate" in payloads   # clock + re-published clock

    at_read = _events(_AT_READ)
    assert at_read[-1]["eventType"] != "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED"
    assert "report_finalized" not in _AT_READ.read_text()                 # still waiting on the sign

    in_gate = _events(_IN_GATE)
    assert in_gate[-1]["eventType"] != "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED"
    assert "report_finalized" in _IN_GATE.read_text()
    assert any(e["eventType"] == "EVENT_TYPE_TIMER_STARTED" for e in in_gate)   # parked on a rung


@pytest.mark.parametrize("fixture", [_ARCHIVED, _AT_READ, _IN_GATE],
                         ids=["archived", "awaiting-read", "in-gate"])
def test_a_pre158_history_still_replays(fixture):
    history = WorkflowHistory.from_json(fixture.stem, json.loads(fixture.read_text()))
    asyncio.run(Replayer(workflows=[StudyWorkflow, FollowUpCheckWorkflow]).replay_workflow(history))


def _record_fixtures(out_dir: Path = _FIXTURES) -> None:
    """Re-record the three fixtures. Run this module's copy at the PARENT commit of the change
    under test, never at the change itself: the point is a history without the new commands.
    Worker identity is `pid@hostname` in every event, so it is replaced: a committed fixture must
    not carry the recording machine's name (replay never reads it)."""
    async def record():
        _, archived = await _run({"draft": True, "critical": True, "acked_after_escalations": 1},
                                 "wf-pre158-archived", want_history=True)
        _, at_read = await _run({"draft": True}, "wf-pre158-awaiting-read",
                                park_at="AWAITING_RADIOLOGIST")
        _, in_gate = await _run({"held": True, "draft": True}, "wf-pre158-in-gate",
                                park_at="AWAITING_SIGNOFF")
        for path, history in ((_ARCHIVED, archived), (_AT_READ, at_read), (_IN_GATE, in_gate)):
            (out_dir / path.name).write_text(
                re.sub(r'"identity": "[^"]*"', '"identity": "recorder@test"', history.to_json()))

    asyncio.run(record())
