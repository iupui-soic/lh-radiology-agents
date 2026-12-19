"""#202: the two best-effort publishes never fail the study.

The AI-findings publish (before the read) and the read-state publish after ARCHIVED both run with
BOUNDED_ACTIVITY_RETRY, three attempts, and their comments say a publish outage must never fail
the workflow. But once all three attempts had failed, the ActivityError escaped and the workflow
failed: before the read in the first case, after the study had archived in the second. Both now
catch it, log and go on, as `_publish_step` does. The activities are written not to raise, so in a
deployment this takes three timeouts or worker restarts; the fakes here raise instead.

Replay safety. On the failure path the workflow now goes on where it used to fail, so a history
recorded before the change in which a publish failed would no longer match its own end. Both
catches therefore re-raise unless `workflow.patched()` says the history was recorded with them.
The fixtures are REAL histories recorded at the parent commit (origin/main 3091738, before this
change) with this module's fakes: one study failed by its findings publish, one by its final
publish. Synthetic ids only. Re-record only if a recorded shape legitimately changes, by calling
`_record_fixtures()` at the parent commit.

Verified by re-introducing the bug: without the `patched()` check, both replays fail.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from time import monotonic

import pytest

pytest.importorskip("temporalio", reason="temporalio not installed")

from temporalio import activity  # noqa: E402
from temporalio.client import (  # noqa: E402
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHistory,
)
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, Worker  # noqa: E402

from orchestrator.state import TASK_QUEUE  # noqa: E402
from orchestrator.tests import test_publish_study_states as steps  # noqa: E402
from orchestrator.tests.test_ack_replay import _decoded_payloads  # noqa: E402
from orchestrator.workflow import FollowUpCheckWorkflow, StudyWorkflow  # noqa: E402

# Literal, not imported: this module must also import at the parent commit (see _record_fixtures).
_MARKER = "best-effort-publish-v1"
_FIXTURES = Path(__file__).parent / "fixtures"
_FINDINGS_FAILED = _FIXTURES / "publish_findings_failed_pre202_history.json"
_FINAL_FAILED = _FIXTURES / "publish_final_state_failed_pre202_history.json"

_ATTEMPTS: dict = {}


@activity.defn(name="publish_findings_activity")
async def _failing_publish_findings(workflow_id: str, study_instance_uid: str,
                                    ai_result: dict) -> None:
    _ATTEMPTS["findings"] = _ATTEMPTS.get("findings", 0) + 1
    raise RuntimeError("worklist-api unreachable")


@activity.defn(name="publish_state_activity")
async def _failing_final_publish(workflow_id: str, study_instance_uid: str, read_state: str | None,
                                 changed_at: str, step: str | None = None,
                                 rule_ids: list | None = None, deadline: str | None = None,
                                 ack_task_id: str | None = None) -> None:
    """Step publishes (no readState) succeed; only the publish after ARCHIVED fails."""
    if read_state == "ARCHIVED":
        _ATTEMPTS["final"] = _ATTEMPTS.get("final", 0) + 1
        raise RuntimeError("worklist-api unreachable")


def _activities(fail: str) -> list:
    old, new = {"findings": (steps._mock_publish_findings, _failing_publish_findings),
                "final": (steps._mock_publish_state, _failing_final_publish)}[fail]
    return [new if a is old else a for a in steps._ACTIVITIES]


async def _run(fail: str, wf_id: str):
    """One plain study (STAT, verification PASS, not critical) with one publish failing every
    attempt. Returns (the result, or the WorkflowFailureError, and the history)."""
    steps._reset({})
    _ATTEMPTS.clear()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[StudyWorkflow],
                          activities=_activities(fail), max_cached_workflows=0):
            handle = await env.client.start_workflow(
                StudyWorkflow.run, {**steps.STUDY_CONTEXT, "workflowId": wf_id}, id=wf_id,
                task_queue=TASK_QUEUE)
            # Before #202 a failed findings publish ends the study before the read, so wait for
            # either the read or the end.
            deadline = monotonic() + 60.0
            while monotonic() < deadline:
                if (await handle.describe()).status != WorkflowExecutionStatus.RUNNING:
                    break
                if await handle.query(StudyWorkflow.current_state) == "AWAITING_RADIOLOGIST":
                    await handle.signal(StudyWorkflow.report_finalized,
                                        {"diagnosticReportId": "DiagnosticReport/1"})
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("the study neither reached the read nor ended")
            try:
                outcome = await asyncio.wait_for(handle.result(), timeout=60)
            except WorkflowFailureError as e:
                outcome = e
            return outcome, await handle.fetch_history()


def _failed_activity_types(history: dict) -> list[str]:
    scheduled = {e["eventId"]: e["activityTaskScheduledEventAttributes"]["activityType"]["name"]
                 for e in history["events"]
                 if e["eventType"] == "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED"}
    return [scheduled[e["activityTaskFailedEventAttributes"]["scheduledEventId"]]
            for e in history["events"] if e["eventType"] == "EVENT_TYPE_ACTIVITY_TASK_FAILED"]


# --- the study goes on --------------------------------------------------------------------------

def test_a_findings_publish_that_fails_every_attempt_does_not_fail_the_study():
    result, history = asyncio.run(_run("findings", "wf-202-findings"))
    assert not isinstance(result, BaseException), result
    assert _ATTEMPTS["findings"] == 3                    # the bounded retry ran out
    assert result["finalState"] == "ARCHIVED"            # it waited for the read and went on
    assert result["verification"]["verificationStatus"] == "PASS"
    assert "report.verify" in steps._STATE["calls"]
    assert _MARKER in _decoded_payloads(json.loads(history.to_json()))


def test_a_final_state_publish_that_fails_every_attempt_does_not_fail_the_study():
    result, history = asyncio.run(_run("final", "wf-202-final"))
    assert not isinstance(result, BaseException), result
    assert _ATTEMPTS["final"] == 3
    assert result["finalState"] == "ARCHIVED"
    assert result["triage"]["priorityTier"] == "STAT"
    assert result["verification"]["verificationStatus"] == "PASS"
    assert result["comms"]["dispatchStatus"] == "SENT"
    assert _MARKER in _decoded_payloads(json.loads(history.to_json()))


# --- replay of studies recorded before the change -----------------------------------------------

@pytest.mark.parametrize("path, activity_type", [
    (_FINDINGS_FAILED, "publish_findings_activity"),
    (_FINAL_FAILED, "publish_state_activity"),
], ids=["findings", "final"])
def test_the_fixtures_predate_202_and_were_failed_by_their_publish(path, activity_type):
    """Guard the guard: a replay below proves something only if its fixture carries no marker,
    ended FAILED, and failed on the publish in question. The fixture's own #89 marker shows the
    search can see a marker name."""
    history = json.loads(path.read_text())
    assert history["events"][-1]["eventType"] == "EVENT_TYPE_WORKFLOW_EXECUTION_FAILED"
    assert _failed_activity_types(history) == [activity_type]
    payloads = _decoded_payloads(history)
    assert "publish-findings-v1" in payloads
    assert _MARKER not in payloads


@pytest.mark.parametrize("path", [_FINDINGS_FAILED, _FINAL_FAILED], ids=["findings", "final"])
def test_a_study_failed_by_a_publish_before_202_still_replays(path):
    history = WorkflowHistory.from_json(path.stem, json.loads(path.read_text()))
    asyncio.run(Replayer(workflows=[StudyWorkflow, FollowUpCheckWorkflow]).replay_workflow(history))


def _record_fixtures(out_dir: Path = _FIXTURES) -> None:
    """Re-record both fixtures. Run this module's copy at the PARENT commit of the change under
    test, never at the change itself: the point is a history in which the publish failed the study.
    Worker identity is `pid@hostname` in every event, so it is replaced: a committed fixture must
    not carry the recording machine's name (replay never reads it)."""
    async def record():
        for fail, wf_id, path in (("findings", "wf-pre202-findings-failed", _FINDINGS_FAILED),
                                  ("final", "wf-pre202-final-failed", _FINAL_FAILED)):
            outcome, history = await _run(fail, wf_id)
            assert isinstance(outcome, WorkflowFailureError), "record at the parent commit"
            (out_dir / path.name).write_text(
                re.sub(r'"identity": "[^"]*"', '"identity": "recorder@test"', history.to_json()))

    asyncio.run(record())
