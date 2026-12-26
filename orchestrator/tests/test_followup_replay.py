"""#139 step 2: adding the post-ack follow-up check must not break studies ALREADY archived.

The check inserts an activity (and possibly a child-workflow start) after the ack loop, where an
archived study's history ends. Closed histories are replayed (a query, a reset), so without the
patch marker every acknowledged critical study archived before this deploy would raise
NondeterminismError on its next query instead of answering.

The fixture is a REAL history recorded at the parent commit (origin/main 8193bed, before this
change) with test_ack_loop's own fakes: a CRITICAL result the ordering physician acknowledged, the
exact study the new block acts on. Synthetic ids only. Re-record (only if that shape ever
legitimately changes) by running test_ack_loop._run({"critical": True,
"acked_after_escalations": 0}, ..., want_history=True) at the parent commit.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("temporalio", reason="temporalio not installed")

from temporalio.client import WorkflowHistory  # noqa: E402
from temporalio.worker import Replayer  # noqa: E402

from orchestrator.tests.test_ack_replay import _decoded_payloads  # noqa: E402
from orchestrator.workflow import FollowUpCheckWorkflow, StudyWorkflow  # noqa: E402

_PRE_CHECK_HISTORY = Path(__file__).parent / "fixtures" / "followup_precheck_history.json"
# #195: recorded at the parent commit (origin/main 1b8f3e5) with test_followup_check's own fakes and
# the check on: an acknowledged critical study whose patient is the Patient/UNRESOLVED placeholder,
# which then started the check's child workflow. Synthetic ids only.
_PRE_195_HISTORY = Path(__file__).parent / "fixtures" / "followup_unresolved_pre195_history.json"
# #139 item 4: recorded at the parent commit (origin/main 78e8a28) with the same fakes and the check
# on, and comms.checkAck answering "already known, no action needed", as a newer agent does. That
# worker ignored the answer and started the check's child workflow. Synthetic ids only.
_PRE_ANSWER_HISTORY = Path(__file__).parent / "fixtures" / "followup_no_action_pre_answer_history.json"


def test_the_fixture_really_predates_the_check_and_would_reach_it():
    """Guard the guard: the replay below proves something only if the fixture carries no marker,
    really is CLOSED, and is a study whose ack loop ended COMPLETED (the block's only trigger).
    Verified by re-introducing the bug: without `patched()`, the replay below fails.

    A marker's name is stored base64-encoded, so only the decoded payloads can show one. The
    fixture's own ack-loop marker shows the search can see a marker name."""
    history = json.loads(_PRE_CHECK_HISTORY.read_text())
    assert history["events"][-1]["eventType"] == "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED"
    payloads = _decoded_payloads(history)
    assert "critcom-ack-loop-v1" in payloads
    assert "post-ack-followup-check-v1" not in payloads
    assert '"ackStatus":"COMPLETED"' in payloads.replace(" ", ""), "no acknowledged ack loop"


def test_an_archived_acknowledged_study_still_replays_after_the_check_ships():
    history = WorkflowHistory.from_json("wf-pre-followup", json.loads(_PRE_CHECK_HISTORY.read_text()))
    asyncio.run(Replayer(workflows=[StudyWorkflow, FollowUpCheckWorkflow]).replay_workflow(history))


def test_the_unresolved_fixture_predates_195_and_started_a_check():
    """Guard the guard: the replay below proves something only if the fixture carries no #195
    marker, is CLOSED, and recorded the child start that the code now skips for this patient.
    Verified by re-introducing the bug: without `patched()`, the replay below fails.

    The marker is looked for in the decoded payloads, as in the test above, and the fixture's own
    #139 marker shows the search can see a marker name."""
    history = json.loads(_PRE_195_HISTORY.read_text())
    payloads = _decoded_payloads(history)
    assert "post-ack-followup-check-v1" in payloads
    assert "followup-skip-unresolved-patient-v1" not in payloads
    events = [e["eventType"] for e in history["events"]]
    assert events[-1] == "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED"
    assert events.count("EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED") == 1
    assert "Patient/UNRESOLVED" in payloads


def test_an_archived_unresolved_study_that_started_a_check_still_replays():
    history = WorkflowHistory.from_json("wf-fu-unresolved-pre195",
                                        json.loads(_PRE_195_HISTORY.read_text()))
    asyncio.run(Replayer(workflows=[StudyWorkflow, FollowUpCheckWorkflow]).replay_workflow(history))


def test_the_no_action_fixture_predates_the_answer_and_started_a_check():
    """Guard the guard, as above: no marker for the answer, CLOSED, and a child start that the code
    now skips. Verified by re-introducing the bug: without `patched()`, the replay below fails."""
    history = json.loads(_PRE_ANSWER_HISTORY.read_text())
    payloads = _decoded_payloads(history)
    assert "post-ack-followup-check-v1" in payloads
    assert "followup-skip-no-action-needed-v1" not in payloads
    events = [e["eventType"] for e in history["events"]]
    assert events[-1] == "EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED"
    assert events.count("EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED") == 1
    assert '"disposition":"already-known-no-action-needed"' in payloads.replace(" ", "")


def test_an_archived_study_that_started_a_check_despite_the_answer_still_replays():
    history = WorkflowHistory.from_json("wf-fu-answer-pre",
                                        json.loads(_PRE_ANSWER_HISTORY.read_text()))
    asyncio.run(Replayer(workflows=[StudyWorkflow, FollowUpCheckWorkflow]).replay_workflow(history))
