"""#183: an addendum that lands after verification passed, while the study is still open, reaches a
human instead of being dropped.

`report_addended` stores a corrected report in `_report_addendum`, and before this only the sign-off
gate ever read it. A study that passed verification went on to COMMUNICATE, waited for the ack (up
to a day under Cat2) and archived with the report as first signed. Meanwhile the RIS poller had
counted the signal as delivered, so the post-archive dead letter (#66) never fired either. Now the
workflow looks for a pending addendum when the VERIFY loop is done and again before it finishes, and
dead-letters what it finds with the post-archive kind, so a human re-verifies it. The result says
what happened to every addendum, including one the gate re-verified.

Replay safety. Each check adds an activity command, so each has its own patch marker. The fixtures
are REAL histories recorded at the parent commit (upstream main 1b8f3e5) with this module's fakes,
one per window: an addendum during verify that then passed, and one during the ack wait. Both
archived, so they cover the closed histories a query or a reset replays. Synthetic ids only.
Re-record only if a recorded shape legitimately changes, by calling `_record_fixtures()` at the
parent commit. With either `patched()` guard removed, the matching replay fails.

#211 step 1. An addendum that lands during IMPRESSION or during a verify that passes is now adopted
and re-verified before the dispatch, so the dispatch carries the corrected report and the
`before-communicate` dead letter only fires on a history recorded without the #211 marker. The
third fixture is such a history, recorded at upstream main 2f52b4c with the same fakes: the
addendum landed during the verify that passed, and the #183 dead letter was written. With the #211
guard removed, its replay fails.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic

import pytest

pytest.importorskip("temporalio", reason="temporalio not installed")

from temporalio import activity  # noqa: E402
from temporalio.client import WorkflowHistory  # noqa: E402
from temporalio.exceptions import ApplicationError  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, Worker  # noqa: E402

from orchestrator.state import TASK_QUEUE  # noqa: E402
from orchestrator.tests.test_ack_replay import _decoded_payloads  # noqa: E402
from orchestrator.workflow import FollowUpCheckWorkflow, StudyWorkflow  # noqa: E402

# Literal, not imported: this module must also import at the parent commit, where they do not exist
# yet (see _record_fixtures).
_MARKERS = ("addendum-after-verify-v1", "addendum-before-archive-v1")
_REVERIFY_MARKER = "addendum-reverify-before-communicate-v1"
_RECORD_ACTIVITY = "record_unverified_addendum_activity"

STUDY_CONTEXT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_addendum",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc", "modality": "CT"},
    "patient": {"fhirPatientId": "Patient/1"}, "order": {},
    "meta": {"traceId": "t", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
}
FINAL = {"diagnosticReportId": "DiagnosticReport/1", "status": "final",
         "lastUpdatedCursor": "2026-07-01T10:00:00Z"}
AMENDED = {"diagnosticReportId": "DiagnosticReport/1", "status": "amended",
           "lastUpdatedCursor": "2026-07-01T10:20:00Z"}
AMENDED_AGAIN = {"diagnosticReportId": "DiagnosticReport/1", "status": "amended",
                 "lastUpdatedCursor": "2026-07-01T10:40:00Z"}

_STATE: dict = {}


def _reset(script: dict) -> None:
    _STATE.clear()
    _STATE["script"] = script
    _STATE["calls"] = []          # skill ids, in order
    _STATE["verify_reports"] = []
    _STATE["impression_reports"] = []
    _STATE["dispatch_reports"] = []
    _STATE["recorded"] = []       # what the dead-letter activity was asked to record
    _STATE["verify_started"] = asyncio.Event()
    _STATE["release_verify"] = asyncio.Event()
    _STATE["impression_started"] = asyncio.Event()
    _STATE["release_impression"] = asyncio.Event()


def _deadline_in(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


@activity.defn(name="call_agent_skill_activity")
async def _mock_call(agent: str, skill_id: str, payload: dict) -> dict:
    script = _STATE["script"]
    _STATE["calls"].append(skill_id)
    if skill_id == "report.verify":
        _STATE["verify_reports"].append(payload.get("report"))
        first = len(_STATE["verify_reports"]) == 1
        hold_at = script.get("hold_verify", 1 if script.get("hold_first_verify") else None)
        if len(_STATE["verify_reports"]) == hold_at:
            # Keep the verify running until the test has signalled the addendum, so it lands in
            # the VERIFY window and not before or after it.
            _STATE["verify_started"].set()
            await _STATE["release_verify"].wait()
        if first and script.get("fail_first"):
            return {"verificationStatus": "FAIL", "requiresHumanReview": True, "issues": []}
        if script.get("fail_amended") and payload.get("report") == AMENDED:
            return {"verificationStatus": "FAIL", "requiresHumanReview": True, "issues": []}
        if payload.get("report") in script.get("fail_reports", []):
            return {"verificationStatus": "FAIL", "requiresHumanReview": True, "issues": []}
        return {"verificationStatus": "PASS", "requiresHumanReview": False, "issues": []}
    if skill_id == "impression.generate" and payload.get("report"):
        # The post-sign impression (the pre-sign draft has no report yet).
        _STATE["impression_reports"].append(payload.get("report"))
        if len(_STATE["impression_reports"]) == 1 and script.get("hold_first_impression"):
            _STATE["impression_started"].set()
            await _STATE["release_impression"].wait()
        return {"impressionText": "Impression.", "criticalFlags": [], "recommendations": []}
    if skill_id == "triage.score":
        return {"priorityTier": "ROUTINE", "priorityScore": 50}
    if skill_id == "comms.dispatch":
        _STATE["dispatch_reports"].append(payload.get("report"))
        if not script.get("critical"):
            return {"dispatchStatus": "SENT", "channelResults": []}
        return {"dispatchStatus": "SENT", "acrCategory": "Cat2", "communicationId": "c1",
                "taskId": "t1", "deadline": _deadline_in(60), "recipient": "Practitioner/ordering"}
    if skill_id == "comms.checkAck":
        return {"taskId": payload["taskId"], "ackStatus": "COMPLETED",
                "deadline": _deadline_in(0), "overdue": False}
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
    return None


@activity.defn(name="write_presign_impression_activity")
async def _mock_write_presign(*args, **kwargs) -> dict:
    return {}


@activity.defn(name="escalate_activity")
async def _mock_escalate(workflow_id: str, reason: str, escalation: dict | None = None) -> None:
    return None


@activity.defn(name="load_escalation_policy_activity")
async def _mock_load_policy(tier: str | None) -> list[dict]:
    return [{"level": 1, "afterMinutes": 240, "targetRole": "reading-radiologist",
             "channels": ["in-app"], "urgency": "routine"}]


@activity.defn(name="record_signoff_abandoned_activity")
async def _mock_record_abandoned(workflow_id: str, tier: str | None, pages: int) -> None:
    return None


@activity.defn(name="load_followup_policy_activity")
async def _mock_load_followup_policy() -> dict:
    return {}  # the follow-up check is off, its default


@activity.defn(name=_RECORD_ACTIVITY)
async def _mock_record_addendum(workflow_id: str, report: dict, window: str) -> None:
    if _STATE["script"].get("record_fails"):
        raise ApplicationError("the store is not writable", non_retryable=True)
    _STATE["calls"].append(_RECORD_ACTIVITY)
    _STATE["recorded"].append((workflow_id, report, window))


_ACTIVITIES = [_mock_call, _mock_publish, _mock_publish_findings, _mock_publish_state,
               _mock_write_presign, _mock_escalate, _mock_load_policy, _mock_record_abandoned,
               _mock_load_followup_policy, _mock_record_addendum]


async def _wait_state(handle, target: str, timeout: float = 30.0) -> None:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if await handle.query(StudyWorkflow.current_state) == target:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"workflow never reached {target}")


async def _wait_for(predicate, what: str, timeout: float = 30.0) -> None:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"never saw {what}")


async def _run(script: dict, wf_id: str, addendum_in: str | None, want_history: bool = False):
    """Run one study and send AMENDED in the window named by `addendum_in`: "verify" (while the
    first verify runs, which then passes), "ack" (after the dispatch, during the ack wait) or
    "gate" (while the first verify's FAIL holds it at the sign-off gate)."""
    _reset(script)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue=TASK_QUEUE,
                          workflows=[StudyWorkflow, FollowUpCheckWorkflow],
                          activities=_ACTIVITIES):
            handle = await env.client.start_workflow(
                StudyWorkflow.run, STUDY_CONTEXT, id=wf_id, task_queue=TASK_QUEUE)
            await _wait_state(handle, "AWAITING_RADIOLOGIST")
            await handle.signal(StudyWorkflow.report_finalized, FINAL)
            if addendum_in == "verify":
                await asyncio.wait_for(_STATE["verify_started"].wait(), 30)
                await handle.signal(StudyWorkflow.report_addended, AMENDED)
                _STATE["release_verify"].set()
            elif addendum_in == "impression":
                await asyncio.wait_for(_STATE["impression_started"].wait(), 30)
                await handle.signal(StudyWorkflow.report_addended, AMENDED)
                _STATE["release_impression"].set()
            elif addendum_in == "ack":
                await _wait_for(lambda: "comms.dispatch" in _STATE["calls"], "the dispatch")
                await handle.signal(StudyWorkflow.report_addended, AMENDED)
            elif addendum_in == "gate":
                await _wait_state(handle, "AWAITING_SIGNOFF")
                await handle.signal(StudyWorkflow.report_addended, AMENDED)
            result = await handle.result()
            if want_history:
                return result, await handle.fetch_history()
            return result


# --- the two windows the issue names -----------------------------------------------------------


_RE_VERIFIED_BEFORE_COMMUNICATE = [{
    "diagnosticReportId": "DiagnosticReport/1", "status": "amended",
    "lastUpdatedCursor": "2026-07-01T10:20:00Z", "window": "before-communicate",
    "outcome": "re-verified"}]


@pytest.mark.parametrize("window", ["verify", "impression"])
def test_an_addendum_before_the_dispatch_is_re_verified_and_sent(window):
    """#211 step 1. Nothing has gone out yet, so the corrected report is verified and the dispatch
    carries it. No dead letter: no human has anything left to re-read."""
    script = {"hold_first_verify": True} if window == "verify" else {"hold_first_impression": True}
    result = asyncio.run(_run(script, f"wf-211-{window}", window))
    assert result["finalState"] == "ARCHIVED"
    assert _STATE["impression_reports"] == [FINAL, AMENDED]
    assert _STATE["verify_reports"] == [FINAL, AMENDED]
    assert _STATE["dispatch_reports"] == [AMENDED]
    assert _STATE["recorded"] == [] and _RECORD_ACTIVITY not in _STATE["calls"]
    assert result["addenda"] == _RE_VERIFIED_BEFORE_COMMUNICATE


def test_a_corrected_report_that_fails_verify_goes_to_the_sign_off_gate():
    """The corrected report is verified on its own merits: a FAIL holds it at the gate like any
    other, before anything is sent, and the dispatch after the release carries it."""
    async def run():
        _reset({"hold_first_verify": True, "fail_amended": True})
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue=TASK_QUEUE,
                              workflows=[StudyWorkflow, FollowUpCheckWorkflow],
                              activities=_ACTIVITIES):
                handle = await env.client.start_workflow(
                    StudyWorkflow.run, STUDY_CONTEXT, id="wf-211-fail", task_queue=TASK_QUEUE)
                await _wait_state(handle, "AWAITING_RADIOLOGIST")
                await handle.signal(StudyWorkflow.report_finalized, FINAL)
                await asyncio.wait_for(_STATE["verify_started"].wait(), 30)
                await handle.signal(StudyWorkflow.report_addended, AMENDED)
                _STATE["release_verify"].set()
                await _wait_state(handle, "AWAITING_SIGNOFF")
                assert _STATE["verify_reports"] == [FINAL, AMENDED]
                assert _STATE["dispatch_reports"] == []
                await handle.signal(StudyWorkflow.signoff_acknowledged, {"ackBy": "Practitioner/9"})
                return await handle.result()

    result = asyncio.run(run())
    assert result["finalState"] == "ARCHIVED"
    assert result["verification"]["verificationStatus"] == "FAIL"
    assert _STATE["dispatch_reports"] == [AMENDED]
    assert _STATE["recorded"] == []
    assert result["addenda"] == _RE_VERIFIED_BEFORE_COMMUNICATE


def test_an_override_for_an_older_report_cannot_release_a_corrected_one():
    """Review of !299. The gate adopts one addendum; while the corrected report re-verifies, an
    override and a second addendum arrive. That verify passes, the new point adopts the second
    addendum, and its verify FAILs. The override was given for an older report, so it must not
    release this one: the gate waits for a fresh decision. (Ingress only signals an override while
    the state reads AWAITING_SIGNOFF, so this window is narrow in production; the test signals the
    workflow directly.)"""
    async def run():
        _reset({"fail_first": True, "hold_verify": 2, "fail_reports": [AMENDED_AGAIN]})
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue=TASK_QUEUE,
                              workflows=[StudyWorkflow, FollowUpCheckWorkflow],
                              activities=_ACTIVITIES):
                handle = await env.client.start_workflow(
                    StudyWorkflow.run, STUDY_CONTEXT, id="wf-211-stale", task_queue=TASK_QUEUE)
                await _wait_state(handle, "AWAITING_RADIOLOGIST")
                await handle.signal(StudyWorkflow.report_finalized, FINAL)
                await _wait_state(handle, "AWAITING_SIGNOFF")
                await handle.signal(StudyWorkflow.report_addended, AMENDED)
                await asyncio.wait_for(_STATE["verify_started"].wait(), 30)
                await handle.signal(StudyWorkflow.signoff_acknowledged, {"ackBy": "Practitioner/old"})
                await handle.signal(StudyWorkflow.report_addended, AMENDED_AGAIN)
                _STATE["release_verify"].set()
                await _wait_for(lambda: len(_STATE["verify_reports"]) == 3, "the third verify")
                await _wait_state(handle, "AWAITING_SIGNOFF")
                await asyncio.sleep(0.5)
                assert await handle.query(StudyWorkflow.current_state) == "AWAITING_SIGNOFF"
                assert _STATE["dispatch_reports"] == []
                await handle.signal(StudyWorkflow.signoff_acknowledged, {"ackBy": "Practitioner/new"})
                return await handle.result()

    result = asyncio.run(run())
    assert result["finalState"] == "ARCHIVED"
    assert result["signoff"]["ackBy"] == "Practitioner/new"
    assert _STATE["verify_reports"] == [FINAL, AMENDED, AMENDED_AGAIN]
    assert _STATE["dispatch_reports"] == [AMENDED_AGAIN]
    assert [a["window"] for a in result["addenda"]] == ["signoff-gate", "before-communicate"]


def test_an_addendum_during_the_ack_wait_is_dead_lettered():
    result = asyncio.run(_run({"critical": True}, "wf-183-ack", "ack"))
    assert result["finalState"] == "ARCHIVED"
    assert result["ack"]["ackStatus"] == "COMPLETED"
    assert _STATE["recorded"] == [("wf_addendum", AMENDED, "after-communicate")]
    assert _STATE["calls"].index(_RECORD_ACTIVITY) > _STATE["calls"].index("comms.checkAck")
    assert result["addenda"] == [{
        "diagnosticReportId": "DiagnosticReport/1", "status": "amended",
        "lastUpdatedCursor": "2026-07-01T10:20:00Z", "window": "after-communicate",
        "outcome": "dead-lettered"}]


def test_an_addendum_the_gate_re_verified_is_on_the_record_and_not_dead_lettered():
    result = asyncio.run(_run({"fail_first": True}, "wf-183-gate", "gate"))
    assert result["finalState"] == "ARCHIVED"
    assert _STATE["verify_reports"] == [FINAL, AMENDED]
    assert _STATE["recorded"] == []
    assert result["addenda"] == [{
        "diagnosticReportId": "DiagnosticReport/1", "status": "amended",
        "lastUpdatedCursor": "2026-07-01T10:20:00Z", "window": "signoff-gate",
        "outcome": "re-verified"}]


def test_no_addendum_means_no_dead_letter_and_an_empty_record():
    result = asyncio.run(_run({"critical": True}, "wf-183-none", None))
    assert result["finalState"] == "ARCHIVED"
    assert _STATE["recorded"] == [] and _RECORD_ACTIVITY not in _STATE["calls"]
    assert result["addenda"] == []


def test_a_dead_letter_that_cannot_be_written_never_stops_the_study():
    """Best-effort, like the other workflow dead letters: the store being unwritable must not
    strand the study. The result says the write failed, so the gap is still on the record."""
    result = asyncio.run(_run({"critical": True, "record_fails": True}, "wf-183-store", "ack"))
    assert result["finalState"] == "ARCHIVED"
    assert [a["outcome"] for a in result["addenda"]] == ["dead-letter-failed"]


# --- replay: histories recorded before this change ---------------------------------------------

_FIXTURES = Path(__file__).parent / "fixtures"
_IN_VERIFY = _FIXTURES / "addendum_pre183_in_verify_history.json"
_IN_ACK = _FIXTURES / "addendum_pre183_in_ack_history.json"
_IN_VERIFY_211 = _FIXTURES / "addendum_pre211_in_verify_history.json"


def test_the_fixtures_predate_the_markers_and_carry_a_dropped_addendum():
    """Guard the guard: a replay proves something only if the history has no marker, and the
    addendum in it really arrived after the verify that passed, so the new code reaches a check
    with one pending."""
    for path in (_IN_VERIFY, _IN_ACK):
        raw = path.read_text()
        assert not [m for m in _MARKERS if m in _decoded_payloads(json.loads(raw))], path.name
        assert not [m for m in _MARKERS if m in raw], path.name
        assert _RECORD_ACTIVITY not in raw, path.name
        history = json.loads(raw)
        events = history["events"]
        assert events[-1]["eventType"] == "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED", path.name
        names = [e.get("workflowExecutionSignaledEventAttributes", {}).get("signalName")
                 for e in events]
        assert "report_addended" in names, path.name
        payloads = _decoded_payloads(history)
        assert payloads.count("report.verify") == 1, path.name     # passed first time: no gate

    in_ack = json.loads(_IN_ACK.read_text())
    assert "comms.checkAck" in _decoded_payloads(in_ack)            # it waited on an ack clock


def test_the_pre211_fixture_dead_lettered_its_addendum_before_the_dispatch():
    """Guard the guard for #211: the history has the #183 marker and dead letter, not the #211
    marker, and its one verify passed with the addendum pending, so a replay reaches the point
    where the new code would adopt it."""
    history = json.loads(_IN_VERIFY_211.read_text())
    payloads = _decoded_payloads(history)
    assert _MARKERS[0] in payloads
    assert _REVERIFY_MARKER not in payloads
    assert _RECORD_ACTIVITY in _IN_VERIFY_211.read_text()
    assert "before-communicate" in payloads
    assert payloads.count("report.verify") == 1
    events = history["events"]
    assert events[-1]["eventType"] == "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED"
    names = [e.get("workflowExecutionSignaledEventAttributes", {}).get("signalName")
             for e in events]
    assert "report_addended" in names


@pytest.mark.parametrize("fixture", [_IN_VERIFY, _IN_ACK, _IN_VERIFY_211],
                         ids=["in-verify", "in-ack", "pre211-in-verify"])
def test_a_pre183_history_with_a_dropped_addendum_still_replays(fixture):
    history = WorkflowHistory.from_json(fixture.stem, json.loads(fixture.read_text()))
    asyncio.run(Replayer(workflows=[StudyWorkflow, FollowUpCheckWorkflow]).replay_workflow(history))


def _record_fixtures(out_dir: Path = _FIXTURES) -> None:
    """Re-record both fixtures. Run this at the PARENT commit of the change, never at the change
    itself: the point is a history without the new commands. Worker identity is `pid@hostname`, so
    it is replaced: a committed fixture must not carry the recording machine's name. The #211
    fixture is recorded at a different commit, so it has its own recorder below."""
    async def record():
        _, in_verify = await _run({"hold_first_verify": True}, "wf-pre183-in-verify", "verify",
                                  want_history=True)
        _, in_ack = await _run({"critical": True}, "wf-pre183-in-ack", "ack", want_history=True)
        for path, history in ((_IN_VERIFY, in_verify), (_IN_ACK, in_ack)):
            (out_dir / path.name).write_text(
                re.sub(r'"identity": "[^"]*"', '"identity": "recorder@test"', history.to_json()))

    asyncio.run(record())


def _record_pre211_fixture(out_dir: Path = _FIXTURES) -> None:
    """Re-record `addendum_pre211_in_verify_history.json`. Run this module on top of #211's PARENT
    commit (upstream main 2f52b4c), not #183's: the point is a history with the #183 dead letter in
    it and without the #211 marker. Same identity scrub as above."""
    async def record():
        _, history = await _run({"hold_first_verify": True}, "wf-pre211-in-verify", "verify",
                                want_history=True)
        (out_dir / _IN_VERIFY_211.name).write_text(
            re.sub(r'"identity": "[^"]*"', '"identity": "recorder@test"', history.to_json()))

    asyncio.run(record())
