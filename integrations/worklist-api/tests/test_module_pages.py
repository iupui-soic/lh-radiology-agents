"""The two pages as pages of the RIS (#222): the JSON the radiology module draws them from, and the
switch that sends a browser on to them.

The fakes are the ones test_ack.py and test_inbox.py use for the same routes, so both forms of an
answer are read off the same ledger. Those two files pin the pages as they are with the switch off.
"""
from __future__ import annotations

import pathlib
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

import test_ack
import test_inbox
from radagent_common.ack_link import verify_ack_task
from radagent_common.comms_ledger import (
    ESCALATION_NOBODY_PAGED, ESCALATION_PAGED, FINDING_LABEL_URL,
)
from radagent_common.fhir_models import (
    Communication, CommunicationPayload, Extension, Reference, TaskStatus,
)

from ack import _DISPOSITIONS, _PENDING
from held_reports import HeldReport
from inbox import RECENT_ACK_DAYS
from main import create_app
from module_pages import ACK_PAGE, LIST_PAGE
from page_headers import PAGE_HEADERS
from viewer_sign_in import safe_next

JSON = {"Accept": "application/json"}
# What a browser sends when it opens a link.
BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
WHO = "Dr Referrer (uuid-ref)"
PAST = "2020-01-01T00:00:00+00:00"
URL = "/ack/task-7"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", test_ack._SECRET)
    monkeypatch.delenv("RIS_MODULE_PAGES", raising=False)


def _sig(task_id: str = "task-7") -> dict:
    return {"sig": test_ack._sig(task_id)}


def _ack(task=None, **kwargs):
    return test_ack._rig_for(task or test_ack._addressed_task(), **kwargs)


def _late(escalation=None, **kwargs):
    return test_ack._addressed_task(deadline=PAST, escalation=escalation, status=(
        TaskStatus.FAILED if escalation else TaskStatus.REQUESTED), **kwargs)


def _has_the_page_headers(r) -> None:
    for name, value in PAGE_HEADERS.items():
        assert r.headers.get(name) == value, name
    assert "www-authenticate" not in r.headers


# --- the ack page's JSON: the same gates, in the same order -----------------------------------------

@pytest.mark.parametrize("switch", ["", "true"], ids=["switch off", "switch on"])
@pytest.mark.parametrize("accept", [JSON, BROWSER], ids=["module page", "browser"])
def test_a_forged_link_is_refused_before_anything_else(monkeypatch, switch, accept):
    monkeypatch.setenv("RIS_MODULE_PAGES", switch)
    client, ledger, identity = _ack()
    for call in (client.get, client.post):
        r = call(URL, params={"sig": "0" * 64}, headers=accept, follow_redirects=False)
        assert r.status_code == 403 and "location" not in r.headers
    assert identity.session_attempts == [] and ledger.calls == []


def test_a_post_from_another_site_is_refused_before_the_session_is_used():
    client, ledger, identity = _ack()
    r = client.post(URL, params=_sig(), headers={**JSON, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and r.json() == {"error": "not from the acknowledgement page"}
    _has_the_page_headers(r)
    assert identity.session_attempts == [] and ledger.calls == []


def test_without_a_session_the_answer_is_401_and_no_login_box():
    client, ledger, _ = _ack()
    client.cookies.clear()
    for r in (client.get(URL, params=_sig(), headers=JSON, follow_redirects=False),
              client.post(URL, params=_sig(), headers=JSON, follow_redirects=False)):
        assert r.status_code == 401 and r.json() == {"error": "not signed in"}
        _has_the_page_headers(r)
    assert ledger.comm_reads == [] and ledger.calls == []


def test_a_task_the_ledger_does_not_know_is_404():
    client, ledger, _ = _ack()
    ledger.task = None
    assert client.get(URL, params=_sig(), headers=JSON).status_code == 404


# --- what it says ------------------------------------------------------------------------------------

def test_the_module_page_gets_the_facts_and_opening_it_records_nothing():
    client, ledger, _ = _ack()
    r = client.get(URL, params=_sig(), headers=JSON)
    assert r.status_code == 200
    assert r.json() == {
        "state": "waiting", "finding": "pneumothorax", "who": WHO, "onBehalfOf": None, "late": None,
        "answers": [{"code": code, "label": label} for code, label in _DISPOSITIONS.items()]}
    _has_the_page_headers(r)
    assert ledger.calls == []


@pytest.mark.parametrize("task,on_behalf_of,late", [
    (test_ack._addressed_task(deadline="2999-01-01T00:00:00+00:00"), None, None),
    (test_ack._addressed_task(owner="prov-other"), "Dr Addressee", None),
    (_late(), None, {"deadline": PAST, "escalation": None}),
    (_late(ESCALATION_PAGED), None, {"deadline": PAST, "escalation": ESCALATION_PAGED}),
    (_late(ESCALATION_NOBODY_PAGED, owner="prov-other"), "Dr Addressee",
     {"deadline": PAST, "escalation": ESCALATION_NOBODY_PAGED}),
], ids=["in time", "on behalf", "late", "late, on-call paged", "late, on behalf, nobody paged"])
def test_on_behalf_of_late_and_paged_are_said_before_the_tap_and_after_it(task, on_behalf_of, late):
    client, ledger, _ = _ack(task)
    before = client.get(URL, params=_sig(), headers=JSON).json()
    after = client.post(URL, params=_sig(), headers=JSON,
                        data={"disposition": "patient-contacted"}).json()
    for said in (before, after):
        assert (said["who"], said["onBehalfOf"], said["late"]) == (WHO, on_behalf_of, late)
    assert after["state"] == "recorded" and after["answer"] == "Patient contacted"
    # What went on the ledger says the same.
    assert ledger.calls == [{
        "task_id": "task-7", "acknowledged_by": WHO, "on_behalf_of": on_behalf_of,
        "late_deadline_iso": late and late["deadline"], "disposition": "patient-contacted"}]


def test_the_addressee_is_named_as_on_the_page_here():
    client, _, identity = _ack(test_ack._addressed_task(owner="prov-other", owner_display=None),
                               provider_names={"prov-other": "dr.novak - Tomas Novak"})
    assert client.get(URL, params=_sig(), headers=JSON).json()["onBehalfOf"] == "dr.novak - Tomas Novak"
    assert identity.name_lookups[0][1].cookies == {"JSESSIONID": "sess-live"}


@pytest.mark.parametrize("task,code,expected", [
    (test_ack._addressed_task(), _PENDING, True),
    (test_ack._addressed_task(), "patient-contacted", False),
    (_late(ESCALATION_NOBODY_PAGED), _PENDING, True),
    (_late(ESCALATION_PAGED), _PENDING, False),
], ids=["pending", "another answer", "nobody paged", "on-call paged"])
def test_no_reminder_is_said_when_the_page_here_says_it(task, code, expected):
    assert _ack(task)[0].post(URL, params=_sig(), headers=JSON,
                              data={"disposition": code}).json()["noReminder"] is expected
    assert ("Do not count on a reminder" in _ack(task)[0].post(
        URL, params=_sig(), data={"disposition": code}).text) is expected


def test_a_tap_without_an_answer_the_page_offers_still_records_the_acknowledgement():
    client, ledger, _ = _ack()
    r = client.post(URL, params=_sig(), headers=JSON, data={"disposition": "<b>made up</b>"})
    assert r.json()["state"] == "recorded" and r.json()["answer"] is None
    assert ledger.calls[0]["disposition"] is None


def test_an_acknowledged_result_says_so_and_a_second_tap_records_nothing():
    client, ledger, _ = _ack()
    client.post(URL, params=_sig(), headers=JSON, data={"disposition": "other"})
    already = {"state": "acknowledged", "finding": "pneumothorax"}
    assert client.get(URL, params=_sig(), headers=JSON).json() == already
    assert client.post(URL, params=_sig(), headers=JSON, data={"disposition": "other"}).json() == already
    assert len(ledger.calls) == 1


def test_the_finding_is_its_label_and_not_the_composed_notification():
    """#241. With the composer on, the Communication's message is a whole notification in
    markdown. The module's page gets the label in all three answers, as the page here does, and
    an escalation keeps its mark."""
    client, ledger, _ = _ack()
    ledger.comm = test_ack._notification(test_ack._COMPOSED)
    waiting = client.get(URL, params=_sig(), headers=JSON).json()
    recorded = client.post(URL, params=_sig(), headers=JSON, data={"disposition": "other"}).json()
    already = client.get(URL, params=_sig(), headers=JSON).json()
    answers = (waiting, recorded, already)
    assert [a["state"] for a in answers] == ["waiting", "recorded", "acknowledged"]
    assert [a["finding"] for a in answers] == ["pneumothorax"] * 3
    ledger.comm = test_ack._notification("[ESCALATED] pneumothorax")
    assert client.get(URL, params=_sig(), headers=JSON).json()["finding"] == "[ESCALATED] pneumothorax"


# --- the list's JSON ---------------------------------------------------------------------------------

class _Held:
    def __init__(self, reports):
        self.reports = reports

    async def signed_by(self, provider_uuid, proof):
        return self.reports


def _list(tasks, *, session: str | None = "sess-live", provider=test_inbox.ME):
    ledger = test_inbox.FakeLedger(tasks)
    client = TestClient(create_app(
        orthanc=object(), assignment=object(), store=test_inbox._NullStore(), ledger=ledger,
        identity=test_inbox.FakeIdentity(provider), records=test_inbox.FakeRecords()))
    if session:
        client.cookies.set("JSESSIONID", session)
    return client, ledger


def test_the_list_has_only_the_physicians_own_results_most_urgent_first():
    client, ledger = _list([
        test_inbox._task("t-acked", status=TaskStatus.COMPLETED,
                         notes=[test_inbox._ack_note("acknowledged by Dr Me")]),
        test_inbox._task("t-open", comm="comm-2", patient="pat-2"),
        test_inbox._task("t-other", owner=test_inbox.OTHER, patient="pat-9"),
        test_inbox._task("t-missed", status=TaskStatus.FAILED, due_in=-30)])
    r = client.get("/inbox", headers=JSON, params={"owner": test_inbox.OTHER})
    body = r.json()
    assert [row["ack"]["task"] for row in body["results"]] == ["t-missed", "t-open", "t-acked"]
    assert all(verify_ack_task(row["ack"]["task"], row["ack"]["sig"]) for row in body["results"])
    assert body["results"][1] == {
        "patient": "100-2 - Ben Okoro", "exam": "CHEST XRAY / accession ACC-order-2",
        "finding": "Aortic dissection", "sent": test_inbox._COMMS["comm-2"].sent.isoformat(),
        "state": "open", "status": "Due in 30 min", "ack": body["results"][1]["ack"]}
    assert "Other Patient" not in r.text and ledger.owner_queries == [f"Practitioner/{test_inbox.ME}"]
    # The counts are the ones the user bar and the home page show.
    summary = client.get("/inbox/summary").json()
    assert (body["unacknowledged"], body["escalated"]) == (2, 1)
    assert (summary["unacknowledged"], summary["escalated"]) == (2, 1)
    assert body["hasProvider"] is True and body["recentDays"] == RECENT_ACK_DAYS
    _has_the_page_headers(r)
    assert ledger.writes == []


@pytest.mark.parametrize("session", [None, "sess-stale"])
def test_the_list_is_401_without_a_live_session(session):
    client, ledger = _list([test_inbox._task("t-1")], session=session)
    r = client.get("/inbox", headers=JSON)
    assert r.status_code == 401 and r.json() == {"error": "not signed in"}
    _has_the_page_headers(r)
    assert ledger.owner_queries == []


def test_a_user_who_is_no_provider_gets_an_empty_list_that_says_why():
    client, ledger = _list([test_inbox._task("t-1")], provider=None)
    body = client.get("/inbox", headers=JSON).json()
    assert body["hasProvider"] is False and body["results"] == [] and body["held"] == []
    assert ledger.owner_queries == []


def test_a_row_has_no_link_while_the_ack_page_is_not_configured(monkeypatch):
    client, _ = _list([test_inbox._task("t-1")])
    monkeypatch.delenv("CRITCOM_ACK_HMAC_SECRET")
    assert client.get("/inbox", headers=JSON).json()["results"][0]["ack"] is None


def test_a_row_names_the_finding_by_its_label(monkeypatch):
    """#241, as in the Finding column of the page here. An escalation keeps its mark."""
    monkeypatch.setitem(test_inbox._COMMS, "comm-1", Communication(
        id="comm-1", about=[Reference(reference="ServiceRequest/order-1")],
        payload=[CommunicationPayload(contentString=test_inbox._COMPOSED)],
        extension=[Extension(url=FINDING_LABEL_URL, valueString="Large left pneumothorax")]))
    monkeypatch.setitem(test_inbox._COMMS, "comm-2", Communication(
        id="comm-2", about=[Reference(reference="ServiceRequest/order-2")],
        payload=[CommunicationPayload(contentString="[ESCALATED] Aortic dissection")],
        extension=[Extension(url=FINDING_LABEL_URL, valueString="Aortic dissection")]))
    client, _ = _list([test_inbox._task("t-1"), test_inbox._task("t-2", comm="comm-2", patient="pat-2")])
    results = client.get("/inbox", headers=JSON).json()["results"]
    assert {r["finding"] for r in results} == {"Large left pneumothorax", "[ESCALATED] Aortic dissection"}


@pytest.mark.parametrize("reports,expected", [
    (None, None), ([], []),
    ([HeldReport(workflow_id="wf_1", since="2026-12-26T08:00:00+00:00", order_uuid="order-1")],
     [{"patient": "Patient record not available to you", "exam": "CHEST XRAY / accession ACC-order-1",
       "since": "2026-12-26T08:00:00+00:00", "workflowId": "wf_1"}]),
], ids=["could not be checked", "none", "one"])
def test_the_reports_on_hold_come_with_the_list(monkeypatch, reports, expected):
    monkeypatch.setattr("main.HeldReports", lambda *a: _Held(reports))

    async def nobody(self, order_uuid, proof):
        return None
    monkeypatch.setattr(test_inbox.FakeRecords, "order_patient", nobody, raising=False)
    assert _list([])[0].get("/inbox", headers=JSON).json()["held"] == expected


# --- the switch --------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [None, "", "false", "0", "no"])
def test_off_as_shipped_a_browser_gets_the_pages_here(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("RIS_MODULE_PAGES", value)
    r = _ack()[0].get(URL, params=_sig(), headers=BROWSER, follow_redirects=False)
    assert r.status_code == 200 and "Acknowledge critical result" in r.text
    r = _list([])[0].get("/inbox", headers=BROWSER, follow_redirects=False)
    assert r.status_code == 200 and "<h1" in r.text


def test_a_browser_that_also_names_json_gets_the_pages_here():
    both = {"Accept": "text/html,application/json;q=0.9"}
    for r in (_ack()[0].get(URL, params=_sig(), headers=both), _list([])[0].get("/inbox", headers=both)):
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")


def test_the_pages_are_where_the_radiology_module_has_them():
    # CriticalResultPagesController there maps these two.
    assert ACK_PAGE == "/openmrs/module/radiology/criticalResultAck.htm"
    assert LIST_PAGE == "/openmrs/module/radiology/criticalResults.htm"


def test_on_a_link_opens_the_modules_ack_page_with_no_sign_in_and_no_read(monkeypatch):
    monkeypatch.setenv("RIS_MODULE_PAGES", "true")
    client, ledger, identity = _ack()
    client.cookies.clear()
    r = client.get(URL, params={**_sig(), "next": "https://elsewhere.example"}, headers=BROWSER,
                   follow_redirects=False)
    to = r.headers["location"]
    assert r.status_code == 302 and to == f"{ACK_PAGE}?task=task-7&sig={test_ack._sig()}"
    _has_the_page_headers(r)
    assert identity.session_attempts == [] and ledger.comm_reads == []
    # The module's page sends a signed-out user through the sign-in bridge, which comes back to it.
    assert safe_next(to) == to and safe_next(LIST_PAGE) == LIST_PAGE


def test_on_a_task_id_cannot_add_to_the_address(monkeypatch):
    monkeypatch.setenv("RIS_MODULE_PAGES", "true")
    odd = "7&sig=x#y"
    r = _ack()[0].get("/ack/7%26sig=x%23y", params=_sig(odd), headers=BROWSER, follow_redirects=False)
    to = urlsplit(r.headers["location"])
    assert to.path == ACK_PAGE and parse_qs(to.query) == {"task": [odd], "sig": [test_ack._sig(odd)]}


def test_on_the_list_opens_the_modules_list_whatever_the_request_says(monkeypatch):
    monkeypatch.setenv("RIS_MODULE_PAGES", "true")
    client, ledger = _list([], session=None)
    r = client.get("/inbox?next=//elsewhere.example", headers=BROWSER, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (302, LIST_PAGE)
    _has_the_page_headers(r)


def test_on_the_module_still_gets_json_and_an_open_page_here_can_still_be_answered(monkeypatch):
    client, ledger, _ = _ack()
    monkeypatch.setenv("RIS_MODULE_PAGES", "true")
    assert client.get(URL, params=_sig(), headers=JSON, follow_redirects=False).json()["state"] == "waiting"
    assert _list([])[0].get("/inbox", headers=JSON, follow_redirects=False).json()["results"] == []
    # The bare page, opened before the switch was turned on.
    r = client.post(URL, params=_sig(), headers=BROWSER, data={"disposition": "other"},
                    follow_redirects=False)
    assert r.status_code == 200 and "Critical result acknowledged" in r.text
    assert len(ledger.calls) == 1


def test_the_stack_passes_the_switch_and_ships_it_off():
    compose = (pathlib.Path(__file__).resolve().parents[3] / "docker-compose.yml").read_text()
    service = compose.split("\n  worklist-api:\n", 1)[1].split("\n  communications:\n", 1)[0]
    assert "RIS_MODULE_PAGES: ${RIS_MODULE_PAGES:-}\n" in service
