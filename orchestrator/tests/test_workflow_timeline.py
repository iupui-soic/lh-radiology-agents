"""Tests for StudyWorkflow.timeline() query and replay compatibility (#160)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("temporalio", reason="temporalio not installed")

from temporalio import activity  # noqa: E402
from temporalio.client import WorkflowHistory  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, Worker  # noqa: E402

from orchestrator.state import TASK_QUEUE, State  # noqa: E402
from orchestrator.workflow import StudyWorkflow  # noqa: E402

FIXTURES_DIR = Path(__file__).parent / "fixtures"

STUDY_CONTEXT: dict[str, Any] = {
    "schemaVersion": "1.0.0",
    "workflowId": "wf_timeline_1",
    "study": {
        "studyInstanceUID": "1.2.3.4.5",
        "orthancStudyId": "orthanc-1",
        "modality": "CR",
    },
    "patient": {"fhirPatientId": "Patient/p-1"},
    "order": {"fhirServiceRequestId": "ServiceRequest/sr-1"},
    "meta": {
        "traceId": "trace-1",
        "emittedAt": "2026-12-01T00:00:00Z",
        "source": "test",
    },
}


def _make_activities(
    *,
    verify_results: list[dict[str, Any]],
) -> list[Any]:
    verify_iter = iter(verify_results)

    @activity.defn(name="call_agent_skill_activity")
    async def mock_call(agent: str, skill_id: str, payload: dict) -> dict:
        if skill_id == "triage.score":
            return {"priorityTier": "STAT", "priorityScore": 90, "rationale": ["stat order"]}
        if skill_id == "ehr.assembleContext":
            return {"problems": []}
        if skill_id == "interpretation.runTools":
            return {"findings": []}
        if skill_id == "impression.generate":
            return {"impression": "Normal"}
        if skill_id == "report.verify":
            return next(verify_iter)
        if skill_id == "comms.dispatch":
            return {"dispatched": True}
        return {}

    @activity.defn(name="publish_priority_activity")
    async def mock_publish_priority(wf_id: str, uid: str, triage: dict) -> None:
        return None

    @activity.defn(name="publish_findings_activity")
    async def mock_publish_findings(wf_id: str, uid: str, ai: dict) -> None:
        return None

    @activity.defn(name="publish_state_activity")
    async def mock_publish_state(
        wf_id: str,
        uid: str,
        read_state: str | None,
        changed_at: str,
        step: str | None = None,
        rule_ids: list[str] | None = None,
        deadline: str | None = None,
    ) -> None:
        return None

    @activity.defn(name="write_presign_impression_activity")
    async def mock_presign(ctx: dict, ai: dict, impression: dict) -> dict:
        return {"written": False}

    @activity.defn(name="load_escalation_policy_activity")
    async def mock_load_policy(tier: str) -> list[dict[str, Any]]:
        return [
            {
                "level": 1,
                "afterMinutes": 60,
                "targetRole": "oncall",
                "channels": ["pager"],
                "urgency": "high",
                "attempt": 1,
                "reason": "signoff gate timed out",
            }
        ]

    @activity.defn(name="escalate_activity")
    async def mock_escalate(*args: Any, **kwargs: Any) -> dict:
        return {}

    @activity.defn(name="record_signoff_abandoned_activity")
    async def mock_abandoned(*args: Any, **kwargs: Any) -> None:
        return None

    return [
        mock_call,
        mock_publish_priority,
        mock_publish_findings,
        mock_publish_state,
        mock_presign,
        mock_load_policy,
        mock_escalate,
        mock_abandoned,
    ]


async def _run_pass_workflow() -> list[dict[str, Any]]:
    activities = _make_activities(
        verify_results=[{"verificationStatus": "PASS", "requiresHumanReview": False, "issues": []}]
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[StudyWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                StudyWorkflow.run,
                STUDY_CONTEXT,
                id="wf_timeline_pass",
                task_queue=TASK_QUEUE,
            )
            await handle.signal(
                StudyWorkflow.report_finalized,
                {
                    "diagnosticReportId": "DiagnosticReport/r-1",
                    "status": "final",
                    "signedAt": "2026-12-01T01:02:03+00:00",
                },
            )
            await handle.result()
            return await handle.query(StudyWorkflow.timeline)


def test_timeline_records_pass_lifecycle_events() -> None:
    events = asyncio.run(_run_pass_workflow())
    names = [e["event"] for e in events]
    assert names == ["received", "ready_for_read", "report_signed", "archived"]

    by_event = {e["event"]: e for e in events}
    assert by_event["received"]["state"] == "RECEIVED"
    assert by_event["ready_for_read"]["state"] == "READY_FOR_READ"
    assert by_event["report_signed"]["at"] == "2026-12-01T01:02:03+00:00"
    assert by_event["archived"]["state"] == "ARCHIVED"
    for e in events:
        assert e.get("at"), f"missing timestamp on {e}"


async def _run_override_workflow() -> list[dict[str, Any]]:
    activities = _make_activities(
        verify_results=[
            {
                "verificationStatus": "FAIL",
                "requiresHumanReview": True,
                "issues": [
                    {
                        "ruleId": "impression-section-present",
                        "severity": "FAIL",
                        "message": "secret report text",
                        "location": "body",
                    }
                ],
            }
        ]
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[StudyWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                StudyWorkflow.run,
                STUDY_CONTEXT,
                id="wf_timeline_override",
                task_queue=TASK_QUEUE,
            )
            await handle.signal(
                StudyWorkflow.report_finalized,
                {
                    "diagnosticReportId": "DiagnosticReport/r-2",
                    "status": "final",
                    "signedAt": "2026-12-01T02:00:00+00:00",
                },
            )
            await env.sleep(timedelta(seconds=5))
            await handle.signal(
                StudyWorkflow.signoff_acknowledged,
                {
                    "acknowledgedBy": "dr.oncall",
                    "reason": "PHI-sensitive free text reason",
                    "acknowledgedAt": "2026-12-01T02:10:00+00:00",
                },
            )
            await handle.result()
            return await handle.query(StudyWorkflow.timeline)


def test_timeline_records_held_and_override_release_without_free_text_reason() -> None:
    events = asyncio.run(_run_override_workflow())
    names = [e["event"] for e in events]
    assert names == [
        "received",
        "ready_for_read",
        "report_signed",
        "verification_held",
        "gate_released",
        "archived",
    ]
    held = next(e for e in events if e["event"] == "verification_held")
    assert held["state"] == "AWAITING_SIGNOFF"
    assert held["ruleIds"] == ["impression-section-present"]

    released = next(e for e in events if e["event"] == "gate_released")
    assert released["mechanism"] == "override"
    assert released["actor"] == "dr.oncall"
    assert released["at"] == "2026-12-01T02:10:00+00:00"
    assert "reason" not in released
    assert "PHI-sensitive" not in json.dumps(events)
    assert "secret report text" not in json.dumps(events)


async def _run_addendum_workflow() -> list[dict[str, Any]]:
    activities = _make_activities(
        verify_results=[
            {
                "verificationStatus": "FAIL",
                "requiresHumanReview": True,
                "issues": [{"ruleId": "impression-section-present", "severity": "FAIL"}],
            },
            {"verificationStatus": "PASS", "requiresHumanReview": False, "issues": []},
        ]
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[StudyWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                StudyWorkflow.run,
                STUDY_CONTEXT,
                id="wf_timeline_addendum",
                task_queue=TASK_QUEUE,
            )
            await handle.signal(
                StudyWorkflow.report_finalized,
                {"diagnosticReportId": "DiagnosticReport/r-3", "status": "final"},
            )
            await env.sleep(timedelta(seconds=5))
            await handle.signal(
                StudyWorkflow.report_addended,
                {
                    "diagnosticReportId": "DiagnosticReport/r-3",
                    "status": "amended",
                    "signedAt": "2026-12-01T03:00:00+00:00",
                },
            )
            await handle.result()
            return await handle.query(StudyWorkflow.timeline)


def test_timeline_records_addendum_release_distinct_from_override() -> None:
    events = asyncio.run(_run_addendum_workflow())
    held = next(e for e in events if e["event"] == "verification_held")
    adopted = next(e for e in events if e["event"] == "addendum_adopted")
    assert "gate_released" not in [e["event"] for e in events]
    assert adopted["mechanism"] == "addendum"
    assert adopted["at"] != "2026-12-01T03:00:00+00:00"
    assert datetime.fromisoformat(adopted["at"]) >= datetime.fromisoformat(held["at"])
    assert "actor" not in adopted


def test_timeline_records_addendum_adopted_before_communicate() -> None:
    async def run() -> list[dict[str, Any]]:
        verify_entered = asyncio.Event()
        release_verify = asyncio.Event()
        verify_calls = 0

        @activity.defn(name="call_agent_skill_activity")
        async def mock_call(agent: str, skill_id: str, payload: dict) -> dict:
            nonlocal verify_calls
            if skill_id == "triage.score":
                return {"priorityTier": "STAT", "priorityScore": 90, "rationale": ["stat order"]}
            if skill_id == "ehr.assembleContext":
                return {"problems": []}
            if skill_id == "interpretation.runTools":
                return {"findings": []}
            if skill_id == "impression.generate":
                return {"impression": "Normal"}
            if skill_id == "report.verify":
                verify_calls += 1
                if verify_calls == 1:
                    verify_entered.set()
                    await release_verify.wait()
                return {"verificationStatus": "PASS", "requiresHumanReview": False, "issues": []}
            if skill_id == "comms.dispatch":
                return {"dispatched": True}
            return {}

        base_activities = [
            a for a in _make_activities(verify_results=[])
            if getattr(a, "__name__", "") != "mock_call"
        ]
        activities = [mock_call, *base_activities]

        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=TASK_QUEUE,
                workflows=[StudyWorkflow],
                activities=activities,
            ):
                handle = await env.client.start_workflow(
                    StudyWorkflow.run,
                    STUDY_CONTEXT,
                    id="wf_timeline_addendum_before_comm",
                    task_queue=TASK_QUEUE,
                )
                await handle.signal(
                    StudyWorkflow.report_finalized,
                    {"diagnosticReportId": "DiagnosticReport/r-3b", "status": "final"},
                )
                await verify_entered.wait()
                await handle.signal(
                    StudyWorkflow.report_addended,
                    {
                        "diagnosticReportId": "DiagnosticReport/r-3b",
                        "status": "amended",
                        "signedAt": "2026-12-01T03:00:00+00:00",
                    },
                )
                release_verify.set()
                await handle.result()
                return await handle.query(StudyWorkflow.timeline)

    events = asyncio.run(run())
    names = [e["event"] for e in events]
    assert "gate_released" not in names
    assert "verification_held" not in names
    assert names == ["received", "ready_for_read", "report_signed", "addendum_adopted", "archived"]
    adopted = next(e for e in events if e["event"] == "addendum_adopted")
    assert adopted["mechanism"] == "addendum"


async def _run_abandoned_workflow() -> list[dict[str, Any]]:
    activities = _make_activities(
        verify_results=[
            {
                "verificationStatus": "FAIL",
                "requiresHumanReview": True,
                "issues": [{"ruleId": "impression-section-present", "severity": "FAIL"}],
            }
        ]
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[StudyWorkflow],
            activities=activities,
        ):
            handle = await env.client.start_workflow(
                StudyWorkflow.run,
                STUDY_CONTEXT,
                id="wf_timeline_abandoned",
                task_queue=TASK_QUEUE,
            )
            await handle.signal(
                StudyWorkflow.report_finalized,
                {"diagnosticReportId": "DiagnosticReport/r-4", "status": "final"},
            )
            await handle.result()
            return await handle.query(StudyWorkflow.timeline)


def test_timeline_records_gate_abandoned_instead_of_gate_released() -> None:
    events = asyncio.run(_run_abandoned_workflow())
    names = [e["event"] for e in events]
    assert "gate_abandoned" in names
    assert "gate_released" not in names
    abandoned = next(e for e in events if e["event"] == "gate_abandoned")
    assert abandoned["state"] == "AWAITING_SIGNOFF"
    assert abandoned.get("at")


def test_timeline_returns_deep_copy() -> None:
    wf = StudyWorkflow()
    wf._record_timeline(
        "verification_held",
        State.AWAITING_SIGNOFF,
        at="2026-12-01T00:00:00+00:00",
        ruleIds=["rule-1"],
    )
    snapshot = wf.timeline()
    snapshot[0]["event"] = "tampered"
    snapshot[0]["ruleIds"].append("injected")
    snapshot.append({"event": "extra"})

    fresh = wf.timeline()
    assert len(fresh) == 1
    assert fresh[0]["event"] == "verification_held"
    assert fresh[0]["ruleIds"] == ["rule-1"]


def test_study_instance_uid_and_triage_summary_queries_on_running_workflow() -> None:
    async def run() -> tuple[str | None, dict[str, Any] | None]:
        activities = _make_activities(
            verify_results=[{"verificationStatus": "PASS", "requiresHumanReview": False, "issues": []}]
        )
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=TASK_QUEUE,
                workflows=[StudyWorkflow],
                activities=activities,
            ):
                handle = await env.client.start_workflow(
                    StudyWorkflow.run,
                    STUDY_CONTEXT,
                    id="wf_running_queries",
                    task_queue=TASK_QUEUE,
                )
                await env.sleep(timedelta(seconds=2))
                uid = await handle.query(StudyWorkflow.study_instance_uid)
                triage = await handle.query(StudyWorkflow.triage_summary)
                await handle.signal(
                    StudyWorkflow.report_finalized,
                    {"diagnosticReportId": "DiagnosticReport/r-5", "status": "final"},
                )
                await handle.result()
                return uid, triage

    uid, triage = asyncio.run(run())
    assert uid == "1.2.3.4.5"
    assert triage == {"priorityTier": "STAT"}
    assert "rationale" not in triage


def test_gate_acknowledged_with_empty_ack_dict_does_not_record_abandoned() -> None:
    async def run() -> list[dict[str, Any]]:
        activities = _make_activities(
            verify_results=[
                {
                    "verificationStatus": "FAIL",
                    "requiresHumanReview": True,
                    "issues": [{"ruleId": "impression-section-present", "severity": "FAIL"}],
                }
            ]
        )
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue=TASK_QUEUE,
                workflows=[StudyWorkflow],
                activities=activities,
            ):
                handle = await env.client.start_workflow(
                    StudyWorkflow.run,
                    STUDY_CONTEXT,
                    id="wf_empty_ack",
                    task_queue=TASK_QUEUE,
                )
                await handle.signal(
                    StudyWorkflow.report_finalized,
                    {"diagnosticReportId": "DiagnosticReport/r-6", "status": "final"},
                )
                await env.sleep(timedelta(seconds=2))
                await handle.signal(StudyWorkflow.signoff_acknowledged, {})
                await handle.result()
                return await handle.query(StudyWorkflow.timeline)

    events = asyncio.run(run())
    names = [e["event"] for e in events]
    assert "gate_released" in names
    assert "gate_abandoned" not in names


@pytest.mark.parametrize(
    "fixture_path",
    sorted(FIXTURES_DIR.glob("*_history.json")),
    ids=lambda p: p.name,
)
def test_existing_recorded_histories_replay_cleanly(fixture_path: Path) -> None:
    history = WorkflowHistory.from_json(
        f"replay-{fixture_path.stem}", json.loads(fixture_path.read_text())
    )
    asyncio.run(Replayer(workflows=[StudyWorkflow]).replay_workflow(history))


def test_triage_summary_omits_rationale_and_requires_string_priority_tier() -> None:
    wf = StudyWorkflow()
    assert wf.triage_summary() is None

    wf._triage = {"rationale": ["only rationale"]}
    assert wf.triage_summary() is None

    wf._triage = {"priorityTier": 123, "rationale": ["reason"]}
    assert wf.triage_summary() is None

    wf._triage = {"priorityTier": "URGENT", "rationale": ["reason"]}
    assert wf.triage_summary() == {"priorityTier": "URGENT"}
