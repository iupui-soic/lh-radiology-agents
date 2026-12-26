"""OpenmrsRestClient transport guard (#67).

The REST surface (#70) rides the same wire as fhir2 -- same FHIR2_BASE_URL-derived host, same
Basic credentials, patient/order identifiers in the responses -- so it must obey the same
read-transport policy. These are the client's first tests; they pin the guard in all three
directions (refused / loopback-exempt / opted-in) with the same discipline as the fhir2 guard
tests: the refusal must happen BEFORE any request leaves the process.
"""
import asyncio
import os
from unittest import mock

import httpx
import pytest

import radagent_common.openmrs_rest as openmrs_rest_module
from radagent_common.fhir_client import InsecureReadTransportError
from radagent_common.openmrs_rest import OpenmrsRestClient


class _RecordingClient:
    """Fake httpx.AsyncClient that fails the test if any request actually goes out."""

    attempts: list[str] = []

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None):
        _RecordingClient.attempts.append(url)
        raise AssertionError("the guard must refuse before any HTTP call")


class _OkClient:
    """Fake httpx.AsyncClient returning an empty result set."""

    requests: list[str] = []

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None):
        _OkClient.requests.append(url)

        class _R:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"results": []}

        return _R()


def _clear_opt_ins():
    os.environ.pop("FHIR2_ALLOW_INSECURE_READ", None)
    os.environ.pop("FHIR2_ALLOW_INSECURE_WRITE", None)


def test_a_plaintext_remote_lookup_is_refused_before_any_http_call():
    """A remote plaintext hop carries the fhir2-unlocking credentials plus patient/order UUIDs in
    cleartext -- and ingress calls this on EVERY DICOM arrival (#70). Locking the fhir2 front door
    while this side door stays open would make the #67 guard theatre."""
    _RecordingClient.attempts = []
    with mock.patch.dict(os.environ, {}, clear=False):
        _clear_opt_ins()
        with mock.patch.object(openmrs_rest_module.httpx, "AsyncClient", _RecordingClient):
            client = OpenmrsRestClient(base_url="http://remote-emr.example.org:8080/openmrs/ws/rest/v1")
            with pytest.raises(InsecureReadTransportError):
                asyncio.run(client.resolve_radiology_order_by_accession("ACC-1"))
    assert _RecordingClient.attempts == []


def test_loopback_plaintext_needs_no_opt_in():
    """localhost never leaves the machine; same exemption as the fhir2 guard."""
    _OkClient.requests = []
    with mock.patch.dict(os.environ, {}, clear=False):
        _clear_opt_ins()
        with mock.patch.object(openmrs_rest_module.httpx, "AsyncClient", _OkClient):
            client = OpenmrsRestClient(base_url="http://localhost:8080/openmrs/ws/rest/v1")
            assert asyncio.run(client.resolve_radiology_order_by_accession("ACC-1")) is None
    assert len(_OkClient.requests) == 1


def test_the_read_opt_in_covers_the_rest_surface_too():
    """FHIR2_ALLOW_INSECURE_READ (and the FHIR2_ALLOW_INSECURE_WRITE inheritance, second case)
    must govern this client identically to fhir2 -- one wire, one policy, one opt-in."""
    for opt_in in ("FHIR2_ALLOW_INSECURE_READ", "FHIR2_ALLOW_INSECURE_WRITE"):
        _OkClient.requests = []
        with mock.patch.dict(os.environ, {}, clear=False):
            _clear_opt_ins()
            os.environ[opt_in] = "1"
            with mock.patch.object(openmrs_rest_module.httpx, "AsyncClient", _OkClient):
                client = OpenmrsRestClient(
                    base_url="http://remote-emr.example.org:8080/openmrs/ws/rest/v1")
                assert asyncio.run(client.resolve_radiology_order_by_accession("ACC-1")) is None
        assert len(_OkClient.requests) == 1, f"request should have gone out under {opt_in}"


# --- an order back to its accession number: how a signed report finds a study that arrived without
#     its order ---------------------------------------------------------------------------------

def _answering(monkeypatch, status, **answer):
    """A client whose server gives every request this answer; returns it and the requests it got."""
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, **answer)

    real = httpx.AsyncClient
    monkeypatch.setattr(openmrs_rest_module.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return OpenmrsRestClient(base_url="http://localhost:8080/openmrs/ws/rest/v1"), seen


# What the REST module answers for an order it does not have (read from a running RIS).
_NO_SUCH_ORDER = {"error": {
    "message": "Object with given uuid doesn't exist [null]",
    "detail": "org.openmrs.module.webservices.rest.web.response.ObjectNotFoundException"}}


@pytest.mark.parametrize("status,answer,accession", [
    (200, {"json": {"accessionNumber": "ACC-1", "resourceVersion": "2.0"}}, "ACC-1"),
    (200, {"json": {"accessionNumber": None}}, None),
    (404, {"json": _NO_SUCH_ORDER}, None),
])
def test_the_accession_number_of_an_order(monkeypatch, status, answer, accession):
    client, seen = _answering(monkeypatch, status, **answer)
    assert asyncio.run(client.accession_of_order("o-1")) == accession
    assert [(r.url.path, dict(r.url.params)) for r in seen] == [
        ("/openmrs/ws/rest/v1/radiologyorder/o-1", {"v": "custom:(accessionNumber)"})]


@pytest.mark.parametrize("status,answer", [
    (404, {"text": "<title>HTTP Status 404 - Not Found</title>"}),  # Tomcat without OpenMRS
    (302, {"headers": {"Location": "/openmrs/initialsetup"}}),      # OpenMRS is setting up
    (403, {"json": {"error": {"message": "Privileges required: Get Radiology Orders"}}}),
    (503, {"text": "Service Unavailable"}),
])
def test_an_answer_that_is_not_about_the_order_raises(monkeypatch, status, answer):
    """The caller drops a report whose order the RIS does not know, so none of these may read as
    "no such order"."""
    client, _ = _answering(monkeypatch, status, **answer)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(client.accession_of_order("o-1"))
