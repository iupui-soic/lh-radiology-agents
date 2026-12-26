"""#182: an acknowledgement wakes the ack wait, so the worklist row moves when the referrer answers.

The ack loop (#52) slept until the deadline and only then asked the ledger. An acknowledgement at
minute 5 of a Cat2 window left the row reading "Critical result sent, ack due in 23 h 55 min" for
the rest of the day, and red for up to a minute at the deadline. Now the ack page's report arrives as
the `critical_result_acknowledged` signal and wakes the wait. The workflow still asks the ledger
through comms.checkAck, so the ledger stays the source of truth.

Driven on a real Temporal (time-skipping), because what is under test is WHEN the ledger is asked.
The environment only skips time while a test waits for the result or sleeps it, so a comms.checkAck
that shows up after the signal and before either of those was asked early: the wait woke.

The replay test at the end uses a history recorded at 5cdb781 (main before this change) with the
same fakes: a critical result whose Task the ack page reported acknowledged during the wait. That
code had no handler, so it slept through the signal to the deadline. Replayed with the wake and no
`patched()` guard, the signal would cancel a timer the history saw fire. Re-record with
`_record_fixtures()` from a worktree at the parent commit.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("temporalio", reason="temporalio not installed")

from temporalio import activity  # noqa: E402
from temporalio.client import WorkflowHistory  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, Worker  # noqa: E402

from orchestrator.state import TASK_QUEUE  # noqa: E402
from orchestrator.workflow import StudyWorkflow  # noqa: E402

_FIXTURES = Path(__file__).parent / "fixtures"
_PRE182_HISTORY = _FIXTURES / "ack_pre182_signalled_history.json"
_SIGNAL = "critical_result_acknowledged"
_MARKER = "ack-wake-on-acknowledged-v1"

STUDY_CONTEXT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_wake",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc", "modality": "CT"},
    "patient": {"fhirPatientId": "Patient/1"}, "order": {},
    "meta": {"traceId": "t", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
}
ACK_MINUTES = 60
_STATE: dict = {}


def _reset(**script) -> None:
    _STATE.clear()
    _STATE.update(script)
    _STATE["calls"] = []          # (skill, taskId) in order
    _STATE["published"] = []      # the ack Task each AWAITING_ACK publish carried
    _STATE["deadlines"] = {}      # taskId -> deadline, in the environment's time


def _deadline_in(minutes: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(minutes=minutes)


@activity.defn(name="call_agent_skill_activity")
async def _mock_call(agent: str, skill_id: str, payload: dict) -> dict:
    if skill_id == "report.verify":
        return {"verificationStatus": "PASS", "requiresHumanReview": False, "issues": []}
    if skill_id == "triage.score":
        return {"priorityTier": "ROUTINE", "priorityScore": 50}
    if skill_id == "comms.dispatch":
        deadline = _deadline_in(ACK_MINUTES)
        _STATE["deadlines"]["t1"] = deadline
        return {"dispatchStatus": "SENT", "acrCategory": "Cat1", "communicationId": "c1",
                "taskId": "t1", "deadline": deadline.isoformat(),
                "recipient": "Practitioner/ordering"}
    if skill_id == "comms.checkAck":
        task_id = payload["taskId"]
        _STATE["calls"].append(("comms.checkAck", task_id))
        n = sum(1 for s, t in _STATE["calls"] if s == "comms.checkAck" and t == task_id)
        deadline = _STATE["deadlines"][task_id].isoformat()
        if task_id in _STATE.get("acked", ()) and n > _STATE.get("unconfirmed_checks", 0):
            answer = {"disposition": _STATE["answer"]} if "answer" in _STATE else {}
            return {"taskId": task_id, "ackStatus": "COMPLETED", "deadline": deadline,
                    "overdue": False, **answer}
        if n <= _STATE.get("unconfirmed_checks", 0):
            # The ledger does not (yet) bear the report out, and the window is still open.
            return {"taskId": task_id, "ackStatus": "REQUESTED", "deadline": deadline,
                    "overdue": False}
        return {"taskId": task_id, "ackStatus": "OVERDUE", "deadline": deadline, "overdue": True}
    if skill_id == "comms.escalate":
        task_id = payload["taskId"]
        _STATE["calls"].append(("comms.escalate", task_id))
        new = f"t{int(task_id[1:]) + 1}"
        # Well past the time the test skipped to reach the escalation, so on-call's window is open.
        deadline = _deadline_in(10 * ACK_MINUTES)
        _STATE["deadlines"][new] = deadline
        return {"escalated": True, "newCommunicationId": "c" + new[1:], "newTaskId": new,
                "newDeadline": deadline.isoformat()}
    return {"ok": True}


@activity.defn(name="publish_priority_activity")
async def _mock_publish(workflow_id: str, study_instance_uid: str, triage: dict) -> None:
    return None


@activity.defn(name="publish_findings_activity")
async def _mock_publish_findings(workflow_id: str, study_instance_uid: str, ai_result: dict) -> None:
    return None


@activity.defn(name="publish_state_activity")
async def _mock_publish_state(
    workflow_id: str, study_instance_uid: str, read_state: str | None, changed_at: str,
    step: str | None = None, rule_ids: list | None = None, deadline: str | None = None,
    ack_task_id: str | None = None,
) -> None:
    if step == "AWAITING_ACK":
        _STATE["published"].append(ack_task_id)


@activity.defn(name="escalate_activity")
async def _mock_escalate(workflow_id: str, reason: str, escalation: dict | None = None) -> None:
    return None


@activity.defn(name="load_escalation_policy_activity")
async def _mock_load_policy(tier: str | None) -> list[dict]:
    return [{"level": 1, "afterMinutes": 240, "targetRole": "reading-radiologist",
             "channels": ["in-app"], "urgency": "routine"}]


@activity.defn(name="load_followup_policy_activity")
async def _mock_load_followup_policy() -> dict:
    return {}  # the follow-up check is off, as by default


_ACTIVITIES = [_mock_call, _mock_publish, _mock_publish_findings, _mock_publish_state,
               _mock_escalate, _mock_load_policy, _mock_load_followup_policy]


async def _until_published(n: int) -> None:
    """Until the workflow has published its n-th AWAITING_ACK step, i.e. it is in that wait."""
    for _ in range(500):
        if len(_STATE["published"]) >= n:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"AWAITING_ACK publish {n} never came: {_STATE['published']}")


async def _checks_without_time_passing(settle: float = 1.0) -> list:
    """The ledger reads made while no time is skipped: give the workflow `settle` seconds of real
    time to react to a signal, then return what it asked."""
    await asyncio.sleep(settle)
    return list(_STATE["calls"])


async def _run(wf_id: str, scenario, want_history: bool = False):
    """Start a critical study, sign it, run `scenario(env, handle)`, then wait for the result (which
    lets the environment skip time). Returns the result and the environment's time at the end, and
    the history if asked."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[StudyWorkflow],
                          activities=_ACTIVITIES):
            handle = await env.client.start_workflow(
                StudyWorkflow.run, STUDY_CONTEXT, id=wf_id, task_queue=TASK_QUEUE)
            await handle.signal(StudyWorkflow.report_finalized,
                                {"diagnosticReportId": "DiagnosticReport/1"})
            await scenario(env, handle)
            result = await handle.result()
            finished = await env.get_current_time()
            if want_history:
                return result, finished, await handle.fetch_history()
            return result, finished


async def _ack(handle, task_id: str) -> None:
    await handle.signal(_SIGNAL, {"taskId": task_id})


# --- the referrer answers inside the window ------------------------------------------------------


def test_an_ack_wakes_the_wait_and_the_study_archives_before_the_deadline():
    _reset(acked={"t1"}, answer="patient-contacted")

    seen: dict = {}

    async def scenario(env, handle):
        await _until_published(1)
        await _ack(handle, "t1")
        seen["early"] = await _checks_without_time_passing()

    result, _ = asyncio.run(_run("wf-wake-early", scenario))

    assert seen["early"] == [("comms.checkAck", "t1")]  # asked before any time passed: woke
    assert result["finalState"] == "ARCHIVED"
    assert result["ack"] == {"ackStatus": "COMPLETED", "taskId": "t1", "escalations": 0,
                             "disposition": "patient-contacted"}  # the answer comes along (#139)
    assert _STATE["calls"] == [("comms.checkAck", "t1")]
    assert _STATE["published"] == ["t1"]              # the worklist was told which Task to map


def test_an_ack_for_a_task_the_clock_is_not_on_does_not_wake_it():
    _reset(acked={"t1"})

    seen: dict = {}

    async def scenario(env, handle):
        await _until_published(1)
        await _ack(handle, "t0")
        seen["early"] = await _checks_without_time_passing()

    result, finished = asyncio.run(_run("wf-wake-other", scenario))

    assert seen["early"] == []                        # still asleep
    assert result["ack"] == {"ackStatus": "COMPLETED", "taskId": "t1", "escalations": 0}
    assert _STATE["calls"] == [("comms.checkAck", "t1")]
    assert finished >= _STATE["deadlines"]["t1"]     # asked at the deadline, as before #182


def test_a_report_the_ledger_does_not_bear_out_waits_out_the_window_and_wakes_once():
    """The ledger is the source of truth. A report it does not bear out costs one early read, and
    a second report for the same Task does not wake the wait again."""
    _reset(acked={"t1"}, unconfirmed_checks=1)

    seen: dict = {}

    async def scenario(env, handle):
        await _until_published(1)
        await _ack(handle, "t1")
        seen["first"] = await _checks_without_time_passing()
        await _ack(handle, "t1")
        seen["second"] = await _checks_without_time_passing()

    result, finished = asyncio.run(_run("wf-wake-unconfirmed", scenario))

    assert seen["first"] == [("comms.checkAck", "t1")]    # woke once and asked
    assert seen["second"] == [("comms.checkAck", "t1")]   # the same report again: still asleep
    assert result["ack"] == {"ackStatus": "COMPLETED", "taskId": "t1", "escalations": 0}
    assert _STATE["calls"] == [("comms.checkAck", "t1"), ("comms.checkAck", "t1")]
    assert finished >= _STATE["deadlines"]["t1"]          # the second read is the deadline's


# --- the referrer answers after the escalation ---------------------------------------------------


def test_a_late_ack_after_the_escalation_leaves_the_clock_on_call_and_on_calls_ack_wakes_it():
    """An escalated Task keeps FAILED after a late ack (#128), and the escalation stands: on-call
    stays responsible, so the row keeps on-call's clock. The referrer's late ack is on t1 while the
    wait is on t2, so it does not wake it. On-call's ack on t2 does."""
    _reset(acked={"t2"})

    seen: dict = {}
    escalated = [("comms.checkAck", "t1"), ("comms.escalate", "t1")]

    async def scenario(env, handle):
        await _until_published(1)
        await env.sleep(timedelta(minutes=ACK_MINUTES + 2))   # t1's window runs out
        await _until_published(2)                             # the escalation moved the clock
        await _ack(handle, "t1")
        seen["referrer"] = await _checks_without_time_passing()
        await _ack(handle, "t2")
        seen["on_call"] = await _checks_without_time_passing()

    result, _ = asyncio.run(_run("wf-wake-late", scenario))

    assert _STATE["published"] == ["t1", "t2"]
    assert seen["referrer"] == escalated                      # the late ack on t1: still asleep
    assert seen["on_call"] == escalated + [("comms.checkAck", "t2")]   # on-call's ack woke it
    assert result["ack"] == {"ackStatus": "COMPLETED", "taskId": "t2", "escalations": 1}
    assert _STATE["calls"] == escalated + [("comms.checkAck", "t2")]


# --- replay: a history recorded before #182 -------------------------------------------------------


def _decoded_payloads(history: dict) -> str:
    out: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            data = node.get("data")
            if isinstance(data, str) and node.keys() & {"metadata", "data"}:
                try:
                    out.append(base64.b64decode(data).decode("utf-8", "replace"))
                except Exception:  # noqa: BLE001
                    pass
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(history)
    return "".join(out)


def test_the_pre182_fixture_has_no_marker_and_slept_through_a_reported_ack():
    """Guard the replay test: the fixture must predate the marker, carry the signal, and show the
    old behaviour, a timer that FIRED after the signal. Without the signal the wake would never
    change a command, and the replay would pass with or without the guard."""
    history = json.loads(_PRE182_HISTORY.read_text())
    assert _MARKER not in _decoded_payloads(history)
    events = history["events"]
    kinds = [e["eventType"] for e in events]
    signalled = [i for i, e in enumerate(events)
                 if e["eventType"] == "EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED"
                 and e["workflowExecutionSignaledEventAttributes"]["signalName"] == _SIGNAL]
    assert signalled, "the fixture carries no critical_result_acknowledged signal"
    assert "EVENT_TYPE_TIMER_FIRED" in kinds[signalled[0]:]
    assert "EVENT_TYPE_TIMER_CANCELED" not in kinds
    assert kinds[-1] == "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED"


def test_a_pre182_history_with_a_reported_ack_replays_under_the_marker():
    """Checked by taking the guard out: with the wake unconditional, this replay fails. The wake
    cancels the timer, and Temporal rejects the TimerFired the history recorded for it."""
    async def replay():
        await Replayer(workflows=[StudyWorkflow]).replay_workflow(
            WorkflowHistory.from_json("wf-pre182-signalled", json.loads(_PRE182_HISTORY.read_text())))

    asyncio.run(replay())


def _record_fixtures(out_dir: Path = _FIXTURES) -> None:
    """Record the pre-#182 fixture. Run from a worktree at the parent commit, where the workflow has
    no handler for the signal (so it is sent by name) and sleeps to the deadline. Worker identity
    is `pid@hostname`, so it is replaced: a committed fixture must not carry the machine's name."""
    _reset(acked={"t1"})

    async def scenario(env, handle):
        await _until_published(1)
        await handle.signal(_SIGNAL, {"taskId": "t1"})

    async def record():
        _, _, history = await _run("wf-pre182-signalled", scenario, want_history=True)
        (out_dir / _PRE182_HISTORY.name).write_text(
            re.sub(r'"identity": "[^"]*"', '"identity": "recorder@test"', history.to_json()))

    asyncio.run(record())


if __name__ == "__main__":
    _record_fixtures()
