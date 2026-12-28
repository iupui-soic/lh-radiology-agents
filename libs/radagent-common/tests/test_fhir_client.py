"""Unit tests for Fhir2Client.poll_finalized_reports (issue #12).

Mocks the fhir2 HTTP layer (no live server) and checks: the query pages by INCLUSIVE `_lastUpdated`
(NOT the `status` param, which 400s on live fhir2), the sign-off statuses (final/amended/corrected,
#66) are filtered client-side, Bundle `next` pages are followed, and the high-water cursor is the
max lastUpdated across ALL entries. Each report is projected to a lean, PHI-free record.
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from unittest import mock

import httpx
import pytest
import yaml

from radagent_common.fhir_client import (
    Fhir2Client,
    finalized_report_record,
    _write_transport_is_secure,
    _guard_write_transport,
    _guard_read_transport,
    _read_transport_is_secure,
    InsecureReadTransportError,
    InsecureWriteTransportError,
)

# A loopback base URL the write-transport guard (#30) always permits. The pre-sign write LOGIC tests
# below exercise idempotency and authorship, not transport, so they run over loopback rather than the
# default plaintext-remote openmrs URL, which the hoisted guard now refuses without the opt-in. Using
# loopback -- not FHIR2_ALLOW_INSECURE_WRITE -- keeps them independent of that env var, which the
# transport tests mutate.
_LOOPBACK_BASE = "http://localhost:8080/openmrs/ws/fhir2/R4"

_FINAL = {
    "resourceType": "DiagnosticReport", "id": "rep-1", "status": "final",
    "basedOn": [{"reference": "ServiceRequest/sr-1"}],
    "identifier": [{"type": {"coding": [{"code": "ACSN"}]}, "value": "ACC-CXR-001"}],
    "issued": "2026-06-27T12:30:00Z",
    "meta": {"lastUpdated": "2026-06-27T12:30:05Z"},
}
_PRELIM = {
    "resourceType": "DiagnosticReport", "id": "rep-2", "status": "preliminary",
    "meta": {"lastUpdated": "2026-06-27T12:31:00Z"},  # newest overall, but NOT final
}
_FINAL2 = {
    "resourceType": "DiagnosticReport", "id": "rep-3", "status": "final",
    "meta": {"lastUpdated": "2026-06-27T12:40:00Z"},
}


def _bundle(*resources, next_url=None):
    b = {"resourceType": "Bundle", "type": "searchset",
         "entry": [{"resource": r} for r in resources]}
    if next_url:
        b["link"] = [{"relation": "next", "url": next_url}]
    return b


def test_poll_uses_inclusive_ge_filters_final_and_reports_high_water():
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append((path, params))
        return _bundle(_FINAL, _PRELIM)

    client._get = fake_get  # type: ignore[assignment]
    reports, high_water = asyncio.run(client.poll_finalized_reports("2026-06-27T00:00:00Z"))

    # Inclusive ge (NOT gt, NOT status=final) so a same-second report is never lost.
    assert calls[0] == ("DiagnosticReport",
                        {"_lastUpdated": "ge2026-06-27T00:00:00Z", "_sort": "_lastUpdated"})
    # Only the finalized report survives the client-side status filter.
    assert [r["diagnosticReportId"] for r in reports] == ["DiagnosticReport/rep-1"]
    assert reports[0]["serviceRequestRef"] == "ServiceRequest/sr-1"
    assert reports[0]["accessionNumber"] == "ACC-CXR-001"
    # High-water = max lastUpdated across ALL entries (incl. the non-final one) so the poller
    # advances past non-final reports instead of stalling.
    assert high_water == "2026-06-27T12:31:00Z"
    assert set(reports[0]) == {"diagnosticReportId", "status", "serviceRequestRef",
                              "accessionNumber", "signedAt", "lastUpdatedCursor"}


def test_poll_returns_addenda_amended_and_corrected_but_not_preliminary():
    """RIS sign-off detection covers the FINAL sign-off AND later ADDENDA (#56 (a) / #66): an
    amended or corrected DiagnosticReport is returned too, each carrying its status so the poller
    routes it to report_addended. The pre-sign AI draft (`preliminary`, #26) stays excluded -- it is
    not a human sign-off. High-water still advances across ALL entries, addenda included."""
    client = Fhir2Client()
    amended = {"resourceType": "DiagnosticReport", "id": "rep-amd", "status": "amended",
               "meta": {"lastUpdated": "2026-06-27T14:00:00Z"}}
    corrected = {"resourceType": "DiagnosticReport", "id": "rep-cor", "status": "corrected",
                 "meta": {"lastUpdated": "2026-06-27T15:00:00Z"}}

    async def fake_get(path, params=None):
        return _bundle(_FINAL, amended, _PRELIM, corrected)

    client._get = fake_get  # type: ignore[assignment]
    reports, high_water = asyncio.run(client.poll_finalized_reports("2026-06-27T00:00:00Z"))

    got = {r["diagnosticReportId"]: r["status"] for r in reports}
    assert got == {
        "DiagnosticReport/rep-1": "final",
        "DiagnosticReport/rep-amd": "amended",
        "DiagnosticReport/rep-cor": "corrected",
    }, "addenda (amended/corrected) must be polled alongside final; preliminary must stay excluded"
    assert high_water == "2026-06-27T15:00:00Z"


def test_poll_follows_bundle_next_link():
    client = Fhir2Client()
    page1 = _bundle(_PRELIM, next_url="http://fhir/DiagnosticReport?page=2")  # page 1: no final
    page2 = _bundle(_FINAL2)
    responses = [page1, page2]
    paths = []

    async def fake_get(path, params=None):
        paths.append(path)
        return responses.pop(0)

    client._get = fake_get  # type: ignore[assignment]
    reports, high_water = asyncio.run(client.poll_finalized_reports("2026-06-27T00:00:00Z"))

    # The final report on page 2 is collected — not dropped by reading only page 1.
    assert [r["diagnosticReportId"] for r in reports] == ["DiagnosticReport/rep-3"]
    # Page 2 was fetched by its absolute next URL.
    assert paths == ["DiagnosticReport", "http://fhir/DiagnosticReport?page=2"]
    assert high_water == "2026-06-27T12:40:00Z"


def test_poll_empty_bundle():
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return {"resourceType": "Bundle", "type": "searchset"}

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.poll_finalized_reports("2026-06-27T00:00:00Z")) == ([], None)


def test_finalized_record_tolerates_missing_refs():
    rec = finalized_report_record({"id": "x", "status": "final"})
    assert rec["diagnosticReportId"] == "DiagnosticReport/x"
    assert rec["serviceRequestRef"] is None
    assert rec["accessionNumber"] is None
    assert rec["lastUpdatedCursor"] is None


# --- resolve_order_by_accession (issue #11) --------------------------------
_SR = {
    "resourceType": "ServiceRequest", "id": "sr-9",
    "subject": {"reference": "Patient/pat-9"},
    "identifier": [{"type": {"coding": [{"code": "ACSN"}]}, "value": "ACC-9"}],
}


def test_resolve_by_accession_returns_patient_and_order_refs():
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append((path, params))
        return _bundle(_SR)

    client._get = fake_get  # type: ignore[assignment]
    resolved = asyncio.run(client.resolve_order_by_accession("ACC-9"))
    # Searches ServiceRequest by its identifier (the accession) -- not by status, which 400s.
    assert calls[0] == ("ServiceRequest", {"identifier": "ACC-9"})
    assert resolved == {"fhirPatientId": "Patient/pat-9",
                        "fhirServiceRequestId": "ServiceRequest/sr-9"}


def test_resolve_by_accession_none_on_miss():
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return {"resourceType": "Bundle", "type": "searchset"}

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.resolve_order_by_accession("NOPE")) is None


def test_resolve_by_accession_skips_serviceRequest_without_subject():
    client = Fhir2Client()
    partial = {"resourceType": "ServiceRequest", "id": "sr-x"}  # no subject -> not resolvable

    async def fake_get(path, params=None):
        return _bundle(partial)

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.resolve_order_by_accession("ACC-X")) is None


def test_resolve_by_accession_empty_accession_makes_no_call():
    client = Fhir2Client()
    called = False

    async def fake_get(path, params=None):
        nonlocal called
        called = True
        return _bundle()

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.resolve_order_by_accession("")) is None
    assert called is False  # empty accession short-circuits, no fhir2 round-trip


# --- the order's triage signals ride along with the refs (issue #61) --------
def _resolve(resource: dict):
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle(resource)

    client._get = fake_get  # type: ignore[assignment]
    return asyncio.run(client.resolve_order_by_accession("ACC-9"))


def test_resolve_carries_priority_and_reason_codes():
    resolved = _resolve({**_SR, "priority": "stat", "reasonCode": [
        {"coding": [{"system": "http://hl7.org/fhir/sid/icd-10", "code": "J93.1"}]}]})
    # Without these two the study reaches triage with no urgency at all and scores ROUTINE (#61).
    assert resolved["priority"] == "stat"
    assert resolved["reasonCode"] == ["J93.1"]


def test_resolve_omits_the_signals_the_order_does_not_carry():
    # An order with neither is not an error -- it resolves to the join ref alone, as before #61.
    assert _resolve(_SR) == {"fhirPatientId": "Patient/pat-9",
                             "fhirServiceRequestId": "ServiceRequest/sr-9"}


def test_resolve_drops_a_priority_outside_the_envelope_enum():
    # order.priority is a schema ENUM. A fhir2 answering "emergency" must yield no priority rather
    # than a value that fails StudyContext validation and drops the study on the floor.
    resolved = _resolve({**_SR, "priority": "emergency"})
    assert "priority" not in resolved


def test_resolve_takes_every_coding_and_dedupes():
    resolved = _resolve({**_SR, "reasonCode": [
        {"coding": [{"system": "http://hl7.org/fhir/sid/icd-10", "code": "J93.1"},
                    {"system": "http://snomed.info/sct", "code": "36118008"}]},
        {"coding": [{"code": "J93.1"}]},          # same code again, different concept
        {"coding": [{"code": "R07.9"}]},
    ]})
    assert resolved["reasonCode"] == ["J93.1", "36118008", "R07.9"]


def test_resolve_never_carries_a_reason_narrative():
    # `text` on a reason is where a clinician's free-text ends up -- PHI's front door. A concept
    # with no coding contributes NOTHING, and the narrative never reaches the wire (Golden rule 2).
    resolved = _resolve({**_SR, "reasonCode": [
        {"text": "Mrs Patel, ?tension pneumothorax, deteriorating on the ward"}]})
    assert "reasonCode" not in resolved
    assert "Patel" not in str(resolved)


# --- get_report_conclusion (issue #16) -------------------------------------
def test_get_report_conclusion_reads_the_typed_ref():
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append(path)
        return {"resourceType": "DiagnosticReport", "id": "rep-1",
                "conclusion": "Large left pneumothorax."}

    client._get = fake_get  # type: ignore[assignment]
    text = asyncio.run(client.get_report_conclusion("DiagnosticReport/rep-1"))
    # A prefixed ref is fetched as-is; a bare id would be prefixed with DiagnosticReport/.
    assert calls == ["DiagnosticReport/rep-1"]
    assert text == "Large left pneumothorax."


def test_get_report_conclusion_prefixes_a_bare_id():
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append(path)
        return {"resourceType": "DiagnosticReport", "id": "rep-1", "conclusion": "x"}

    client._get = fake_get  # type: ignore[assignment]
    asyncio.run(client.get_report_conclusion("rep-1"))
    assert calls == ["DiagnosticReport/rep-1"]


def test_get_report_conclusion_none_when_absent_or_blank():
    client = Fhir2Client()

    async def no_conclusion(path, params=None):
        return {"resourceType": "DiagnosticReport", "id": "rep-1"}  # no conclusion field

    client._get = no_conclusion  # type: ignore[assignment]
    assert asyncio.run(client.get_report_conclusion("DiagnosticReport/rep-1")) is None

    async def blank_conclusion(path, params=None):
        return {"resourceType": "DiagnosticReport", "conclusion": "   "}

    client._get = blank_conclusion  # type: ignore[assignment]
    assert asyncio.run(client.get_report_conclusion("DiagnosticReport/rep-1")) is None


def test_get_report_conclusion_empty_id_makes_no_call():
    client = Fhir2Client()
    called = False

    async def fake_get(path, params=None):
        nonlocal called
        called = True
        return {}

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.get_report_conclusion("")) is None
    assert called is False  # empty id short-circuits, no fhir2 round-trip


# --- the full text behind a cut conclusion (#168) ----------------------------
_CUT = "[TRUNCATED BY ris-sign-bridge: fhir2 caps conclusion at 1024 chars; full text in RIS] "
_FULL = "FINDINGS:\nLarge left pneumothorax.\nThe heart is normal.\n\nIMPRESSION: Pneumothorax."
_KEPT = "normal.   IMPRESSION: Pneumothorax."        # the end of it, on one line as fhir2 has it
_SIGNED_TEXT = "5c2e9d5a-1aa7-5cfd-930c-264a0c7118ab"
_DRAFT_TEXT = "56d35154-4ac9-5e41-90c9-541f95f77c7d"


def _text_obs(text=_FULL, concept=_SIGNED_TEXT):
    return {"resourceType": "Observation", "code": {"coding": [{"code": concept}]}, "valueString": text}


def _read_report(conclusion, observations, links=None, status="final"):
    """get_report_conclusion on a report linking `observations`; returns (text, paths fetched)."""
    rows = {f"Observation/{i}": o for i, o in enumerate(observations)}
    report = {"resourceType": "DiagnosticReport", "id": "rep-1", "status": status, "conclusion": conclusion,
              "result": links if links is not None else [{"reference": ref} for ref in rows]}
    client, calls = Fhir2Client(), []

    async def fake_get(path, params=None):
        calls.append(path)
        if path == "DiagnosticReport/rep-1":
            return report
        if isinstance(rows[path], Exception):
            raise rows[path]
        return rows[path]

    client._get = fake_get  # type: ignore[assignment]
    return asyncio.run(client.get_report_conclusion("rep-1")), calls


@pytest.mark.parametrize("before", [[], [_text_obs("120 mg/dL", "a-lab-concept")], [httpx.ConnectError("down")]],
                         ids=["alone", "after another result", "after a result that cannot be read"])
def test_a_cut_conclusion_is_read_as_the_full_text(before):
    text, _ = _read_report(_CUT + _KEPT, [*before, _text_obs()])
    assert text == _FULL, "with the line breaks the conclusion lost"


def test_a_conclusion_that_was_not_cut_is_read_as_it_is():
    """It says itself that nothing is missing, so a link left on the report is not even fetched."""
    text, calls = _read_report("IMPRESSION: Pneumothorax.", [_text_obs()])
    assert text == "IMPRESSION: Pneumothorax." and calls == ["DiagnosticReport/rep-1"]


@pytest.mark.parametrize("observation", [
    _text_obs("FINDINGS: Clear lungs.\nIMPRESSION: Normal chest."),       # an earlier sign's text
    _text_obs(concept="d357eeee-e364-5024-980c-05007385de31"),           # the AI draft's, not a signed one
    _text_obs(concept=_DRAFT_TEXT),                                      # nor a radiologist's draft (#164)
    _text_obs(text=None), {"resourceType": "Observation"},
    httpx.ConnectError("down"), ValueError("not JSON"),
    httpx.HTTPStatusError("gone", request=httpx.Request("GET", "http://f"), response=httpx.Response(410)),
], ids=["another report's text", "the AI draft's", "a draft's", "no text", "no code", "no answer", "not JSON",
        "voided"])
def test_without_the_right_full_text_the_cut_one_is_read(observation, caplog):
    text, _ = _read_report(_CUT + _KEPT, [observation])
    assert text == _CUT + _KEPT
    assert "pneumothorax" not in caplog.text.lower(), "a log line never carries report text"


def test_a_radiologists_draft_is_read_in_full_too():
    """The RIS saves it on Save Draft, under a concept of its own, for the check before Complete (#164)."""
    assert _read_report(_CUT + _KEPT, [_text_obs(concept=_DRAFT_TEXT)], status="preliminary")[0] == _FULL
    assert _read_report(_CUT + _KEPT, [_text_obs()], status="preliminary")[0] == _CUT + _KEPT


def test_a_result_that_is_not_an_observation_is_never_fetched():
    text, calls = _read_report(_CUT + _KEPT, [], links=[{"reference": "ServiceRequest/1"}, {"display": "x"}, {}])
    assert text == _CUT + _KEPT and calls == ["DiagnosticReport/rep-1"]


def test_a_conclusion_that_is_only_the_marker_matches_no_text():
    assert _read_report(_CUT, [_text_obs()])[0] == _CUT


def test_the_signed_text_concept_can_be_overridden(monkeypatch):
    monkeypatch.setenv("FHIR2_SIGNED_REPORT_TEXT_CONCEPT", "another-concept")
    assert _read_report(_CUT + _KEPT, [_text_obs()])[0] == _CUT + _KEPT
    assert _read_report(_CUT + _KEPT, [_text_obs(concept="another-concept")])[0] == _FULL


# --- write_presign_impression (issue #26) ----------------------------------

def test_write_presign_impression_creates_when_no_existing_draft():
    client = Fhir2Client(base_url=_LOOPBACK_BASE)
    get_calls = []
    post_calls = []

    async def fake_get(path, params=None):
        get_calls.append((path, params))
        return _bundle()  # no existing preliminary draft for this order

    async def fake_post(path, resource):
        post_calls.append((path, resource))
        return {"id": "new-draft-1"}

    client._get = fake_get  # type: ignore[assignment]
    client._post = fake_post  # type: ignore[assignment]
    report_id = asyncio.run(client.write_presign_impression(
        "ServiceRequest/sr-1", "Patient/pat-1", "No acute findings identified."))

    # Searches by `subject` -- NOT `based-on` or `status`, both of which 400 on live fhir2.
    assert get_calls == [("DiagnosticReport", {"subject": "Patient/pat-1"})]
    assert post_calls[0][0] == "DiagnosticReport"
    posted = post_calls[0][1]
    assert posted["status"] == "preliminary"
    assert posted["subject"] == {"reference": "Patient/pat-1"}
    assert posted["basedOn"] == [{"reference": "ServiceRequest/sr-1"}]
    assert posted["conclusion"] == "No acute findings identified."
    # code must resolve to a real Concept (coding.code = a concept UUID); text-only 500s on fhir2.
    assert posted["code"]["coding"][0]["code"] == "e3641471-3f25-57b4-ab27-a3ebc66e481e"
    assert posted["code"]["text"] == "AI pre-sign impression draft"
    assert "id" not in posted  # a create, not an update
    assert report_id == "new-draft-1"


def test_write_presign_impression_updates_the_existing_draft():
    client = Fhir2Client(base_url=_LOOPBACK_BASE)
    put_calls = []

    async def fake_get(path, params=None):
        # The subject search returns OUR earlier draft for this order: preliminary, based on this
        # order, and carrying our concept stamp (#26 — the authorship discriminator).
        return _bundle({"resourceType": "DiagnosticReport", "id": "draft-9", "status": "preliminary",
                        "basedOn": [{"reference": "ServiceRequest/sr-1"}],
                        "code": {"coding": [{"code": _OUR_CONCEPT}]}})

    async def fake_put(path, resource):
        put_calls.append((path, resource))
        return {"id": "draft-9"}

    async def fail_post(path, resource):
        raise AssertionError("must update the existing draft, not create a new one")

    client._get = fake_get  # type: ignore[assignment]
    client._put = fake_put  # type: ignore[assignment]
    client._post = fail_post  # type: ignore[assignment]
    report_id = asyncio.run(client.write_presign_impression(
        "ServiceRequest/sr-1", "Patient/pat-1", "Findings consistent with pneumothorax."))

    assert put_calls[0][0] == "DiagnosticReport/draft-9"
    assert put_calls[0][1]["id"] == "draft-9"
    assert put_calls[0][1]["conclusion"] == "Findings consistent with pneumothorax."
    assert report_id == "draft-9"


def test_find_presign_draft_matches_preliminary_for_this_order_only():
    """The subject search returns every report for the patient. Only OUR OWN draft is the
    idempotency key: preliminary, based on THIS order, AND stamped with our concept. A signed
    report, a draft for a different order, and — the one that matters (#26) — the RADIOLOGIST's own
    preliminary draft on this very order must all be ignored."""
    client = Fhir2Client()
    seen_params = {}

    async def fake_get(path, params=None):
        seen_params.update(params or {})
        return _bundle(
            {"resourceType": "DiagnosticReport", "id": "final-1", "status": "final",
             "basedOn": [{"reference": "ServiceRequest/sr-1"}],
             "code": {"coding": [{"code": _OUR_CONCEPT}]}},
            {"resourceType": "DiagnosticReport", "id": "other-order", "status": "preliminary",
             "basedOn": [{"reference": "ServiceRequest/sr-99"}],
             "code": {"coding": [{"code": _OUR_CONCEPT}]}},
            # The radiologist's own unsigned draft on THIS order — right status, right order,
            # NOT ours. Overwriting this is the defect the concept stamp exists to prevent.
            {"resourceType": "DiagnosticReport", "id": "human-draft", "status": "preliminary",
             "basedOn": [{"reference": "ServiceRequest/sr-1"}],
             "code": {"coding": [{"code": "radiology-report-concept"}]}},
            {"resourceType": "DiagnosticReport", "id": "draft-2", "status": "preliminary",
             "basedOn": [{"reference": "ServiceRequest/sr-1"}],
             "code": {"coding": [{"code": _OUR_CONCEPT}]}},
        )

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client._find_presign_draft("ServiceRequest/sr-1", "Patient/pat-1"))["id"] == "draft-2"
    assert seen_params == {"subject": "Patient/pat-1"}  # searched by subject, not based-on/status


def test_find_presign_draft_none_when_no_preliminary_report():
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle({"resourceType": "DiagnosticReport", "id": "final-1", "status": "final",
                        "basedOn": [{"reference": "ServiceRequest/sr-1"}]})

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client._find_presign_draft("ServiceRequest/sr-1", "Patient/pat-1")) is None


# ---- basic auth from env (issue #53) ----------------------------------------------

def test_auth_from_env_and_passed_to_httpx(monkeypatch):
    monkeypatch.setenv("FHIR2_BASIC_USER", "poller")
    monkeypatch.setenv("FHIR2_BASIC_PASS", "s3cret")
    # Loopback, not the default remote base: this test exercises a REAL _get (fake httpx), and the
    # read-transport guard (#67) rightly refuses plaintext-to-remote -- credential passing is what
    # is under test here, not transport policy (which has its own tests below).
    client = Fhir2Client(base_url="http://127.0.0.1:8080/openmrs/ws/fhir2/R4")
    assert client._auth == ("poller", "s3cret")

    # The credential must reach the HTTP layer: live fhir2 401s every unauthenticated read,
    # and callers swallow fhir2 errors, so a dropped credential fails silently (#53).
    captured = {}

    class _FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"resourceType": "Bundle"}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None):
            return _FakeResponse()

    import radagent_common.fhir_client as fhir_client_module
    monkeypatch.setattr(fhir_client_module.httpx, "AsyncClient", _FakeClient)
    asyncio.run(client._get("DiagnosticReport"))
    assert captured["auth"] == ("poller", "s3cret")


def test_no_env_stays_unauthenticated(monkeypatch):
    monkeypatch.delenv("FHIR2_BASIC_USER", raising=False)
    monkeypatch.delenv("FHIR2_BASIC_PASS", raising=False)
    assert Fhir2Client()._auth is None  # mocks and unit tests keep working with no env set


def test_half_set_credentials_fail_loudly(monkeypatch):
    """A partial pair silently downgrading to unauthenticated would recreate the silent-401
    disease #53 exists to cure — reject it at construction instead."""
    import pytest

    monkeypatch.setenv("FHIR2_BASIC_USER", "poller")
    monkeypatch.delenv("FHIR2_BASIC_PASS", raising=False)
    with pytest.raises(ValueError):
        Fhir2Client()
# --- EHR read helpers (issue #4) ---------------------------------------------

def test_get_patient_accepts_bare_id_and_reference():
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append(path)
        return {"resourceType": "Patient", "id": "demo-1", "gender": "female"}

    client._get = fake_get  # type: ignore[assignment]
    asyncio.run(client.get_patient("demo-1"))
    asyncio.run(client.get_patient("Patient/demo-1"))
    # Bare id gets normalised to the reference form; a full ref passes through as-is.
    assert calls == ["Patient/demo-1", "Patient/demo-1"]


def test_get_patient_none_on_empty_id():
    client = Fhir2Client()
    called = False

    async def fake_get(path, params=None):
        nonlocal called
        called = True
        return {}

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.get_patient("")) is None
    assert called is False


def test_get_patient_none_on_404():
    import httpx as _httpx
    client = Fhir2Client()

    async def raise_404(path, params=None):
        raise _httpx.HTTPStatusError(
            "not found", request=_httpx.Request("GET", "http://x"),
            response=_httpx.Response(404))

    client._get = raise_404  # type: ignore[assignment]
    assert asyncio.run(client.get_patient("Patient/nope")) is None


# --- search_imaging_studies --------------------------------------------------

def test_search_imaging_studies_projects_to_lean_priors():
    client = Fhir2Client()
    calls = []
    resource = {
        "resourceType": "ImagingStudy", "id": "img-1",
        "started": "2025-04-12T00:00:00Z",
        "modality": [{"system": "http://dicom.nema.org/resources/ontology/DCM", "code": "CT"}],
    }

    async def fake_get(path, params=None):
        calls.append((path, params))
        return _bundle(resource)

    client._get = fake_get  # type: ignore[assignment]
    priors = asyncio.run(client.search_imaging_studies("Patient/demo-1"))
    # patient search param uses the BARE id, not the reference form (some OpenMRS
    # builds reject 'Patient/demo-1' on `patient=` — see _patient_query).
    assert calls[0] == ("ImagingStudy", {"patient": "demo-1"})
    assert priors == [{"ref": "ImagingStudy/img-1", "modality": "CT", "date": "2025-04-12T00:00:00Z"}]


def test_search_imaging_studies_follows_bundle_next_link():
    client = Fhir2Client()
    r1 = {"resourceType": "ImagingStudy", "id": "img-1"}
    r2 = {"resourceType": "ImagingStudy", "id": "img-2"}
    responses = [_bundle(r1, next_url="http://fhir/ImagingStudy?page=2"), _bundle(r2)]

    async def fake_get(path, params=None):
        return responses.pop(0)

    client._get = fake_get  # type: ignore[assignment]
    priors = asyncio.run(client.search_imaging_studies("demo-1"))
    assert [p["ref"] for p in priors] == ["ImagingStudy/img-1", "ImagingStudy/img-2"]


def test_search_imaging_studies_tolerates_missing_modality_and_date():
    """Some scanners omit ImagingStudy.modality or .started; the lean projector must
    still return a schema-valid item (`ref` is the only `required` field)."""
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle({"resourceType": "ImagingStudy", "id": "img-x"})

    client._get = fake_get  # type: ignore[assignment]
    priors = asyncio.run(client.search_imaging_studies("demo-1"))
    assert priors == [{"ref": "ImagingStudy/img-x"}]


# --- search_observations -----------------------------------------------------

def test_search_observations_joins_system_qualified_codes():
    """FHIR search: `code=<a>,<b>` = OR, one query for the whole panel — and every
    bare code is LOINC-system-qualified. The live fhir2 build matches ZERO rows on a
    bare `code=2160-0` even when the concept carries the LOINC reference map, while
    `http://loinc.org|2160-0` matches all of them (0 vs 16 on the same patient,
    verified 2026-07-23 on the #68 cohort). A caller passing an already-qualified
    token must not get it double-prefixed."""
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append((path, params))
        return _bundle({
            "resourceType": "Observation", "id": "creat-1",
            "code": {"coding": [{"system": "http://loinc.org", "code": "2160-0", "display": "Creatinine"}]},
            "valueQuantity": {"value": 1.1, "unit": "mg/dL"},
            "effectiveDateTime": "2026-06-20"})

    client._get = fake_get  # type: ignore[assignment]
    labs = asyncio.run(client.search_observations(
        "demo-1", ["2160-0", "33914-3", "http://snomed.info/sct|62238-1"]))
    assert calls[0] == ("Observation", {
        "patient": "demo-1",
        "code": "http://loinc.org|2160-0,http://loinc.org|33914-3,http://snomed.info/sct|62238-1"})
    assert labs == [{"code": "2160-0", "display": "Creatinine",
                     "value": 1.1, "unit": "mg/dL", "date": "2026-06-20"}]


def test_search_medications_falls_back_to_reference_display():
    """This fhir2 serializes drug orders as `medicationReference` (no inline
    codeable concept). The lean projection must surface the reference's display so
    the medicationFlags text fallback can match it — without the fallback a patient
    on IV heparin scored onAnticoagulant=false (verified live on the #68 cohort).
    The inline-concept form must still win when present."""
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle(
            {"resourceType": "MedicationRequest", "id": "m1", "status": "active",
             "medicationReference": {"reference": "Medication/abc",
                                     "display": "Heparin Sodium"}},
            {"resourceType": "MedicationRequest", "id": "m2", "status": "active",
             "medicationCodeableConcept": {"coding": [
                 {"system": "http://www.nlm.nih.gov/research/umls/rxnorm",
                  "code": "6809", "display": "Metformin"}]}},
            # both forms on one resource: the inline concept must win, the reference
            # display must NOT clobber it
            {"resourceType": "MedicationRequest", "id": "m3", "status": "active",
             "medicationCodeableConcept": {"coding": [
                 {"system": "http://www.nlm.nih.gov/research/umls/rxnorm",
                  "code": "1364430", "display": "Apixaban"}]},
             "medicationReference": {"reference": "Medication/xyz",
                                     "display": "Eliquis 5mg tab"}},
        )

    client._get = fake_get  # type: ignore[assignment]
    meds = asyncio.run(client.search_medications("demo-1"))
    assert {"code": "", "display": "Heparin Sodium"} in meds
    assert {"code": "6809", "display": "Metformin"} in meds
    assert {"code": "1364430", "display": "Apixaban"} in meds


def test_search_observations_empty_codes_skips_the_call():
    client = Fhir2Client()
    called = False

    async def fake_get(path, params=None):
        nonlocal called
        called = True
        return _bundle()

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.search_observations("demo-1", [])) == []
    assert called is False


def test_search_observations_handles_valuestring():
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle({"resourceType": "Observation", "id": "o1",
                        "code": {"coding": [{"code": "X"}]},
                        "valueString": "positive"})

    client._get = fake_get  # type: ignore[assignment]
    labs = asyncio.run(client.search_observations("demo-1", ["X"]))
    assert labs == [{"code": "X", "value": "positive"}]


# --- search_conditions -------------------------------------------------------

def test_search_conditions_asks_for_active_and_re_filters_clientside():
    """Sends `clinical-status=active` (the server SHOULD honor it) AND re-filters
    client-side (in case it doesn't — matches the poll_finalized_reports approach
    to OpenMRS's spotty search-param support)."""
    client = Fhir2Client()
    calls = []
    active = {"resourceType": "Condition", "id": "c1",
              "clinicalStatus": {"coding": [{"code": "active"}]},
              "code": {"coding": [{"system": "http://hl7.org/fhir/sid/icd-10",
                                   "code": "C34.1", "display": "Lung neoplasm"}]}}
    resolved = {"resourceType": "Condition", "id": "c2",
                "clinicalStatus": {"coding": [{"code": "resolved"}]},
                "code": {"coding": [{"code": "J18.9"}]}}

    async def fake_get(path, params=None):
        calls.append((path, params))
        return _bundle(active, resolved)  # server returned both; we drop the resolved one

    client._get = fake_get  # type: ignore[assignment]
    problems = asyncio.run(client.search_conditions("demo-1"))
    assert calls[0] == ("Condition", {"patient": "demo-1", "clinical-status": "active"})
    assert problems == [{"code": "C34.1", "display": "Lung neoplasm"}]


def test_search_conditions_treats_missing_clinicalstatus_as_active():
    """Some deployments omit clinicalStatus entirely. Better to surface the problem
    than to hide it — the radiologist can judge relevance from the code."""
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle({"resourceType": "Condition", "id": "c1",
                        "code": {"coding": [{"code": "I10", "display": "HTN"}]}})

    client._get = fake_get  # type: ignore[assignment]
    problems = asyncio.run(client.search_conditions("demo-1"))
    assert problems == [{"code": "I10", "display": "HTN"}]


# --- search_allergies --------------------------------------------------------

def test_search_allergies_projects_code_and_criticality():
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle({"resourceType": "AllergyIntolerance", "id": "a1",
                        "code": {"coding": [{"code": "iodine-contrast"}]},
                        "criticality": "high"})

    client._get = fake_get  # type: ignore[assignment]
    allergies = asyncio.run(client.search_allergies("demo-1"))
    assert allergies == [{"code": "iodine-contrast", "criticality": "high"}]


def test_search_allergies_omits_missing_criticality():
    """Schema requires `code` only; `criticality` is optional — omit it when absent."""
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle({"resourceType": "AllergyIntolerance", "id": "a2",
                        "code": {"coding": [{"code": "penicillin"}]}})

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.search_allergies("demo-1")) == [{"code": "penicillin"}]


# --- search_medications ------------------------------------------------------

def test_search_medications_returns_active_only_from_medicationCC():
    client = Fhir2Client()
    calls = []
    metformin = {"resourceType": "MedicationRequest", "id": "m1", "status": "active",
                 "medicationCodeableConcept": {
                     "coding": [{"system": "http://www.nlm.nih.gov/research/umls/rxnorm",
                                 "code": "6809", "display": "Metformin"}]}}
    completed = {"resourceType": "MedicationRequest", "id": "m2", "status": "completed",
                 "medicationCodeableConcept": {"coding": [{"code": "11289"}]}}

    async def fake_get(path, params=None):
        calls.append((path, params))
        return _bundle(metformin, completed)

    client._get = fake_get  # type: ignore[assignment]
    meds = asyncio.run(client.search_medications("demo-1"))
    # No `status` param: live fhir2 500s on MedicationRequest?status=... so activeness is
    # filtered client-side. The completed med is dropped by _medication_is_active, not the server.
    assert calls[0] == ("MedicationRequest", {"patient": "demo-1"})
    assert meds == [{"code": "6809", "display": "Metformin"}]


def test_collect_treats_404_as_empty():
    """A resource type the fhir2 build doesn't expose (e.g. ImagingStudy on o3) answers 404;
    the search degrades to [] instead of raising, so the slice just goes empty."""
    import httpx

    client = Fhir2Client()

    async def fake_get(path, params=None):
        request = httpx.Request("GET", "http://fhir/ImagingStudy")
        response = httpx.Response(404, request=request)
        raise httpx.HTTPStatusError("not found", request=request, response=response)

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.search_imaging_studies("demo-1")) == []


# --- #26: the pre-sign draft only ever overwrites ITS OWN draft ----------------------

_OUR_CONCEPT = "e3641471-3f25-57b4-ab27-a3ebc66e481e"   # _DEFAULT_PRESIGN_REPORT_CONCEPT


def _draft(report_id, *, concept, status="preliminary", order="ServiceRequest/sr-1"):
    return {"resourceType": "DiagnosticReport", "id": report_id, "status": status,
            "basedOn": [{"reference": order}],
            "code": {"coding": [{"code": concept}]}}


def test_presign_write_never_overwrites_a_radiologists_own_draft():
    """THE one that matters (#26). `preliminary` is also the status a RIS gives a radiologist's own
    unsigned draft. Matching on status alone would PUT the AI's text over the human's report."""
    client = Fhir2Client(base_url=_LOOPBACK_BASE)
    calls = []

    async def fake_get(path, params=None):
        calls.append(("GET", path))
        # The radiologist has started their own draft on this order. Different concept -> not ours.
        return _bundle(_draft("radiologist-draft", concept="some-other-concept"))

    async def fake_post(path, resource):
        calls.append(("POST", path))
        return {"id": "our-new-draft"}

    async def fake_put(path, resource):
        calls.append(("PUT", path))
        return {"id": path.split("/")[-1]}

    client._get, client._post, client._put = fake_get, fake_post, fake_put  # type: ignore[assignment]
    written = asyncio.run(client.write_presign_impression(
        "ServiceRequest/sr-1", "Patient/p1", "AI draft text"))

    # We POST a NEW report and leave theirs untouched. A PUT here would destroy a human's work.
    assert ("POST", "DiagnosticReport") in calls
    assert not any(verb == "PUT" for verb, _ in calls)
    assert written == "our-new-draft"


def test_presign_write_updates_its_own_earlier_draft():
    """Idempotency still holds for OUR draft: same order, same concept -> update, don't duplicate."""
    client = Fhir2Client(base_url=_LOOPBACK_BASE)
    calls = []

    async def fake_get(path, params=None):
        return _bundle(_draft("our-draft", concept=_OUR_CONCEPT))

    async def fake_post(path, resource):
        calls.append("POST")
        return {"id": "should-not-happen"}

    async def fake_put(path, resource):
        calls.append("PUT")
        assert path == "DiagnosticReport/our-draft"
        return {"id": "our-draft"}

    client._get, client._post, client._put = fake_get, fake_post, fake_put  # type: ignore[assignment]
    written = asyncio.run(client.write_presign_impression(
        "ServiceRequest/sr-1", "Patient/p1", "AI draft text v2"))

    assert calls == ["PUT"]           # updated in place, not duplicated
    assert written == "our-draft"


def test_presign_write_finds_its_own_draft_on_a_later_page():
    """#200: fhir2 pages at 10. A patient with more reports than that can have our draft on the
    second page; reading only the first one missed it and wrote a second draft for the order."""
    client = Fhir2Client(base_url=_LOOPBACK_BASE)
    next_page = f"{_LOOPBACK_BASE}/DiagnosticReport?_getpages=p2&_getpagesoffset=10&_count=10"
    calls = []

    async def fake_get(path, params=None):
        calls.append(("GET", path))
        if path == "DiagnosticReport":
            page = _bundle(*[_draft(f"signed-{i}", concept="radiology-report-concept",
                                    status="final") for i in range(10)])
            return {**page, "link": [{"relation": "next", "url": next_page}]}
        assert (path, params) == (next_page, None)
        return _bundle(_draft("our-draft", concept=_OUR_CONCEPT))

    async def fake_post(path, resource):
        calls.append(("POST", path))
        return {"id": "a-second-draft"}

    async def fake_put(path, resource):
        calls.append(("PUT", path))
        return {"id": path.split("/")[-1]}

    client._get, client._post, client._put = fake_get, fake_post, fake_put  # type: ignore[assignment]
    written = asyncio.run(client.write_presign_impression(
        "ServiceRequest/sr-1", "Patient/p1", "AI draft text v2"))

    assert calls == [("GET", "DiagnosticReport"), ("GET", next_page),
                     ("PUT", "DiagnosticReport/our-draft")]
    assert written == "our-draft"


def test_presign_draft_lookup_ignores_our_draft_on_a_DIFFERENT_order():
    """Our own concept, but a different order -> not this study's draft. Don't touch it."""
    client = Fhir2Client(base_url=_LOOPBACK_BASE)

    async def fake_get(path, params=None):
        return _bundle(_draft("other-order", concept=_OUR_CONCEPT, order="ServiceRequest/sr-999"))

    async def fake_post(path, resource):
        return {"id": "our-new-draft"}

    async def fake_put(path, resource):
        raise AssertionError("must not PUT over another order's report")

    client._get, client._post, client._put = fake_get, fake_post, fake_put  # type: ignore[assignment]
    assert asyncio.run(client.write_presign_impression(
        "ServiceRequest/sr-1", "Patient/p1", "text")) == "our-new-draft"


def test_presign_draft_lookup_ignores_a_FINAL_report():
    """A signed report is never our draft, whatever it is coded with."""
    client = Fhir2Client(base_url=_LOOPBACK_BASE)

    async def fake_get(path, params=None):
        return _bundle(_draft("signed", concept=_OUR_CONCEPT, status="final"))

    async def fake_post(path, resource):
        return {"id": "our-new-draft"}

    async def fake_put(path, resource):
        raise AssertionError("must not PUT over a signed report")

    client._get, client._post, client._put = fake_get, fake_post, fake_put  # type: ignore[assignment]
    assert asyncio.run(client.write_presign_impression(
        "ServiceRequest/sr-1", "Patient/p1", "text")) == "our-new-draft"


# --- #168: the whole draft report travels as a text of our own behind our own draft ----------------

_PRESIGN_TEXT = "d357eeee-e364-5024-980c-05007385de31"   # _DEFAULT_PRESIGN_TEXT_CONCEPT
_SECTIONS = {
    "examination": "Chest radiograph.", "indication": "None given.", "technique": "PA view.",
    "comparison": "None listed in the chart.",
    "findings": [{"region": "lungs", "text": "[[The lungs are clear.]]", "source": "template"},
                 {"region": "pleura", "text": "Automated screening reports a pneumothorax.",
                  "source": "ai-screening"}],
}


class _Fhir2(Fhir2Client):
    """fhir2 as it was measured for #168: a changed Observation gets a new id, the old one answers
    410, and the report that pointed to it loses its link."""

    def __init__(self, *resources, refuse=(), down=()):
        super().__init__(base_url=_LOOPBACK_BASE)
        self.store = {f"{r['resourceType']}/{r['id']}": r for r in resources}
        self.answers = {**dict.fromkeys(refuse, 422), **dict.fromkeys(down, 503)}  # "POST Observation"
        self.calls = []

    def _answer(self, verb, path, ok=True):
        self.calls.append(f"{verb} {path}")
        status = self.answers.get(f"{verb} {path.split('/')[0]}", 200 if ok else 410)
        if status != 200:
            request = httpx.Request(verb, f"{self.base_url}/{path}")
            raise httpx.HTTPStatusError("refused", request=request,
                                        response=httpx.Response(status, request=request))

    def _gone(self, ref):
        del self.store[ref]
        for resource in self.store.values():
            resource["result"] = [r for r in resource.get("result", []) if r["reference"] != ref]

    async def _get(self, path, params=None):
        if params is not None:
            return _bundle(*(r for r in self.store.values() if r["resourceType"] == path))
        self._answer("GET", path, ok=path in self.store)
        return self.store[path]

    async def _post(self, path, resource):
        self._answer("POST", path)
        resource = {**resource, "id": f"new-{len(self.calls)}"}
        self.store[f"{path}/{resource['id']}"] = resource
        return resource

    async def _put(self, path, resource):
        self._answer("PUT", path, ok=path in self.store)
        if path.startswith("Observation/"):
            self._gone(path)
            resource = {**resource, "id": f"new-{len(self.calls)}"}
        self.store[f"{resource['resourceType']}/{resource['id']}"] = resource
        return resource

    async def _delete(self, path):
        self._answer("DELETE", path, ok=path in self.store)
        self._gone(path)

    def write(self, sections=_SECTIONS, impression="Pneumothorax on automated screening."):
        return asyncio.run(self.write_presign_impression(
            "ServiceRequest/sr-1", "Patient/p1", impression, sections))

    def text_behind(self, report_id):
        return [self.store[r["reference"]]["valueString"]
                for r in self.store[f"DiagnosticReport/{report_id}"].get("result", [])]

    def changes(self):
        return [c for c in self.calls if not c.startswith("GET")]


def _text(obs_id, concept=_PRESIGN_TEXT):
    return {"resourceType": "Observation", "id": obs_id, "valueString": "EARLIER TEXT",
            "code": {"coding": [{"code": concept}]}}


def _draft_with(obs_id, concept=_OUR_CONCEPT):
    return {**_draft("draft", concept=concept), "result": [{"reference": f"Observation/{obs_id}"}]}


def test_a_sectioned_draft_is_written_whole_and_the_conclusion_stays_the_impression():
    server = _Fhir2()
    report = server.store[f"DiagnosticReport/{server.write()}"]
    assert report["conclusion"] == "Pneumothorax on automated screening."
    [link] = report["result"]
    text = server.store[link["reference"]]
    assert text["valueString"] == (
        "EXAMINATION: Chest radiograph.\n\nINDICATION: None given.\n\nTECHNIQUE: PA view.\n\n"
        "COMPARISON: None listed in the chart.\n\n"
        "FINDINGS:\n[[The lungs are clear.]]\nAutomated screening reports a pneumothorax.\n\n"
        "IMPRESSION: Pneumothorax on automated screening.")
    assert text["code"]["coding"] == [{"code": _PRESIGN_TEXT}]
    assert text["status"] == "preliminary" and text["subject"] == {"reference": "Patient/p1"}
    assert "basedOn" not in text, "with an order link the Observation shows among the order's results"


def test_a_second_run_replaces_the_text_and_links_the_draft_to_it_again():
    server = _Fhir2(_draft_with("old"), _text("old"))
    assert server.write() == "draft"
    assert "EARLIER TEXT" not in server.text_behind("draft")[0]
    assert server.changes() == ["PUT Observation/old", "PUT DiagnosticReport/draft"]
    assert sum(r["resourceType"] == "Observation" for r in server.store.values()) == 1


def test_an_impression_alone_unlinks_the_earlier_text_and_then_deletes_it():
    """The text of an earlier run is deleted, and only once the draft no longer points to it."""
    server = _Fhir2(_draft_with("old"), _text("old"))
    assert server.write(sections=None) == "draft"
    assert server.calls == ["PUT DiagnosticReport/draft", "GET Observation/old", "DELETE Observation/old"]
    assert server.text_behind("draft") == [] and "Observation/old" not in server.store


@pytest.mark.parametrize("earlier, calls", [
    ([_draft("draft", concept=_OUR_CONCEPT)], ["PUT DiagnosticReport/draft"]),
    ([], ["POST DiagnosticReport"]),
])
def test_an_impression_alone_without_an_earlier_text_takes_the_calls_it_always_took(earlier, calls):
    """No Observation call, so a deployment that never writes a text needs no Observation privilege."""
    server = _Fhir2(*earlier)
    server.write(sections=None)
    assert server.calls == calls


@pytest.mark.parametrize("fails", [{"down": ("GET Observation",)}, {"down": ("DELETE Observation",)},
                                   {"refuse": ("DELETE Observation",)}])
def test_an_earlier_text_that_cannot_be_deleted_stays_and_the_draft_is_written(caplog, fails):
    """Best-effort: fhir2 is down by then, or the account may not delete an Observation. Nothing is
    raised, so the draft is not tried again."""
    server = _Fhir2(_draft_with("old"), _text("old"), **fails)
    with caplog.at_level(logging.WARNING, logger="radagent_common.fhir_client"):
        assert server.write(sections=None) == "draft"
    assert server.store["DiagnosticReport/draft"]["conclusion"] == "Pneumothorax on automated screening."
    assert server.text_behind("draft") == [] and "Observation/old" in server.store
    assert "pre-sign text" in caplog.text
    assert "neumothorax" not in caplog.text, "the log never carries the draft"


def test_an_earlier_text_stays_while_the_draft_still_points_to_it():
    server = _Fhir2(_draft_with("old"), _text("old"), down=("PUT DiagnosticReport",))
    with pytest.raises(httpx.HTTPStatusError):
        server.write(sections=None)
    assert server.calls == ["PUT DiagnosticReport/draft"]
    assert server.text_behind("draft") == ["EARLIER TEXT"]


def test_an_impression_alone_leaves_an_observation_that_is_not_our_text():
    server = _Fhir2(_draft_with("x"), _text("x", concept="signed-or-typed-by-a-person"))
    server.write(sections=None)
    assert server.calls == ["PUT DiagnosticReport/draft", "GET Observation/x"]
    assert server.store["Observation/x"]["valueString"] == "EARLIER TEXT"


@pytest.mark.parametrize("may_delete", [True, False])
def test_the_impression_is_offered_even_when_the_text_is_refused(caplog, may_delete):
    """The concept is missing, or the account may not write an Observation."""
    server = _Fhir2(_draft_with("old"), _text("old"),
                    refuse=("PUT Observation",) if may_delete else ("PUT Observation", "DELETE Observation"))
    with caplog.at_level(logging.WARNING, logger="radagent_common.fhir_client"):
        assert server.write() == "draft"
    assert server.text_behind("draft") == [], "an older text must not sit beside a newer impression"
    assert ("Observation/old" in server.store) is not may_delete
    assert server.store["DiagnosticReport/draft"]["conclusion"] == "Pneumothorax on automated screening."
    assert "offering the impression alone" in caplog.text
    assert "neumothorax" not in caplog.text, "the log never carries the draft"


@pytest.mark.parametrize("call", ["GET Observation", "PUT Observation"])
def test_an_outage_on_the_text_raises_and_leaves_the_earlier_draft_as_it_was(call):
    """A 5xx is not a refusal. Taken for one, the study keeps the impression alone for good."""
    server = _Fhir2(_draft_with("old"), _text("old"), down=(call,))
    with pytest.raises(httpx.HTTPStatusError):
        server.write()
    assert server.store["DiagnosticReport/draft"] == _draft_with("old")
    assert server.text_behind("draft") == ["EARLIER TEXT"]


def test_a_first_draft_is_not_written_without_its_text_while_fhir2_is_down():
    server = _Fhir2(down=("POST Observation",))
    with pytest.raises(httpx.HTTPStatusError):
        server.write()
    assert server.calls == ["POST Observation"] and server.store == {}


def test_an_earlier_text_that_is_gone_is_written_anew():
    server = _Fhir2(_draft_with("old"))
    server.write()
    assert server.changes() == ["POST Observation", "PUT DiagnosticReport/draft"]
    assert "EXAMINATION: Chest radiograph." in server.text_behind("draft")[0]


def test_a_text_whose_report_was_refused_is_taken_back_and_the_error_is_raised():
    server = _Fhir2(refuse=("POST DiagnosticReport",))
    with pytest.raises(httpx.HTTPStatusError):
        server.write()
    assert server.store == {}


@pytest.mark.parametrize("theirs", [
    [_draft_with("x"), _text("x", concept="signed-or-typed-by-a-person")],    # not our text
    [_draft_with("x", concept="a-persons-own-draft"), _text("x")],            # not our draft
])
def test_a_text_is_only_touched_when_both_it_and_its_draft_are_ours(theirs):
    server = _Fhir2(*theirs)
    server.write()
    server.write(sections=None)
    assert server.store["Observation/x"]["valueString"] == "EARLIER TEXT"
    assert not {"PUT Observation/x", "DELETE Observation/x"} & set(server.calls)


def test_another_concept_can_be_configured_for_the_text(monkeypatch):
    monkeypatch.setenv("FHIR2_PRESIGN_TEXT_CONCEPT", "another-concept")
    server = _Fhir2()
    report = server.store[f"DiagnosticReport/{server.write()}"]
    text = server.store[report["result"][0]["reference"]]
    assert text["code"]["coding"] == [{"code": "another-concept"}]


def test_a_delete_is_held_to_the_same_transport_rule_as_a_write(monkeypatch):
    monkeypatch.delenv("FHIR2_ALLOW_INSECURE_WRITE", raising=False)
    with pytest.raises(InsecureWriteTransportError):
        asyncio.run(Fhir2Client(base_url="http://openmrs:8080/fhir2/R4")._delete("Observation/x"))


# --- #30 security review: write-transport secrecy -------------------------------------------------
#
# A DiagnosticReport write carries PHI (the impression) and rides HTTP Basic credentials. Over
# plaintext http to a remote host both are exposed. The guard is hoisted to the top of
# write_presign_impression (so it refuses before the idempotency GET), and kept in _post/_put as a
# backstop -- the transport-mocking tests above are unaffected because they run over loopback.

def test_write_transport_secure_allows_https_and_loopback_and_optin():
    # https and loopback must be allowed on their OWN merits, so clear the opt-in first. With an
    # ambient FHIR2_ALLOW_INSECURE_WRITE=1 exported, a broken https/loopback bypass would still
    # return True via the opt-in fallback -- the var would MASK the regression. That matters more
    # now that this MR makes the var a normal thing to have set.
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        assert _write_transport_is_secure("https://openmrs.example.org/openmrs/ws/fhir2/R4")
        assert _write_transport_is_secure("http://localhost:8080/openmrs/ws/fhir2/R4")
        assert _write_transport_is_secure("http://127.0.0.1:8080/fhir2/R4")
    with mock.patch.dict(os.environ, {"FHIR2_ALLOW_INSECURE_WRITE": "1"}):
        assert _write_transport_is_secure("http://openmrs:8080/openmrs/ws/fhir2/R4")


def test_write_transport_insecure_rejects_plaintext_to_a_remote_host():
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        assert not _write_transport_is_secure("http://openmrs:8080/openmrs/ws/fhir2/R4")
        assert not _write_transport_is_secure("http://fhir.hospital.example:8080/fhir2/R4")


def test_insecure_optin_write_leaves_an_audit_line(caplog):
    # When the opt-in lets a plaintext-remote write through, that accepted risk must be recorded:
    # PHI + credentials are on the wire in cleartext. The audit names the host, never the impression.
    with mock.patch.dict(os.environ, {"FHIR2_ALLOW_INSECURE_WRITE": "1"}):
        with caplog.at_level(logging.WARNING, logger="radagent_common.fhir_client"):
            _guard_write_transport("http://openmrs:8080/openmrs/ws/fhir2/R4")
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("PLAINTEXT" in m and "openmrs" in m for m in warnings), warnings


def test_secure_transport_writes_are_not_audited(caplog):
    # No warning noise on the paths that are actually safe -- https or loopback. Cleared env for the
    # same masking reason as the allow-test: an ambient opt-in must not change these outcomes.
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        with caplog.at_level(logging.WARNING, logger="radagent_common.fhir_client"):
            _guard_write_transport("https://openmrs.example.org/openmrs/ws/fhir2/R4")
            _guard_write_transport("http://localhost:8080/openmrs/ws/fhir2/R4")
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == []


def test_insecure_write_error_is_a_named_runtime_error_subclass():
    # The guard raises a NAMED subclass so the orchestrator can mark it non-retryable by type
    # (temporalio keys ApplicationError.type off __class__.__name__), while still being caught by
    # any existing `except RuntimeError`. Both properties are load-bearing; pin them.
    assert issubclass(InsecureWriteTransportError, RuntimeError)
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        with pytest.raises(InsecureWriteTransportError) as ei:
            _guard_write_transport("http://openmrs:8080/openmrs/ws/fhir2/R4")
    assert ei.value.__class__.__name__ == "InsecureWriteTransportError"


# --- read-transport guard (#67): the read side of #30's F2 -------------------------------------
# Every read returns PHI over the same base URL and Basic credentials as the write; the RIS poller
# reads every 30s, so a write-inert deployment is exposed CONTINUOUSLY. Reads therefore refuse
# plaintext-to-remote exactly like writes -- same predicate, so the two policies cannot drift --
# with the opt-in inherited from the write's (the trust statement is about the transport, not the
# verb; the compose stack that already sets FHIR2_ALLOW_INSECURE_WRITE=1 keeps working unchanged).

def test_read_transport_secure_allows_https_and_loopback():
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_READ", None)
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        assert _read_transport_is_secure("https://openmrs.example.org/openmrs/ws/fhir2/R4")
        assert _read_transport_is_secure("http://localhost:8080/openmrs/ws/fhir2/R4")
        assert _read_transport_is_secure("http://127.0.0.1:8080/fhir2/R4")


def test_read_transport_rejects_plaintext_to_a_remote_host():
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_READ", None)
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        assert not _read_transport_is_secure("http://openmrs:8080/openmrs/ws/fhir2/R4")
        assert not _read_transport_is_secure("http://fhir.hospital.example:8080/fhir2/R4")


def test_reads_inherit_the_write_opt_in():
    # THE compose-compat contract: a deployment that accepted cleartext on this hop for writes
    # (FHIR2_ALLOW_INSECURE_WRITE=1, as docker-compose.yml sets) keeps its reads working without a
    # second variable. Weaken this to a read-only opt-in and every existing stack's poller dies.
    with mock.patch.dict(os.environ, {"FHIR2_ALLOW_INSECURE_WRITE": "1"}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_READ", None)
        assert _read_transport_is_secure("http://openmrs:8080/openmrs/ws/fhir2/R4")


def test_explicit_read_opt_out_overrides_the_write_opt_in():
    # An explicit FHIR2_ALLOW_INSECURE_READ wins over the inherited write value, in both directions.
    with mock.patch.dict(
        os.environ, {"FHIR2_ALLOW_INSECURE_WRITE": "1", "FHIR2_ALLOW_INSECURE_READ": "0"}, clear=False
    ):
        assert not _read_transport_is_secure("http://openmrs:8080/openmrs/ws/fhir2/R4")
    with mock.patch.dict(os.environ, {"FHIR2_ALLOW_INSECURE_READ": "1"}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        assert _read_transport_is_secure("http://openmrs:8080/openmrs/ws/fhir2/R4")


def test_a_plaintext_remote_read_is_refused_before_any_http_call():
    # The refusal must happen BEFORE the request goes out -- refusing after sending would defeat
    # the point. The fake httpx records every attempt; the guard must leave it untouched.
    attempts: list[str] = []

    class _RecordingClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None):
            attempts.append(url)
            raise AssertionError("the guard must refuse before any HTTP call")

    import radagent_common.fhir_client as fhir_client_module
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_READ", None)
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        with mock.patch.object(fhir_client_module.httpx, "AsyncClient", _RecordingClient):
            client = Fhir2Client(base_url="http://openmrs:8080/openmrs/ws/fhir2/R4")
            with pytest.raises(InsecureReadTransportError):
                asyncio.run(client._get("DiagnosticReport"))
    assert attempts == []


def test_a_bundle_next_link_onto_a_plaintext_remote_is_refused_too():
    # _get follows absolute, server-authored Bundle `next` URLs. The guard checks the URL actually
    # fetched, so PHI cannot follow a next-link off a safe base onto a plaintext remote hop.
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_READ", None)
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        client = Fhir2Client(base_url=_LOOPBACK_BASE)  # base itself is fine
        with pytest.raises(InsecureReadTransportError):
            asyncio.run(client._get("http://fhir.hospital.example:8080/fhir2/R4?page=2"))


def test_insecure_read_error_is_a_named_runtime_error_subclass():
    # Same load-bearing properties as the write error: catchable as RuntimeError, non-retryable by
    # type at an activity call site (temporalio keys ApplicationError.type off __class__.__name__).
    assert issubclass(InsecureReadTransportError, RuntimeError)
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_READ", None)
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        with pytest.raises(InsecureReadTransportError) as ei:
            _guard_read_transport("http://openmrs:8080/openmrs/ws/fhir2/R4")
    assert ei.value.__class__.__name__ == "InsecureReadTransportError"


def test_insecure_optin_read_warns_once_per_process_per_host(caplog):
    # The warn-once behavior is a design point (the poller reads every 30s; per-read warnings are
    # alarm fatigue). Two guarded reads to the same host under the opt-in must produce exactly ONE
    # audit line. A fresh host still gets its own line.
    import radagent_common.fhir_client as fhir_client_module
    fhir_client_module._INSECURE_READ_WARNED.clear()  # isolate from other tests in this process
    with mock.patch.dict(os.environ, {"FHIR2_ALLOW_INSECURE_READ": "1"}, clear=False):
        with caplog.at_level(logging.WARNING, logger="radagent_common.fhir_client"):
            _guard_read_transport("http://openmrs:8080/openmrs/ws/fhir2/R4")
            _guard_read_transport("http://openmrs:8080/openmrs/ws/fhir2/R4")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, [w.getMessage() for w in warnings]
    assert "PLAINTEXT" in warnings[0].getMessage()
    # ...and per-HOST, not once-per-process globally: a second host gets its own audit line. A
    # regression collapsing the set to a global flag would silence the line for every host but
    # the first while this suite stayed green.
    with mock.patch.dict(os.environ, {"FHIR2_ALLOW_INSECURE_READ": "1"}, clear=False):
        with caplog.at_level(logging.WARNING, logger="radagent_common.fhir_client"):
            _guard_read_transport("http://fhir.other.example:8080/fhir2/R4")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2, [w.getMessage() for w in warnings]


def test_post_backstop_refuses_an_insecure_transport():
    # The guard is hoisted into write_presign_impression, but it stays in _post as a backstop for any
    # other write path. Pin it directly, so deleting it from _post fails HERE (not silently green).
    client = Fhir2Client(base_url="http://openmrs:8080/openmrs/ws/fhir2/R4")
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        with pytest.raises(InsecureWriteTransportError, match="plaintext HTTP"):
            asyncio.run(client._post("DiagnosticReport", {"resourceType": "DiagnosticReport"}))


def test_put_backstop_refuses_an_insecure_transport():
    # Same for _put, the idempotent re-run path. Without this, deleting the guard from _put (leaving
    # it in _post) keeps the suite green -- only the create path would be covered.
    client = Fhir2Client(base_url="http://openmrs:8080/openmrs/ws/fhir2/R4")
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        with pytest.raises(InsecureWriteTransportError, match="plaintext HTTP"):
            asyncio.run(client._put("DiagnosticReport/x", {"resourceType": "DiagnosticReport"}))


def test_write_refuses_a_plaintext_remote_transport_before_the_idempotency_read():
    """The guard is hoisted to the top of write_presign_impression (backstopped in _post/_put), so a
    write to a plaintext remote host raises before ANY request leaves the process -- the credentialed
    idempotency lookup (_find_presign_draft -> _get, carrying the Authorization header) included.
    Propagates as a failed activity -> bounded retry -> skip, so it never strands the read, but it
    never leaks either."""
    client = Fhir2Client(base_url="http://openmrs:8080/openmrs/ws/fhir2/R4")
    got = []

    async def spy_get(path, params=None):
        got.append(path)  # if this ever runs, a credentialed GET already went out
        return _bundle()

    client._get = spy_get  # type: ignore[assignment]
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        with pytest.raises(InsecureWriteTransportError, match="plaintext HTTP"):
            asyncio.run(client.write_presign_impression(
                "ServiceRequest/sr-1", "Patient/p1", "Findings consistent with pneumothorax."))
    assert got == [], "the idempotency lookup issued a credentialed GET before the guard refused"


def test_compose_orchestrator_write_is_permitted_by_the_transport_guard():
    """Drift guard (#30), same spirit as the #55 UUID-drift test. The HIGH review item was a
    config/code mismatch no test caught: deleting FHIR2_ALLOW_INSECURE_WRITE from compose (while
    FHIR2_BASE_URL stays plaintext-remote) silently makes every pre-sign write refuse, the draft
    never appears, and CI stays green. Pin the coupling: under the compose orchestrator env exactly
    as shipped, the guard must PERMIT the write. Delete the env line and this fails."""
    compose = yaml.safe_load((Path(__file__).resolve().parents[3] / "docker-compose.yml").read_text())
    env = compose["services"]["orchestrator"]["environment"]
    base = env["FHIR2_BASE_URL"]
    allow = str(env.get("FHIR2_ALLOW_INSECURE_WRITE", "")).strip()
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)
        if allow:
            os.environ["FHIR2_ALLOW_INSECURE_WRITE"] = allow
        assert _write_transport_is_secure(base), (
            "the compose orchestrator would have its pre-sign fhir2 write refused by the transport "
            "guard: FHIR2_BASE_URL is plaintext-remote but FHIR2_ALLOW_INSECURE_WRITE is not set "
            "truthy on that service")


def test_authorship_guard_collides_when_the_concept_is_shared():
    """WHY the deployed concept MUST be dedicated (#30 -> #55).

    The authorship discriminator is the `code` concept: _find_presign_draft treats a preliminary
    report on this order as OURS iff it carries our concept. If a deployment points at a SHARED
    concept -- e.g. the CIEL "Provisional diagnosis" a RIS may reuse for its own preliminary reports
    -- a radiologist's own provisional draft coded with that concept matches as ours, and
    write_presign_impression would PUT the AI text over it. #55 is precisely the fix: it moved
    `main`'s default OFF that shared CIEL concept onto a dedicated "AI pre-sign impression draft"
    concept nobody else emits. This test pins the collision that default now prevents, by forcing the
    shared concept back on via FHIR2_PRESIGN_REPORT_CONCEPT. Inert regardless today (the write is
    gated on a COMPLETE finding, and no stub tool emits one).
    """
    client = Fhir2Client()
    shared_concept = "160249AAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"  # the CIEL stand-in a RIS may also use

    async def fake_get(path, params=None):
        return _bundle(_draft("radiologist-own-draft", concept=shared_concept))

    client._get = fake_get  # type: ignore[assignment]
    with mock.patch.dict(os.environ, {"FHIR2_PRESIGN_REPORT_CONCEPT": shared_concept}):
        hit = asyncio.run(client._find_presign_draft("ServiceRequest/sr-1", "Patient/p1"))
    # The collision: a human's draft is matched as ours. Main's dedicated default (#55) is what
    # prevents this -- with a distinct concept the same lookup returns None (see the tests above).
    assert hit["id"] == "radiologist-own-draft"


# --- typed clinical reads for the Communications Agent (#52) -------------------------
# Read-only: fhir2 stays the source of clinical context. The notification and its ack are
# written to the comms ledger instead (see test_comms_ledger.py).

def test_get_diagnostic_report_returns_the_whole_typed_report():
    """Distinct from get_report_conclusion (#16), which returns only the narrative. CritCom
    decides who to call and how loudly from the ACR extension too, so it needs the resource."""
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append(path)
        return {"resourceType": "DiagnosticReport", "id": "rep-1", "status": "final",
                "subject": {"reference": "Patient/p1"},
                "basedOn": [{"reference": "ServiceRequest/sr-1"}],
                "conclusion": "Large tension pneumothorax.",
                "extension": [{"url": "http://critcom/StructureDefinition/acr-category",
                               "valueCode": "Cat1"}]}

    client._get = fake_get  # type: ignore[assignment]
    report = asyncio.run(client.get_diagnostic_report("rep-1"))

    assert calls == ["DiagnosticReport/rep-1"]      # bare id gets prefixed
    assert report.conclusion == "Large tension pneumothorax."
    assert report.acr_category == "Cat1"
    assert report.service_request_id == "sr-1"
    assert report.patient_id == "p1"


def test_get_diagnostic_report_accepts_a_qualified_ref_and_empty_id():
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append(path)
        return {"resourceType": "DiagnosticReport", "id": "rep-1", "status": "final"}

    client._get = fake_get  # type: ignore[assignment]
    asyncio.run(client.get_diagnostic_report("DiagnosticReport/rep-1"))
    assert calls == ["DiagnosticReport/rep-1"]      # not double-prefixed
    assert asyncio.run(client.get_diagnostic_report("")) is None
    assert calls == ["DiagnosticReport/rep-1"]      # empty id makes no call


def test_get_service_request_reads_the_order_by_id():
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append(path)
        return {"resourceType": "ServiceRequest", "id": "sr-1", "status": "active",
                "priority": "stat", "subject": {"reference": "Patient/p1"},
                "requester": {"reference": "Practitioner/dr-1"}}

    client._get = fake_get  # type: ignore[assignment]
    order = asyncio.run(client.get_service_request("sr-1"))

    assert calls == ["ServiceRequest/sr-1"]
    assert order.priority == "stat"                 # drives how loudly CritCom escalates
    assert order.requester.reference == "Practitioner/dr-1"   # the physician to notify


def test_missing_report_or_order_is_none_not_a_crash():
    """A 404 degrades to None so the agent can fall back, rather than failing the dispatch."""
    import httpx

    client = Fhir2Client()

    async def fake_get(path, params=None):
        request = httpx.Request("GET", "http://fhir/x")
        raise httpx.HTTPStatusError(
            "not found", request=request, response=httpx.Response(404, request=request))

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.get_diagnostic_report("nope")) is None
    assert asyncio.run(client.get_service_request("nope")) is None


# --- #135: the projector must not discard the substance --------------------

def test_lean_allergy_keeps_a_coded_display():
    from radagent_common.fhir_client import _lean_allergy
    out = _lean_allergy({"code": {"coding": [
        {"system": "http://snomed.info/sct", "code": "426232007",
         "display": "Allergy to contrast dye"}]}})
    assert out == {"code": "426232007", "display": "Allergy to contrast dye"}


def test_lean_allergy_keeps_the_free_text_of_an_uncoded_allergy():
    """The case that made #135 unfixable downstream: with no coding, the CodeableConcept `text`
    is the ONLY carrier of the substance, and it was being thrown away -- the record projected
    to {"code": ""} and no consumer could tell a contrast allergy from a peanut one."""
    from radagent_common.fhir_client import _lean_allergy
    out = _lean_allergy({"code": {"text": "Iodinated contrast media"}})
    assert out == {"code": "", "display": "Iodinated contrast media"}


def test_lean_allergy_omits_display_when_there_is_none():
    from radagent_common.fhir_client import _lean_allergy
    assert _lean_allergy({"code": {"coding": [{"code": "91936005"}]}}) == {"code": "91936005"}


# --- #139 step 2: follow-up evidence after an acknowledged critical result -------------------

_SINCE = "2026-06-27T10:00:00+00:00"


def _row(rtype: str, rid: str, updated: str | None) -> dict:
    row = {"resourceType": rtype, "id": rid}
    if updated is not None:
        row["meta"] = {"lastUpdated": updated}
    return row


def test_follow_up_search_sends_bare_patient_and_inclusive_last_updated():
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append((path, params))
        return _bundle()

    client._get = fake_get  # type: ignore[assignment]
    asyncio.run(client.search_follow_up_since("Patient/p-1", _SINCE, ["ServiceRequest", "Encounter"]))
    assert calls == [
        ("ServiceRequest", {"patient": "p-1", "_lastUpdated": "ge2026-06-27T10:00:00Z"}),
        ("Encounter", {"patient": "p-1", "_lastUpdated": "ge2026-06-27T10:00:00Z"}),
    ]


def test_follow_up_search_sends_the_window_start_as_whole_seconds_utc():
    """The workflow's own timestamp (microseconds, an offset) becomes the plain `...Z` instant fhir2
    itself writes, floored to the second; flooring only widens the window."""
    client = Fhir2Client()
    calls = []

    async def fake_get(path, params=None):
        calls.append(params["_lastUpdated"])
        return _bundle(_row("Encounter", "e-1", "2026-06-27T08:00:00.300Z"))

    client._get = fake_get  # type: ignore[assignment]
    refs = asyncio.run(client.search_follow_up_since(
        "Patient/p-1", "2026-06-27T10:00:00.954321+02:00", ["Encounter"]))
    assert calls == ["ge2026-06-27T08:00:00Z"]
    assert refs == ["Encounter/e-1"], "same second as the floored start still counts"


def test_follow_up_search_reapplies_the_window_client_side():
    """A build that ignores _lastUpdated would return the patient's whole history, and every old row
    would read as action taken. Rows older than the window, and rows that carry no lastUpdated,
    never count."""
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle(*[
            _row("ServiceRequest", "new", "2026-06-27T11:00:00Z"),
            _row("ServiceRequest", "same-second", "2026-06-27T10:00:00Z"),
            _row("ServiceRequest", "old", "2026-06-20T09:00:00Z"),
            _row("ServiceRequest", "no-meta", None),
        ])

    client._get = fake_get  # type: ignore[assignment]
    refs = asyncio.run(client.search_follow_up_since("Patient/p-1", _SINCE, ["ServiceRequest"]))
    assert refs == ["ServiceRequest/new", "ServiceRequest/same-second"]


def test_follow_up_search_excludes_the_study_own_order():
    """The RIS updates the study's own order on sign-off; that is not follow-up."""
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle(*[_row("ServiceRequest", "own", "2026-06-27T11:00:00Z"),
                        _row("ServiceRequest", "ct-ordered", "2026-06-27T12:00:00Z")])

    client._get = fake_get  # type: ignore[assignment]
    refs = asyncio.run(client.search_follow_up_since(
        "Patient/p-1", _SINCE, ["ServiceRequest"], exclude_refs=("ServiceRequest/own",)))
    assert refs == ["ServiceRequest/ct-ordered"]


def test_follow_up_search_treats_an_unsupported_type_as_no_rows():
    """A type this fhir2 build does not expose answers 404; that is no evidence, not a failure."""
    import httpx

    client = Fhir2Client()

    async def fake_get(path, params=None):
        if path == "Procedure":
            raise httpx.HTTPStatusError("not found", request=httpx.Request("GET", "http://x/Procedure"),
                                        response=httpx.Response(404))
        return _bundle(*[_row(path, "e-1", "2026-06-27T11:00:00Z")])

    client._get = fake_get  # type: ignore[assignment]
    refs = asyncio.run(client.search_follow_up_since("Patient/p-1", _SINCE, ["Encounter", "Procedure"]))
    assert refs == ["Encounter/e-1"]


def test_follow_up_search_follows_bundle_paging():
    client = Fhir2Client()
    pages = iter([
        _bundle(*[_row("Encounter", "e-1", "2026-06-27T11:00:00Z")], next_url="http://fhir/next"),
        _bundle(*[_row("Encounter", "e-2", "2026-06-27T12:00:00Z")]),
    ])

    async def fake_get(path, params=None):
        return next(pages)

    client._get = fake_get  # type: ignore[assignment]
    refs = asyncio.run(client.search_follow_up_since("Patient/p-1", _SINCE, ["Encounter"]))
    assert refs == ["Encounter/e-1", "Encounter/e-2"]


def test_follow_up_search_refuses_an_unparseable_window_start():
    """Fail the check rather than guess: a guessed window could count old rows as action."""
    client = Fhir2Client()
    with pytest.raises(ValueError):
        asyncio.run(client.search_follow_up_since("Patient/p-1", "yesterday", ["Encounter"]))


# What a running OpenMRS shows in the window although nobody followed up. The rows have the shape
# fhir2 4.2.0 gave them.

def _encounter(rid: str, tag: str, began: str | None, kind: str = "d7151f82-c1f3-4152-a605-2f9ea7414a79") -> dict:
    row = _row("Encounter", rid, "2026-06-27T12:00:00.000+00:00")
    row["meta"]["tag"] = [{"system": "http://fhir.openmrs.org/ext/encounter-tag", "code": tag}]
    row.update(status="unknown", type=[{"coding": [{"code": kind}]}], period={"start": began} if began else {})
    return row


def _order(rid: str, status: str, replaces: str | None = None) -> dict:
    row = {**_row("ServiceRequest", rid, "2026-06-27T12:00:00.000+00:00"), "status": status, "intent": "order"}
    if replaces:
        row["replaces"] = [{"reference": f"ServiceRequest/{replaces}", "type": "ServiceRequest"}]
    return row


def _found(*rows: dict) -> list[str]:
    client = Fhir2Client()

    async def fake_get(path, params=None):
        return _bundle(*[row for row in rows if row["resourceType"] == path])

    client._get = fake_get  # type: ignore[assignment]
    return asyncio.run(client.search_follow_up_since("Patient/p-1", _SINCE, ["ServiceRequest", "Encounter"]))


def test_a_visit_that_only_ended_is_no_follow_up():
    """The patient was in the hospital already and went home. A visit has no other mark of that."""
    assert _found(_encounter("before", "visit", "2026-06-27T09:59:59+00:00"),
                  _encounter("no-start", "visit", None)) == []


def test_a_visit_that_began_after_the_result_is_follow_up():
    assert _found(_encounter("came-back", "visit", "2026-06-27T10:00:00+00:00")) == ["Encounter/came-back"]


def test_a_note_counts_whatever_time_it_is_about():
    """A note written after the result can be about an earlier hour of the same visit."""
    assert _found(_encounter("visit", "visit", "2026-06-27T08:00:00+00:00"),
                  _encounter("note", "encounter", "2026-06-27T09:00:00+00:00")) == ["Encounter/note"]


@pytest.mark.parametrize("status", ["unknown", "revoked"])
def test_cancelling_an_order_is_no_follow_up(status):
    assert _found(_order("cancelling", status, replaces="ordered-last-week")) == []


def test_an_order_cancelled_again_is_no_follow_up():
    assert _found(_order("mistake", "completed"), _order("cancelling", "unknown", replaces="mistake"),
                  _order("ct", "active")) == ["ServiceRequest/ct"]


def test_an_order_that_changes_another_is_follow_up():
    """A changed order also replaces one, but it is active: only the cancelling is left out."""
    assert _found(_order("changed", "active", replaces="ordered-last-week")) == ["ServiceRequest/changed"]


def test_the_record_the_ris_keeps_with_an_order_is_no_follow_up():
    """The RIS writes one when an order is placed and one when it is cancelled."""
    own = "19db8c0d-3520-48f2-babd-77f2d450e5c7"
    assert _found(_order("ct", "active"), _encounter("placed", "encounter", "2026-06-27T12:00:00+00:00", own),
                  _encounter("cancelled", "encounter", "2026-06-27T12:00:00+00:00", own)) == ["ServiceRequest/ct"]
