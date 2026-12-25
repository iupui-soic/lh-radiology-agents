"""Seam tests for the read-only Study Page: GET /study/{workflow_id} (#160 Step D)."""
from __future__ import annotations

import asyncio
import json
import logging
import pathlib
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from ack import Caller
from main import create_app
from store import PriorityStore
from study import OrchestratorTimelineClient, StudyContextReader

WF = "wf_study_1"
STUDY_UID = "1.2.840.113619.2.55.3.1"
INTERNAL_SECRET = "super-secret-internal-token"


class FakeIdentity:
    def __init__(self, sessions: dict[str, Caller] | None = None) -> None:
        self.sessions = sessions or {}
        self.seen_cookies: list[str] = []

    async def whoami_session(self, jsessionid: str) -> Caller | None:
        self.seen_cookies.append(jsessionid)
        return self.sessions.get(jsessionid)


class FakeOrthanc:
    def __init__(self, studies: dict[str, dict[str, Any]] | None = None, exc: Exception | None = None) -> None:
        self.studies = studies or {}
        self.exc = exc

    async def get_study(self, orthanc_study_id: str) -> dict[str, Any]:
        if self.exc is not None:
            raise self.exc
        if orthanc_study_id not in self.studies:
            raise httpx.HTTPStatusError("404", request=httpx.Request("GET", "http://orthanc/studies"), response=httpx.Response(404))
        return self.studies[orthanc_study_id]


def _fhir_transport(
    *,
    patient: dict[str, Any] | None = None,
    service_request: dict[str, Any] | None = None,
    imaging_study_bundle: dict[str, Any] | None = None,
    imaging_study_404: bool = False,
    rest_order: dict[str, Any] | None = None,
    rest_order_search: dict[str, Any] | None = None,
    seen_requests: list[tuple[str, dict[str, str]]] | None = None,
    fail_all: bool = False,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen_requests is not None:
            seen_requests.append((request.url.path, dict(request.url.params)))
        if fail_all:
            return httpx.Response(500, json={"error": "fhir down"})
        path = request.url.path
        if path.endswith("/ImagingStudy"):
            if imaging_study_404:
                return httpx.Response(404)
            return httpx.Response(200, json=imaging_study_bundle or {"resourceType": "Bundle", "entry": []})
        if path.endswith("/radiologyorder"):
            return httpx.Response(200, json=rest_order_search or {"results": []})
        if path.endswith("/Patient/p-1"):
            if patient is None:
                return httpx.Response(404)
            return httpx.Response(200, json=patient)
        if path.endswith("/ServiceRequest/sr-1"):
            if service_request is None:
                return httpx.Response(404)
            return httpx.Response(200, json=service_request)
        if path.endswith("/radiologyorder/sr-1"):
            if rest_order is None:
                return httpx.Response(404)
            return httpx.Response(200, json=rest_order)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _orch_client(
    *,
    status_code: int = 200,
    payload: dict[str, Any] | None = None,
    raise_exc: Exception | None = None,
    seen_headers: list[dict[str, str]] | None = None,
) -> OrchestratorTimelineClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen_headers is not None:
            seen_headers.append(dict(request.headers))
        if raise_exc is not None:
            raise raise_exc
        if status_code == 404:
            return httpx.Response(404, json={"detail": "workflow not found"})
        if status_code >= 500:
            return httpx.Response(status_code, json={"detail": "error"})
        return httpx.Response(status_code, json=payload or {})

    return OrchestratorTimelineClient(
        base_url="http://orchestrator:8090",
        token=INTERNAL_SECRET,
        transport=httpx.MockTransport(handler),
    )


def _default_fhir_kwargs() -> dict[str, Any]:
    return {
        "imaging_study_bundle": {
            "resourceType": "Bundle",
            "entry": [
                {
                    "resource": {
                        "resourceType": "ImagingStudy",
                        "subject": {"reference": "Patient/p-1"},
                        "basedOn": [{"reference": "ServiceRequest/sr-1"}],
                        "identifier": [{"system": "urn:dicom:uid", "value": f"urn:oid:{STUDY_UID}"}],
                    }
                }
            ],
        },
        "patient": {
            "resourceType": "Patient",
            "id": "p-1",
            "name": [{"text": "Alice Example"}],
            "identifier": [{"value": "MRN-100"}],
            "birthDate": "1980-01-01",
            "gender": "female",
        },
        "service_request": {
            "resourceType": "ServiceRequest",
            "id": "sr-1",
            "priority": "stat",
            "reasonCode": [{"text": "Rule out pneumothorax"}],
            "code": {"text": "XR Chest"},
        },
        "rest_order": {
            "accessionNumber": "ACC-900",
            "concept": {"display": "XR Chest Portable"},
        },
    }


def _default_orchestrator_payload() -> dict[str, Any]:
    return {
        "workflowId": WF,
        "currentState": "ARCHIVED",
        "timeline": [
            {"event": "received", "state": "RECEIVED", "at": "2026-12-01T00:00:00+00:00"},
            {"event": "ready_for_read", "state": "READY_FOR_READ", "at": "2026-12-01T00:00:05+00:00"},
            {"event": "report_signed", "state": "AWAITING_RADIOLOGIST", "at": "2026-12-01T00:30:00+00:00"},
            {
                "event": "verification_held",
                "state": "AWAITING_SIGNOFF",
                "at": "2026-12-01T00:30:10+00:00",
                "ruleIds": ["impression-section-present"],
            },
            {
                "event": "gate_released",
                "state": "AWAITING_SIGNOFF",
                "at": "2026-12-01T00:45:00+00:00",
                "mechanism": "override",
                "actor": "dr.oncall",
            },
            {"event": "gate_abandoned", "state": "AWAITING_SIGNOFF", "at": "2026-12-01T00:50:00+00:00"},
            {"event": "archived", "state": "ARCHIVED", "at": "2026-12-01T01:00:00+00:00"},
        ],
        "signoffContext": {
            "verificationStatus": "FAIL",
            "requiresHumanReview": True,
            "issues": [{"ruleId": "impression-section-present", "severity": "FAIL"}],
        },
        "triage": {
            "priorityTier": "URGENT",
            "rationale": ["AI model flagged possible effusion"],
        },
    }


def _make_client(
    *,
    sessions: dict[str, Caller] | None = None,
    orch_client: OrchestratorTimelineClient | None = None,
    store: PriorityStore | None = None,
    orthanc: FakeOrthanc | None = None,
    fhir_transport: httpx.MockTransport | None = None,
) -> tuple[TestClient, PriorityStore]:
    st = store or PriorityStore(":memory:")
    if store is None:
        st.put(STUDY_UID, WF, "ROUTINE", 25, "2026-12-01T00:00:05+00:00")
    ident = FakeIdentity(sessions if sessions is not None else {
        "valid-cookie": Caller("dr.viewer (u-1)", "prov-1", "u-1")
    })
    ctx_reader = StudyContextReader(
        fhir_base_url="http://openmrs:8080/openmrs/ws/fhir2/R4",
        rest_url="http://openmrs:8080/openmrs/ws/rest/v1",
        transport=fhir_transport or _fhir_transport(**_default_fhir_kwargs()),
    )
    app = create_app(
        orthanc=orthanc or FakeOrthanc(),
        store=st,
        identity=ident,
        orchestrator_client=orch_client or _orch_client(payload=_default_orchestrator_payload()),
        study_context_reader=ctx_reader,
    )
    return TestClient(app), st


def test_missing_session_redirects_to_openmrs_login_without_basic_challenge() -> None:
    client, _ = _make_client()
    r = client.get(f"/study/{WF}", follow_redirects=False)
    assert r.status_code in (302, 303, 307)
    assert r.headers["location"] == f"/openmrs/viewer-session?next={quote(f'/openmrs/study/{WF}', safe='')}"
    assert "www-authenticate" not in {k.lower() for k in r.headers}


def test_stale_session_redirects_to_openmrs_login() -> None:
    client, _ = _make_client(sessions={})
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "expired-cookie"}, follow_redirects=False)
    assert r.status_code in (302, 303, 307)
    assert "/openmrs/viewer-session?next=" in r.headers["location"]


def test_authenticated_study_page_renders_banner_timeline_and_no_action_controls() -> None:
    client, _ = _make_client()
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    body = r.text
    assert "Alice Example" in body
    assert "MRN-100" in body
    assert "XR Chest Portable" in body
    assert "ACC-900" in body
    # Read-only: no forms or action buttons
    assert "<form" not in body.lower()
    assert "<button" not in body.lower()
    # Readable timeline labels
    assert "Study received" in body
    assert "Ready for reading" in body
    assert "Report signed" in body
    assert "Held for verification" in body
    assert "Gate released" in body
    assert "Escalation timed out" in body
    assert "Archived" in body
    # Override actor must not be presented as an authenticated clinician
    assert "dr.oncall" in body
    assert "unverified" in body.lower() or "self-reported" in body.lower()


def test_clinical_order_priority_and_ai_triage_priority_are_displayed_separately() -> None:
    client, _ = _make_client()
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    body = r.text
    assert "Clinical order priority" in body
    assert "stat" in body.lower()
    assert "Rule out pneumothorax" in body
    assert "AI triage priority" in body
    assert "URGENT" in body
    assert "AI model flagged possible effusion" not in body


def test_internal_token_sent_server_side_and_never_disclosed(caplog: pytest.LogCaptureFixture) -> None:
    seen_headers: list[dict[str, str]] = []
    client, _ = _make_client(
        orch_client=_orch_client(payload=_default_orchestrator_payload(), seen_headers=seen_headers)
    )
    with caplog.at_level(logging.DEBUG):
        r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert len(seen_headers) == 1
    assert seen_headers[0].get("x-internal-token") == INTERNAL_SECRET
    assert INTERNAL_SECRET not in r.text
    assert INTERNAL_SECRET not in caplog.text


def test_orchestrator_unavailable_falls_back_to_priority_store_with_stale_notice() -> None:
    st = PriorityStore(":memory:")
    st.put(STUDY_UID, WF, "STAT", 95, "2026-12-01T00:00:05+00:00")
    st.put_step_state(STUDY_UID, WF, "HELD", ["impression-section-present"], None,
                      "2026-12-01T00:30:10+00:00", "2026-12-01T00:30:11+00:00")
    client, _ = _make_client(
        store=st,
        orch_client=_orch_client(raise_exc=httpx.ConnectError("orchestrator down")),
    )
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    body = r.text
    assert "unavailable" in body.lower() or "cached" in body.lower()
    assert "STAT" in body
    assert "HELD" in body
    # Must not fabricate timeline events
    assert "Study received" not in body


def test_orchestrator_404_without_priority_store_returns_404() -> None:
    st = PriorityStore(":memory:")
    client, _ = _make_client(
        store=st,
        orch_client=_orch_client(status_code=404),
    )
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 404


def test_orchestrator_404_with_priority_store_falls_back_to_cached_data() -> None:
    st = PriorityStore(":memory:")
    st.put(STUDY_UID, WF, "URGENT", 70, "2026-12-01T00:00:05+00:00")
    client, _ = _make_client(
        store=st,
        orch_client=_orch_client(status_code=404),
    )
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "URGENT" in r.text
    assert "cached" in r.text.lower() or "unavailable" in r.text.lower()


def test_fhir_failure_degrades_gracefully() -> None:
    client, _ = _make_client(fhir_transport=_fhir_transport(fail_all=True))
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "Study received" in r.text


def test_html_escaping_prevents_xss() -> None:
    fhir_kw = _default_fhir_kwargs()
    fhir_kw["patient"]["name"] = [{"text": "<script>alert('p')</script>"}]
    payload = _default_orchestrator_payload()
    payload["triage"]["rationale"] = ["<img src=x onerror=alert(1)>"]
    payload["timeline"][4]["actor"] = "<svg onload=alert(2)>"
    client, _ = _make_client(
        fhir_transport=_fhir_transport(**fhir_kw),
        orch_client=_orch_client(payload=payload),
    )
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "<script>" not in r.text
    assert "<img " not in r.text
    assert "&lt;img " not in r.text
    assert "alert(1)" not in r.text
    assert "<svg " not in r.text
    assert "&lt;script&gt;" in r.text


def test_security_headers_present() -> None:
    client, _ = _make_client()
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert r.headers.get("cache-control") == "no-store"
    assert r.headers.get("x-frame-options") == "DENY"
    assert r.headers.get("referrer-policy") == "no-referrer"


@pytest.mark.parametrize(
    "bad_id",
    [
        "wf with spaces",
        "wf%09tab",
        "wf_..%5Cinstances",
        "wf_foo..bar",
        "a" * 129,
    ],
)
def test_invalid_workflow_id_returns_422(bad_id: str) -> None:
    seen_headers: list[dict[str, str]] = []
    client, _ = _make_client(
        orch_client=_orch_client(payload=_default_orchestrator_payload(), seen_headers=seen_headers)
    )
    r = client.get(f"/study/{bad_id}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 422
    assert r.headers.get("cache-control") == "no-store"
    assert r.headers.get("x-frame-options") == "DENY"
    assert r.headers.get("referrer-policy") == "no-referrer"
    assert seen_headers == []


def test_orchestrator_unavailable_without_priority_store_shows_unavailable_notice() -> None:
    st = PriorityStore(":memory:")
    client, _ = _make_client(
        store=st,
        orch_client=_orch_client(status_code=503),
    )
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "unavailable" in r.text.lower()
    assert "Study received" not in r.text


def test_malformed_fhir_json_degrades_gracefully() -> None:
    def malformed_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/ImagingStudy"):
            return httpx.Response(200, json={"resourceType": "Bundle", "entry": ["not-a-dict", None]})
        return httpx.Response(200, json="unexpected-string")

    client, _ = _make_client(fhir_transport=httpx.MockTransport(malformed_handler))
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "Study received" in r.text


def test_empty_internal_token_fails_closed_without_calling_orchestrator() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    client = OrchestratorTimelineClient(
        base_url="http://orchestrator:8090",
        token="",
        transport=httpx.MockTransport(handler),
    )
    data, status = asyncio.run(client.fetch(WF))
    assert (data, status) == (None, "unavailable")
    assert called is False


def test_compose_wires_internal_token_and_orchestrator_url() -> None:
    class _ComposeLoader(yaml.SafeLoader):
        pass

    _ComposeLoader.add_constructor(
        "!override",
        lambda loader, node: loader.construct_sequence(node)
        if isinstance(node, yaml.SequenceNode)
        else loader.construct_scalar(node),
    )

    root = pathlib.Path(__file__).resolve().parents[3]
    base = yaml.load((root / "docker-compose.yml").read_text(), Loader=_ComposeLoader)
    tls = yaml.load((root / "docker-compose.tls.yml").read_text(), Loader=_ComposeLoader)

    base_orch = base["services"]["orchestrator"]["environment"]
    base_wl = base["services"]["worklist-api"]["environment"]
    assert base_wl["ORCHESTRATOR_URL"] == "http://orchestrator:8090"
    assert base_orch["INTERNAL_API_TOKEN"] == "${INTERNAL_API_TOKEN:-dev-internal-api-secret}"
    assert base_wl["INTERNAL_API_TOKEN"] == "${INTERNAL_API_TOKEN:-dev-internal-api-secret}"

    tls_orch = tls["services"]["orchestrator"]["environment"]
    tls_wl = tls["services"]["worklist-api"]["environment"]
    assert tls_orch["INTERNAL_API_TOKEN"].startswith("${INTERNAL_API_TOKEN:?")
    assert tls_wl["INTERNAL_API_TOKEN"] == tls_orch["INTERNAL_API_TOKEN"]


def test_imaging_study_search_uses_urn_oid_prefix() -> None:
    seen: list[tuple[str, dict[str, str]]] = []
    fhir_kw = _default_fhir_kwargs()
    client, _ = _make_client(fhir_transport=_fhir_transport(**fhir_kw, seen_requests=seen))
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    imaging_reqs = [(p, q) for p, q in seen if p.endswith("/ImagingStudy")]
    assert imaging_reqs
    assert imaging_reqs[0][1].get("identifier") == f"urn:dicom:uid|urn:oid:{STUDY_UID}"


def test_o3_fallback_resolves_via_orthanc_accession_and_radiologyorder_when_imaging_study_404s() -> None:
    seen: list[tuple[str, dict[str, str]]] = []
    fhir_kw = _default_fhir_kwargs()
    fhir_kw["imaging_study_404"] = True
    fhir_kw["rest_order_search"] = {
        "results": [{"uuid": "sr-1", "urgency": "STAT", "patient": {"uuid": "p-1"}}]
    }
    orthanc = FakeOrthanc({
        "study_1": {"MainDicomTags": {"AccessionNumber": "ACC-900", "StudyInstanceUID": STUDY_UID}}
    })
    client, _ = _make_client(
        orthanc=orthanc,
        fhir_transport=_fhir_transport(**fhir_kw, seen_requests=seen),
    )
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "Alice Example" in r.text
    assert "ACC-900" in r.text
    assert "Full report" in r.text
    assert "Patient chart" in r.text
    assert "View images" in r.text
    order_reqs = [(p, q) for p, q in seen if p.endswith("/radiologyorder")]
    assert order_reqs
    assert order_reqs[0][1].get("accessionNumber") == "ACC-900"


def test_study_uid_recovered_from_orchestrator_when_priority_store_is_empty() -> None:
    st = PriorityStore(":memory:")  # empty (e.g. RECEIVED or restaged)
    payload = _default_orchestrator_payload()
    payload["studyInstanceUID"] = STUDY_UID
    client, _ = _make_client(
        store=st,
        orch_client=_orch_client(payload=payload),
    )
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "Alice Example" in r.text
    assert "View images" in r.text


def test_view_images_link_renders_even_when_fhir_fails() -> None:
    client, _ = _make_client(fhir_transport=_fhir_transport(fail_all=True))
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "View images" in r.text
    assert f"StudyInstanceUIDs={quote(STUDY_UID, safe='')}" in r.text


def test_malformed_nested_fhir_and_rest_fields_degrade_gracefully() -> None:
    fhir_kw = _default_fhir_kwargs()
    fhir_kw["patient"] = {
        "resourceType": "Patient",
        "id": "p-1",
        "name": "not-a-list",
        "identifier": 123,
        "birthDate": 19800101,
        "gender": ["female"],
    }
    fhir_kw["service_request"] = {
        "resourceType": "ServiceRequest",
        "id": "sr-1",
        "priority": 42,
        "reasonCode": "not-a-list",
        "code": ["not-a-dict"],
    }
    fhir_kw["rest_order"] = {
        "accessionNumber": 999,
        "concept": "not-a-dict",
    }
    payload = _default_orchestrator_payload()
    payload["triage"]["rationale"] = "not-a-list"
    payload["timeline"][3]["ruleIds"] = 123
    client, _ = _make_client(
        fhir_transport=_fhir_transport(**fhir_kw),
        orch_client=_orch_client(payload=payload),
    )
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "Study received" in r.text
    assert "not-a-list" not in r.text


def test_priority_store_has_workflow_id_index_on_study_step_state() -> None:
    st = PriorityStore(":memory:")
    indexes = {
        row[0]
        for row in st._db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'study_step_state'"
        ).fetchall()
    }
    assert "ix_study_step_state_wf" in indexes


def test_orthanc_study_id_is_url_encoded() -> None:
    seen_ids: list[str] = []

    class _SpyOrthanc(FakeOrthanc):
        async def get_study(self, orthanc_study_id: str) -> dict[str, Any]:
            seen_ids.append(orthanc_study_id)
            return {"MainDicomTags": {"AccessionNumber": "ACC-900", "StudyInstanceUID": STUDY_UID}}

    client, _ = _make_client(orthanc=_SpyOrthanc())
    r = client.get("/study/wf_abc%231", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert seen_ids == ["abc%231"]


def test_rest_order_reason_used_as_fallback_when_fhir_has_no_reason() -> None:
    seen: list[tuple[str, dict[str, str]]] = []
    fhir_kw = _default_fhir_kwargs()
    fhir_kw["service_request"] = {
        "resourceType": "ServiceRequest",
        "id": "sr-1",
        "code": {"text": "Chest Radiograph"},
    }
    fhir_kw["rest_order"] = {
        "accessionNumber": "ACC-900",
        "concept": {"display": "Chest Radiograph"},
        "orderReason": {"display": "Fever"},
        "orderReasonNonCoded": None,
    }
    client, _ = _make_client(fhir_transport=_fhir_transport(**fhir_kw, seen_requests=seen))
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "Clinical order priority:</strong> Unspecified — Fever" in r.text
    rest_order_reqs = [(p, q) for p, q in seen if p.endswith("/radiologyorder/sr-1")]
    assert rest_order_reqs
    assert "orderReason:(display)" in rest_order_reqs[0][1].get("v", "")


def test_fhir_order_reasons_preferred_when_available() -> None:
    fhir_kw = _default_fhir_kwargs()
    fhir_kw["rest_order"] = {
        "accessionNumber": "ACC-900",
        "concept": {"display": "Chest Radiograph"},
        "orderReason": {"display": "Fever"},
        "orderReasonNonCoded": None,
    }
    client, _ = _make_client(fhir_transport=_fhir_transport(**fhir_kw))
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "Clinical order priority:</strong> stat — Rule out pneumothorax" in r.text
    assert "Fever" not in r.text


def test_duplicate_reason_across_fhir_and_rest_is_not_repeated() -> None:
    fhir_kw = _default_fhir_kwargs()
    fhir_kw["service_request"] = {
        "resourceType": "ServiceRequest",
        "id": "sr-1",
        "priority": "stat",
        "code": {"text": "Chest Radiograph"},
        "reasonCode": [{"text": "Fever"}],
    }
    fhir_kw["rest_order"] = {
        "accessionNumber": "ACC-900",
        "concept": {"display": "Chest Radiograph"},
        "orderReason": {"display": "Fever"},
        "orderReasonNonCoded": "Fever",
    }
    client, _ = _make_client(fhir_transport=_fhir_transport(**fhir_kw))
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "Clinical order priority:</strong> stat — Fever" in r.text
    assert r.text.count("Fever") == 1


@pytest.mark.parametrize(
    "rest_order",
    [
        {
            "accessionNumber": "ACC-900",
            "concept": {"display": "Chest Radiograph"},
            "orderReason": None,
            "orderReasonNonCoded": None,
        },
        {
            "accessionNumber": "ACC-900",
            "concept": {"display": "Chest Radiograph"},
            "orderReason": "malformed",
            "orderReasonNonCoded": "   ",
        },
    ],
)
def test_null_or_malformed_rest_order_reason_degrades_gracefully(rest_order: dict[str, Any]) -> None:
    fhir_kw = _default_fhir_kwargs()
    fhir_kw["service_request"] = {
        "resourceType": "ServiceRequest",
        "id": "sr-1",
        "priority": "stat",
        "code": {"text": "Chest Radiograph"},
    }
    fhir_kw["rest_order"] = rest_order
    client, _ = _make_client(fhir_transport=_fhir_transport(**fhir_kw))
    r = client.get(f"/study/{WF}", cookies={"JSESSIONID": "valid-cookie"})
    assert r.status_code == 200
    assert "Clinical order priority:</strong> stat</li>" in r.text
