"""Tests for GET /internal/workflows/{workflow_id}/timeline (#160 Step C)."""
from __future__ import annotations

import asyncio
import inspect
import json
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from httpx import ASGITransport
from temporalio.client import WorkflowExecutionStatus, WorkflowQueryFailedError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.worker import _workflow_instance

import orchestrator.ingress as ingress
from orchestrator.workflow import StudyWorkflow

_TOKEN = "internal-test-secret"
WF = "wf_internal_1"


_UNSET = object()


class _FakeHandle:
    def __init__(
        self,
        *,
        state: str = "AWAITING_SIGNOFF",
        timeline: list[dict[str, Any]] | None = None,
        signoff_context: dict[str, Any] | None = None,
        status: WorkflowExecutionStatus = WorkflowExecutionStatus.RUNNING,
        result_data: dict[str, Any] | None = None,
        study_uid: str | None = "1.2.3.4.5",
        triage: Any = _UNSET,
        describe_exc: Exception | None = None,
        query_exc: Exception | None = None,
    ) -> None:
        self.state = state
        self.study_uid = study_uid
        self.triage = (
            {"priorityTier": "URGENT", "rationale": ["live triage rationale"]}
            if triage is _UNSET
            else triage
        )
        self.timeline = timeline if timeline is not None else [
            {"event": "received", "state": "RECEIVED", "at": "2026-12-01T00:00:00+00:00"},
            {"event": "ready_for_read", "state": "READY_FOR_READ", "at": "2026-12-01T00:00:05+00:00"},
            {"event": "report_signed", "state": "AWAITING_RADIOLOGIST", "at": "2026-12-01T01:00:00+00:00"},
            {
                "event": "verification_held",
                "state": "AWAITING_SIGNOFF",
                "at": "2026-12-01T01:00:10+00:00",
                "ruleIds": ["impression-section-present"],
            },
        ]
        self.signoff_context = signoff_context if signoff_context is not None else {
            "state": state,
            "verificationStatus": "FAIL",
            "requiresHumanReview": True,
            "issues": [
                {
                    "ruleId": "impression-section-present",
                    "severity": "FAIL",
                    "message": "SECRET REPORT TEXT",
                    "location": "impression",
                }
            ],
        }
        self.status = status
        self.result_data = result_data
        self.describe_exc = describe_exc
        self.query_exc = query_exc

    async def describe(self) -> SimpleNamespace:
        if self.describe_exc:
            raise self.describe_exc
        return SimpleNamespace(status=self.status)

    async def query(self, q: Any, *args: Any) -> Any:
        if self.query_exc:
            raise self.query_exc
        if q is StudyWorkflow.current_state:
            return self.state
        if q is StudyWorkflow.timeline:
            return self.timeline
        if q is StudyWorkflow.signoff_context:
            return self.signoff_context
        if q is StudyWorkflow.study_instance_uid:
            return self.study_uid
        if q is StudyWorkflow.triage_summary:
            return self.triage
        raise AssertionError(f"unexpected query {q}")

    async def result(self) -> dict[str, Any]:
        if self.status != WorkflowExecutionStatus.COMPLETED:
            raise AssertionError("result() must never be awaited on a non-completed workflow")
        return self.result_data or {}


class _FakeClient:
    def __init__(self, handle: _FakeHandle) -> None:
        self.handle = handle

    def get_workflow_handle(self, workflow_id: str) -> _FakeHandle:
        return self.handle


def _get(
    handle: _FakeHandle | None,
    *,
    workflow_id: str = WF,
    token: str | None = _TOKEN,
    configured_token: str = _TOKEN,
    temporal_exc: Exception | None = None,
) -> httpx.Response:
    async def go() -> httpx.Response:
        saved_client = ingress._client
        saved_token = ingress.INTERNAL_API_TOKEN
        ingress._client = _FakeClient(handle) if handle is not None else None
        ingress.INTERNAL_API_TOKEN = configured_token

        async def _fake_temporal() -> Any:
            if temporal_exc is not None:
                raise temporal_exc
            return ingress._client

        saved_temporal_fn = ingress._temporal
        if temporal_exc is not None:
            ingress._temporal = _fake_temporal  # type: ignore[assignment]
        try:
            transport = ASGITransport(app=ingress.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                headers = {"X-Internal-Token": token} if token is not None else {}
                return await c.get(
                    f"/internal/workflows/{quote(workflow_id, safe='')}/timeline",
                    headers=headers,
                )
        finally:
            ingress._client = saved_client
            ingress.INTERNAL_API_TOKEN = saved_token
            ingress._temporal = saved_temporal_fn

    return asyncio.run(go())


def test_missing_token_is_401() -> None:
    r = _get(None, token=None, temporal_exc=AssertionError("Temporal must not be called"))
    assert r.status_code == 401


def test_invalid_token_is_401() -> None:
    r = _get(None, token="wrong-token", temporal_exc=AssertionError("Temporal must not be called"))
    assert r.status_code == 401


def test_unconfigured_token_fails_closed_with_503() -> None:
    r = _get(None, token="anything", configured_token="", temporal_exc=AssertionError("Temporal must not be called"))
    assert r.status_code == 503


def test_existing_running_workflow_returns_sanitized_timeline() -> None:
    r = _get(_FakeHandle())
    assert r.status_code == 200
    body = r.json()
    assert body["workflowId"] == WF
    assert body["currentState"] == "AWAITING_SIGNOFF"
    assert [e["event"] for e in body["timeline"]] == [
        "received",
        "ready_for_read",
        "report_signed",
        "verification_held",
    ]
    assert body["signoffContext"] == {
        "verificationStatus": "FAIL",
        "requiresHumanReview": True,
        "issues": [{"ruleId": "impression-section-present", "severity": "FAIL"}],
    }
    assert body["studyInstanceUID"] == "1.2.3.4.5"
    assert body["triage"] == {"priorityTier": "URGENT"}


def test_closed_workflow_returns_timeline_and_triage_from_result() -> None:
    handle = _FakeHandle(
        state="ARCHIVED",
        status=WorkflowExecutionStatus.COMPLETED,
        triage=None,
        timeline=[
            {"event": "received", "state": "RECEIVED", "at": "2026-12-01T00:00:00+00:00"},
            {"event": "archived", "state": "ARCHIVED", "at": "2026-12-01T02:00:00+00:00"},
        ],
        signoff_context={"state": "ARCHIVED", "verificationStatus": "PASS", "requiresHumanReview": False, "issues": []},
        result_data={
            "workflowId": WF,
            "finalState": "ARCHIVED",
            "triage": {
                "priorityTier": "STAT",
                "priorityScore": 95,
                "rationale": ["order priority=stat (+40)", "pneumothorax keyword (+30)"],
                "patientName": "MUST_NOT_LEAK",
            },
        },
    )
    r = _get(handle)
    assert r.status_code == 200
    body = r.json()
    assert body["currentState"] == "ARCHIVED"
    assert [e["event"] for e in body["timeline"]] == ["received", "archived"]
    assert body["triage"] == {"priorityTier": "STAT"}


def test_unknown_workflow_is_404() -> None:
    err = RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    r = _get(_FakeHandle(describe_exc=err))
    assert r.status_code == 404


def test_temporal_unavailable_is_502() -> None:
    r = _get(None, temporal_exc=RuntimeError("temporal down"))
    assert r.status_code == 502


def test_phi_and_sensitive_fields_are_stripped() -> None:
    handle = _FakeHandle(
        timeline=[
            {
                "event": "gate_released",
                "state": "AWAITING_SIGNOFF",
                "at": "2026-12-01T02:00:00+00:00",
                "mechanism": "override",
                "actor": "dr.oncall",
                "reason": "PHI-SENSITIVE-FREE-TEXT",
                "patientName": "Jane Doe",
            }
        ],
        signoff_context={
            "state": "AWAITING_SIGNOFF",
            "verificationStatus": "FAIL",
            "requiresHumanReview": True,
            "issues": [
                {
                    "ruleId": "critical-comm-required",
                    "severity": "FAIL",
                    "message": "SENSITIVE-MESSAGE",
                    "location": "SENSITIVE-LOCATION",
                }
            ],
        },
    )
    r = _get(handle)
    assert r.status_code == 200
    raw = json.dumps(r.json())
    assert "PHI-SENSITIVE-FREE-TEXT" not in raw
    assert "Jane Doe" not in raw
    assert "SENSITIVE-MESSAGE" not in raw
    assert "SENSITIVE-LOCATION" not in raw


def test_older_worker_without_timeline_query_falls_back_to_empty_list() -> None:
    class _LegacyHandle(_FakeHandle):
        async def query(self, q: Any, *args: Any) -> Any:
            if q in (StudyWorkflow.timeline, StudyWorkflow.study_instance_uid, StudyWorkflow.triage_summary):
                raise WorkflowQueryFailedError(f"Query handler for '{q.__name__}' expected but not found, "
                                               "known queries: [current_state signoff_context]")
            return await super().query(q, *args)

    r = _get(_LegacyHandle())
    assert r.status_code == 200
    body = r.json()
    assert body["currentState"] == "AWAITING_SIGNOFF"
    assert body["timeline"] == []
    assert body["studyInstanceUID"] is None
    assert body["triage"] is None


def test_the_fallback_looks_for_the_words_temporalio_uses() -> None:
    """The library gives a missing query no error code, only a sentence. If an upgrade rewords it,
    this fails, and `_NO_SUCH_QUERY` has to follow."""
    dispatch = inspect.getsource(_workflow_instance._WorkflowInstanceImpl._apply_query_workflow)
    assert ingress._NO_SUCH_QUERY in dispatch


def test_timeline_query_transport_failure_returns_502() -> None:
    class _FailingTimelineHandle(_FakeHandle):
        async def query(self, q: Any, *args: Any) -> Any:
            if q is StudyWorkflow.timeline:
                raise RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")
            return await super().query(q, *args)

    r = _get(_FailingTimelineHandle())
    assert r.status_code == 502


def test_nested_dicts_or_lists_in_scalar_timeline_fields_are_dropped() -> None:
    handle = _FakeHandle(
        timeline=[
            {
                "event": "verification_held",
                "state": "AWAITING_SIGNOFF",
                "at": "2026-12-01T01:00:00+00:00",
                "actor": {"nested": "bad"},
                "mechanism": ["unexpected", "list"],
                "ruleIds": ["rule-1", 123],
            }
        ]
    )
    r = _get(handle)
    assert r.status_code == 200
    entry = r.json()["timeline"][0]
    assert entry == {
        "event": "verification_held",
        "state": "AWAITING_SIGNOFF",
        "at": "2026-12-01T01:00:00+00:00",
        "ruleIds": ["rule-1"],
    }


def test_other_workflow_query_failed_error_returns_502() -> None:
    class _BrokenTimelineHandle(_FakeHandle):
        async def query(self, q: Any, *args: Any) -> Any:
            if q is StudyWorkflow.timeline:
                raise WorkflowQueryFailedError("unexpected internal query bug")
            return await super().query(q, *args)

    r = _get(_BrokenTimelineHandle())
    assert r.status_code == 502


@pytest.mark.parametrize(
    "bad_id",
    [
        "wf with spaces",
        "wf\twith\ttab",
        "wf\x00null",
        "wf_foo..bar",
        "wf_..%5Cbad",
        "a" * 129,
    ],
)
def test_malformed_workflow_id_returns_422_without_calling_temporal(bad_id: str) -> None:
    r = _get(None, workflow_id=bad_id, temporal_exc=AssertionError("Temporal must not be called"))
    assert r.status_code == 422


def test_non_list_signoff_issues_degrades_to_empty_list() -> None:
    handle = _FakeHandle(
        signoff_context={
            "state": "AWAITING_SIGNOFF",
            "verificationStatus": "FAIL",
            "requiresHumanReview": True,
            "issues": 123,
        }
    )
    r = _get(handle)
    assert r.status_code == 200
    assert r.json()["signoffContext"]["issues"] == []


@pytest.mark.parametrize(
    "raw_triage",
    [
        None,
        "not-a-dict",
        {},
        {"rationale": ["only rationale"]},
        {"priorityTier": None, "rationale": ["reason"]},
        {"priorityTier": 42, "rationale": ["reason"]},
    ],
)
def test_sanitize_triage_returns_none_when_priority_tier_missing_or_non_string(
    raw_triage: Any,
) -> None:
    assert ingress._sanitize_triage(raw_triage) is None


def test_sanitize_triage_retains_priority_tier_and_strips_rationale() -> None:
    assert ingress._sanitize_triage(
        {"priorityTier": "URGENT", "priorityScore": 80, "rationale": ["reason"]}
    ) == {"priorityTier": "URGENT"}
