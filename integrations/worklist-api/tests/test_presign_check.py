"""The check before Complete (#164): GET /presign-check, for the report form of the radiology module.

TestClient, with the RIS and the orchestrator each behind an httpx MockTransport, so the requests the
route really makes are what is tested.
"""
from __future__ import annotations

import pathlib
import re

import httpx
import pytest
from fastapi.testclient import TestClient

import inbox
from main import create_app
from presign_check import DraftReader, PresignCheckClient

DRAFT = "3f0c6a52-0000-4000-8000-0000000000d1"
SAVED = "2026-12-01T10:00:30.000+0000"                     # as the RIS writes a time
ISSUES = [{"ruleId": "critical-comm-required", "severity": "FAIL"},
          {"ruleId": "impression-section-present", "severity": "WARN"}]


class Rig:
    """The RIS gives the draft to the session "sess-reader" only."""

    def __init__(self) -> None:
        self.report: dict = {"status": "DRAFT",
                             "auditInfo": {"dateCreated": "2026-12-01T09:00:00.000+0000",
                                           "dateChanged": SAVED}}
        self.answer: httpx.Response | Exception = httpx.Response(200, json={
            "draftRead": True, "issues": ISSUES, "draftSavedAt": "2026-12-01T10:00:30+00:00"})
        self.ris: list[httpx.Request] = []
        self.orchestrator: list[httpx.Request] = []

    def on_ris(self, request: httpx.Request) -> httpx.Response:
        self.ris.append(request)
        if request.headers.get("cookie") != "JSESSIONID=sess-reader":
            return httpx.Response(403, json={"error": {"message": "Privileges required"}})
        return httpx.Response(200, json=self.report)

    def on_orchestrator(self, request: httpx.Request) -> httpx.Response:
        self.orchestrator.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture()
def rig(monkeypatch) -> Rig:
    rig = Rig()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(inbox.httpx, "AsyncClient", lambda **kwargs: real_client(
        **{"transport": httpx.MockTransport(rig.on_ris), **kwargs}))

    class _Store:
        def size(self) -> int:
            return 0

    rig.client = TestClient(create_app(
        orthanc=object(), assignment=object(), store=_Store(), ledger=object(), identity=object(),
        findings_store=object(), drafts=DraftReader(base_url="http://ris.test/ws/rest/v1"),
        presign_checker=PresignCheckClient(base_url="http://orchestrator.test:8090", token="secret",
                                           transport=httpx.MockTransport(rig.on_orchestrator))))
    rig.client.cookies.set("JSESSIONID", "sess-reader")
    return rig


def _ask(rig: Rig, report: str = DRAFT):
    return rig.client.get("/presign-check", params={"report": report})


# --- the answer ------------------------------------------------------------------------------------

def test_the_form_gets_the_rules_that_would_hold_the_report(rig):
    r = _ask(rig)
    assert r.status_code == 200 and r.json() == {"draftRead": True, "issues": ISSUES}
    assert r.headers["cache-control"] == "no-store"


def test_the_draft_is_asked_about_by_id_with_the_internal_token(rig):
    _ask(rig)
    (asked,) = rig.orchestrator
    assert str(asked.url) == f"http://orchestrator.test:8090/internal/reports/{DRAFT}/presign-check"
    assert asked.method == "GET" and asked.headers["x-internal-token"] == "secret"
    assert "cookie" not in asked.headers                       # the caller's session goes to the RIS only


def test_a_draft_nothing_would_hold_is_read_with_no_issues(rig):
    rig.answer = httpx.Response(200, json={
        "draftRead": True, "issues": [], "draftSavedAt": "2026-12-01T10:00:31+00:00"})
    assert _ask(rig).json() == {"draftRead": True, "issues": []}


def test_nothing_else_the_orchestrator_might_say_reaches_the_form(rig):
    rig.answer = httpx.Response(200, json={
        "draftRead": True, "draftSavedAt": "2026-12-01T10:00:30+00:00", "impression": "SECRET",
        "issues": [{**ISSUES[0], "message": "SECRET REPORT TEXT"}]})
    assert _ask(rig).json() == {"draftRead": True, "issues": ISSUES[:1]}


# --- not checked is not the same as nothing found -----------------------------------------------------

@pytest.mark.parametrize("answer", [
    {"draftRead": False, "issues": [], "draftSavedAt": None},
    {"draftRead": False, "issues": [], "draftSavedAt": "2026-12-01T10:00:30+00:00"},
    {"draftRead": True, "issues": [], "draftSavedAt": "2026-12-01T10:00:29+00:00"},
    {"draftRead": True, "issues": [], "draftSavedAt": None},
], ids=["not in fhir2", "the verifier could not read its text",
        "in fhir2 as it was before its last save", "saved at no known time"])
def test_a_draft_that_was_not_checked_is_said_to_be_unread(rig, answer):
    rig.answer = httpx.Response(200, json=answer)
    r = _ask(rig)
    assert r.status_code == 200 and r.json() == {"draftRead": False, "issues": []}


def test_a_draft_saved_once_counts_from_when_it_was_created(rig):
    rig.report["auditInfo"] = {"dateCreated": SAVED, "dateChanged": None}
    assert _ask(rig).json()["draftRead"] is True
    rig.report["auditInfo"] = {"dateCreated": "2026-12-01T10:00:31.000+0000", "dateChanged": None}
    assert _ask(rig).json()["draftRead"] is False


@pytest.mark.parametrize("answer", [
    httpx.ConnectError("orchestrator down"), httpx.ReadTimeout("too slow"),
    httpx.Response(200, text="not json"), httpx.Response(404), httpx.Response(409),
    httpx.Response(502), httpx.Response(503), httpx.Response(401),
], ids=["down", "too slow", "not json", "no study", "not ready", "a step failed", "not set up",
        "wrong token"])
def test_a_check_that_could_not_run_is_an_error(rig, answer):
    rig.answer = answer
    r = _ask(rig)
    assert r.status_code == 503 and "issues" not in r.json()


# --- only for a draft the caller may open ----------------------------------------------------------

def test_the_draft_is_read_as_the_caller_and_without_its_text(rig):
    _ask(rig)
    (read,) = rig.ris
    assert read.url.path == f"/ws/rest/v1/radiologyreport/{DRAFT}"
    assert read.url.params["v"] == "custom:(status,auditInfo:(dateCreated,dateChanged))"
    assert "authorization" not in read.headers


def test_who_may_not_open_the_draft_learns_nothing(rig):
    rig.client.cookies.set("JSESSIONID", "sess-referring-physician")
    r = _ask(rig)
    assert r.status_code == 404 and "www-authenticate" not in r.headers
    assert rig.orchestrator == []


def test_a_completed_report_is_not_checked(rig):
    rig.report["status"] = "COMPLETED"
    assert _ask(rig).status_code == 404
    assert rig.orchestrator == []


def test_without_a_session_nothing_is_read(rig):
    rig.client.cookies.clear()
    r = _ask(rig)
    assert r.status_code == 401 and "www-authenticate" not in r.headers
    assert rig.ris == [] and rig.orchestrator == []


@pytest.mark.parametrize("report", ["", "..", "../session", "a/b", "a b", "a?v=full", "x" * 65, "a\n"])
def test_an_id_that_could_leave_its_place_in_the_url_is_refused(rig, report):
    assert _ask(rig, report).status_code == 400
    assert rig.ris == [] and rig.orchestrator == []


def test_it_is_read_only(rig):
    assert rig.client.post("/presign-check", params={"report": DRAFT}).status_code == 405
    _ask(rig)
    assert {r.method for r in rig.ris + rig.orchestrator} == {"GET"}


# --- the front door ---------------------------------------------------------------------------------

_CADDYFILE = pathlib.Path(__file__).resolve().parents[3] / "docker" / "caddy" / "Caddyfile"


def test_the_route_is_served_under_the_openmrs_session_cookie_path():
    caddy = "\n".join(line.split("#", 1)[0] for line in _CADDYFILE.read_text().splitlines())
    assert re.search(r"^\s*@presign_check path /openmrs/presign-check\s*$", caddy, re.M)
    block = re.search(r"handle @presign_check \{(.*?)\}", caddy, re.S)
    assert block and "uri strip_prefix /openmrs" in block.group(1)
    assert "reverse_proxy worklist-api:8107" in block.group(1)
    # Before the catch-all, or OpenMRS answers /openmrs/presign-check itself.
    assert caddy.index("handle @presign_check") < caddy.index("handle /openmrs/* {")
