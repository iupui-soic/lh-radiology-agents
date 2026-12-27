"""The referring physician's "My critical results" (#161): GET /inbox and /inbox/summary.

TestClient + injected fakes, like test_ack.py. The load-bearing property is the first one: whose
results comes from the OpenMRS session alone. The fake ledger below ignores the owner filter on
purpose and hands back every physician's Tasks, so these tests prove the page's own check rather
than trusting the store's search.
"""
from __future__ import annotations

import asyncio
import pathlib
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from radagent_common.ack_link import verify_ack_task
from radagent_common.comms_ledger import ACK_TASK_CODE, FINDING_LABEL_URL, TASK_TYPE_SYSTEM
from radagent_common.fhir_models import (
    CodeableConcept,
    Coding,
    Communication,
    CommunicationPayload,
    Extension,
    Period,
    Reference,
    Task,
    TaskRestriction,
    TaskStatus,
)

from ack import _DISPOSITIONS, Caller
from inbox import assess
from main import create_app

_SECRET = "inbox-test-secret"
ME, OTHER = "prov-me", "prov-other"
NOW = datetime.now(timezone.utc)


def _task(task_id: str, *, owner: str = ME, status: TaskStatus = TaskStatus.REQUESTED,
          due_in: int = 30, notes: list | None = None, comm: str = "comm-1",
          patient: str = "pat-1", ack_type: bool = True) -> Task:
    return Task(
        id=task_id, status=status,
        code=CodeableConcept(coding=[Coding(system=TASK_TYPE_SYSTEM,
                                            code=ACK_TASK_CODE if ack_type else "something-else")]),
        focus=Reference(reference=f"Communication/{comm}"),
        for_=Reference(reference=f"Patient/{patient}"),
        authoredOn=NOW - timedelta(minutes=20),
        owner=Reference(reference=f"Practitioner/{owner}"),
        restriction=TaskRestriction(repetitions=1, period=Period(
            start=NOW - timedelta(minutes=20), end=NOW + timedelta(minutes=due_in))),
        note=notes or [])


def _ack_note(text: str, minutes_ago: int = 5) -> dict:
    return {"text": text, "time": (NOW - timedelta(minutes=minutes_ago)).isoformat()}


_COMMS = {
    "comm-1": Communication(id="comm-1", about=[Reference(reference="ServiceRequest/order-1")],
                            sent=NOW - timedelta(minutes=20),
                            payload=[CommunicationPayload(contentString="Large left pneumothorax")]),
    "comm-2": Communication(id="comm-2", about=[Reference(reference="ServiceRequest/order-2")],
                            sent=NOW - timedelta(hours=3),
                            payload=[CommunicationPayload(contentString="Aortic dissection")]),
}


class FakeLedger:
    """Ignores the owner filter on purpose: it returns every Task it holds (rule 1)."""

    def __init__(self, tasks: list[Task], fail_comms: bool = False):
        self.tasks = tasks
        self.fail_comms = fail_comms
        self.owner_queries: list[str] = []
        self.writes: list[str] = []

    async def search_ack_tasks_for_owner(self, owner_ref: str, *, count: int = 100) -> list[Task]:
        self.owner_queries.append(owner_ref)
        return list(self.tasks)

    async def get_communication(self, comm_id: str) -> Communication:
        if self.fail_comms:
            raise RuntimeError("ledger down")
        return _COMMS[comm_id]

    async def complete_ack_task(self, *args, **kwargs):
        self.writes.append("complete_ack_task")

    async def update_task_status(self, *args, **kwargs):
        self.writes.append("update_task_status")


class FakeIdentity:
    def __init__(self, provider_uuid: str | None = ME):
        self.provider_uuid = provider_uuid
        self.sessions: list[str] = []

    async def whoami_session(self, jsessionid: str):
        self.sessions.append(jsessionid)
        return Caller("Dr Me (5b2c7a90-0000-4000-8000-000000000001)", self.provider_uuid) \
            if jsessionid == "sess-live" else None

    async def whoami(self, username: str, password: str):
        raise AssertionError("the inbox must never fall back to Basic credentials")

    async def provider_name(self, provider_uuid: str, proof):
        return None


class FakeRecords:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.proofs: list = []

    async def patient_label(self, patient_uuid: str, proof):
        self.proofs.append(proof)
        return None if self.fail else {"pat-1": "100-1 - Ana Lima", "pat-2": "100-2 - Ben Okoro",
                                       "pat-9": "100-9 - Other Patient"}.get(patient_uuid)

    async def order_label(self, order_uuid: str, proof):
        return (None, None) if self.fail else ("CHEST XRAY", f"ACC-{order_uuid}")


class _NullStore:
    def size(self) -> int:
        return 0

    def all(self) -> dict:
        return {}

    def all_step_states(self) -> dict:
        return {}


@pytest.fixture()
def rig(monkeypatch):
    def build(tasks: list[Task], *, provider: str | None = ME, records: FakeRecords | None = None,
              secret: str | None = _SECRET, fail_comms: bool = False):
        if secret:
            monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", secret)
        else:
            monkeypatch.delenv("CRITCOM_ACK_HMAC_SECRET", raising=False)
        ledger = FakeLedger(tasks, fail_comms=fail_comms)
        identity = FakeIdentity(provider)
        records = records or FakeRecords()
        client = TestClient(create_app(
            orthanc=object(), assignment=object(), store=_NullStore(),
            ledger=ledger, identity=identity, records=records))
        return client, ledger, identity, records
    return build


def _signed_in(client: TestClient) -> TestClient:
    client.cookies.set("JSESSIONID", "sess-live")
    return client


def _rows(page: str) -> list[str]:
    return re.findall(r"<tr><td>.*?</tr>", page, re.S)


# --- rule 1: whose results -------------------------------------------------------------

def test_a_physician_sees_only_their_own_results_even_from_a_ledger_that_ignores_the_filter(rig):
    client, ledger, _, _ = rig([
        _task("t-mine-1"), _task("t-mine-2", comm="comm-2", patient="pat-2"),
        _task("t-other", owner=OTHER, patient="pat-9"),
        _task("t-not-an-ack", ack_type=False),
    ])
    page = _signed_in(client).get("/inbox").text
    assert ledger.owner_queries == [f"Practitioner/{ME}"]
    assert len(_rows(page)) == 2
    assert "Ana Lima" in page and "Ben Okoro" in page
    assert "Other Patient" not in page and "t-other" not in page and "t-not-an-ack" not in page
    summary = client.get("/inbox/summary").json()
    assert summary == {"unacknowledged": 2, "escalated": 0, "held": 0}


def test_no_request_parameter_can_switch_the_physician(rig):
    client, ledger, _, _ = rig([_task("t-mine-1"), _task("t-other", owner=OTHER, patient="pat-9")])
    _signed_in(client)
    for path in ("/inbox", "/inbox/summary"):
        client.get(path, params={"owner": f"Practitioner/{OTHER}", "provider": OTHER})
    assert set(ledger.owner_queries) == {f"Practitioner/{ME}"}
    assert "Other Patient" not in client.get("/inbox", params={"owner": OTHER}).text


def test_labels_are_read_with_the_physicians_own_session(rig):
    client, _, _, records = rig([_task("t-mine-1")])
    _signed_in(client).get("/inbox")
    assert records.proofs and all(p.cookies == {"JSESSIONID": "sess-live"} and p.auth is None
                                  for p in records.proofs)


# --- rule 2: no second sign-in, no browser login box ------------------------------------

@pytest.mark.parametrize("cookie", [None, "sess-stale"], ids=["no session", "stale session"])
def test_without_a_live_session_the_page_points_to_the_openmrs_login(rig, cookie):
    client, ledger, _, _ = rig([_task("t-mine-1")])
    if cookie:
        client.cookies.set("JSESSIONID", cookie)
    page = client.get("/inbox")
    # The sign-in comes back to the list: the bridge's own URL for it, spelled out in inbox.py.
    from viewer_sign_in import sign_in_url
    assert sign_in_url("/openmrs/inbox") == "/openmrs/viewer-session?next=%2Fopenmrs%2Finbox"
    assert page.status_code == 200 and 'href="/openmrs/viewer-session?next=%2Fopenmrs%2Finbox"' in page.text
    assert "WWW-Authenticate" not in page.headers
    summary = client.get("/inbox/summary")
    assert summary.status_code == 401 and "WWW-Authenticate" not in summary.headers
    assert ledger.owner_queries == []


def test_a_session_without_a_provider_record_gets_an_explanation_not_someone_elses_list(rig):
    client, ledger, _, _ = rig([_task("t-mine-1")], provider=None)
    page = _signed_in(client).get("/inbox").text
    assert "not linked to a provider" in page and not _rows(page)
    assert client.get("/inbox/summary").json() == {"unacknowledged": 0, "escalated": 0, "held": 0}
    assert ledger.owner_queries == []


# --- what each row says -------------------------------------------------------------------

def test_unacknowledged_first_most_urgent_first_then_acknowledged_newest_first(rig):
    client, _, _, _ = rig([
        _task("t-acked-old", notes=[_ack_note("acknowledged by Dr Me", minutes_ago=600)],
              status=TaskStatus.COMPLETED, due_in=-500),
        _task("t-later", due_in=50, comm="comm-2", patient="pat-2"),
        _task("t-acked-new", notes=[_ack_note("acknowledged by Dr Me", minutes_ago=5)],
              status=TaskStatus.COMPLETED),
        _task("t-overdue", due_in=-10),
        _task("t-escalated", status=TaskStatus.FAILED, due_in=-30),
    ])
    rows = _rows(_signed_in(client).get("/inbox").text)
    order = [re.search(r"ack/(t-[a-z-]+)\?", r).group(1) for r in rows]
    assert order == ["t-escalated", "t-overdue", "t-later", "t-acked-new", "t-acked-old"]


def test_an_escalated_result_says_it_was_not_acknowledged_in_time(rig):
    """Not that on-call was paged: the Task is marked FAILED before on-call is looked for, and with
    nobody on call nobody is paged (#156 review)."""
    client, _, _, _ = rig([_task("t-esc", status=TaskStatus.FAILED, due_in=-30)])
    page = _signed_in(client).get("/inbox").text
    assert "Not acknowledged in time (overdue by 30 min)" in page and "paged" not in page
    # #204: the first line counts it the same way, and names no on-call.
    assert "1 critical result waiting for your acknowledgement, 1 not acknowledged in time." in page
    assert "on-call" not in page
    assert client.get("/inbox/summary").json() == {"unacknowledged": 1, "escalated": 1, "held": 0}


def test_an_acknowledged_result_says_who_and_what_was_done_and_drops_off_after_30_days(rig):
    client, _, _, _ = rig([
        _task("t-done", status=TaskStatus.COMPLETED,
              notes=[_ack_note("acknowledged by Dr Me (5b2c7a90-0000-4000-8000-000000000001)"
                               "; disposition: patient-contacted")]),
        _task("t-ancient", status=TaskStatus.COMPLETED,
              notes=[_ack_note("acknowledged by Dr Me", minutes_ago=31 * 24 * 60)]),
    ])
    page = _signed_in(client).get("/inbox").text
    assert "Acknowledged by Dr Me. Patient contacted" in page
    assert "5b2c7a90" not in page                      # the user uuid stays off the page
    assert "t-ancient" not in page
    assert client.get("/inbox/summary").json() == {"unacknowledged": 0, "escalated": 0, "held": 0}


def test_a_late_ack_after_escalation_counts_as_acknowledged_though_the_status_stays_failed():
    """complete_ack_task keeps FAILED on an escalated Task, so the note decides (#128)."""
    task = _task("t-late", status=TaskStatus.FAILED, due_in=-90, notes=[_ack_note(
        "late acknowledgement by Dr Me; deadline was 2026-11-28T10:00:00+00:00"
        "; disposition: seen-action-pending")])
    state, words, at = assess(task, NOW)
    assert state == "acknowledged" and at is not None
    assert words == "Late acknowledgement by Dr Me. Seen, action pending"


def test_reads_the_note_the_ledger_writer_actually_writes(monkeypatch):
    """The notes above are written by hand. This one comes from complete_ack_task itself, with
    every clause it can add, so a change to the writer's wording fails here instead of quietly
    leaving an answered result counted as waiting."""
    from radagent_common.comms_ledger import CommsLedgerClient

    client = CommsLedgerClient(base_url="http://ledger.invalid/fhir")
    escalated = _task("t-late", status=TaskStatus.FAILED, due_in=-90)

    async def get_task(_task_id):
        return escalated

    async def put(_path, body):
        return body

    monkeypatch.setattr(client, "get_task", get_task)
    monkeypatch.setattr(client, "_put", put)
    written = asyncio.run(client.complete_ack_task(
        "t-late", acknowledged_by="Dr Cover (5b2c7a90-0000-4000-8000-000000000002)",
        at_iso=NOW.isoformat(), on_behalf_of="Dr Me (5b2c7a90-0000-4000-8000-000000000001)",
        late_deadline_iso="2026-11-28T10:00:00+00:00", disposition="patient-contacted"))
    state, words, at = assess(written, NOW)
    assert written.status == TaskStatus.FAILED and state == "acknowledged" and at == NOW
    assert words == ("Late acknowledgement by Dr Cover (on behalf of Dr Me). "
                     + _DISPOSITIONS["patient-contacted"])


@pytest.mark.parametrize("due_in, words", [(47, "Due in 47 min"), (125, "Due in 2 h 5 min"),
                                           (-12, "Overdue by 12 min")])
def test_time_left_and_overdue_wording(due_in, words):
    task = _task("t", due_in=due_in)
    shifted = NOW + timedelta(seconds=20)          # the clock moved on a little since _task()
    assert assess(task, shifted)[1] == words


def test_each_row_opens_its_own_signed_ack_page(rig):
    client, _, _, _ = rig([_task("t-mine-1"), _task("t-mine-2", comm="comm-2", patient="pat-2")])
    page = _signed_in(client).get("/inbox").text
    links = re.findall(r'href="(ack/[^"]+)"', page)
    assert len(links) == 2
    for link in links:
        parsed = urlparse(link.replace("&amp;", "&"))
        task_id = parsed.path.rsplit("/", 1)[-1]
        assert verify_ack_task(task_id, parse_qs(parsed.query)["sig"][0], _SECRET)


def test_with_the_ack_surface_off_rows_show_and_no_link_is_minted(rig):
    client, _, _, _ = rig([_task("t-mine-1")], secret=None)
    page = _signed_in(client).get("/inbox").text
    assert len(_rows(page)) == 1 and "ack/" not in page and "not configured" in page


def test_failed_reads_cost_the_labels_never_the_list(rig):
    client, _, _, _ = rig([_task("t-mine-1")], records=FakeRecords(fail=True), fail_comms=True)
    page = _signed_in(client).get("/inbox")
    assert page.status_code == 200 and len(_rows(page.text)) == 1
    assert "Patient record not available to you" in page.text and "Critical result" in page.text


# A sample in the format agents/communications/composer.py asks the model for (#241).
_COMPOSED = (
    "**Critical Results Communication Protocol**\n\n"
    "**Finding:** A pneumothorax is present and needs urgent clinical review.\n"
    "**ACR Category:** Cat1 \u2014 an immediately life-threatening finding.\n\n"
    "**Action plan:**\n"
    "- The ordering physician has been notified via pager and EHR inbox.\n"
    "- Acknowledge within 60 minutes; an unacknowledged result escalates to the on-call\n"
    "  provider on a shorter window.")


def test_a_composed_notification_shows_as_its_label_in_the_finding_column(rig, monkeypatch):
    """#241. With the composer on, the Communication's message is a whole notification in
    markdown, and the row showed it as the finding. The label is kept beside it (#199)."""
    monkeypatch.setitem(_COMMS, "comm-1", Communication(
        id="comm-1", about=[Reference(reference="ServiceRequest/order-1")],
        sent=NOW - timedelta(minutes=20),
        payload=[CommunicationPayload(contentString=_COMPOSED)],
        extension=[Extension(url=FINDING_LABEL_URL, valueString="Large left pneumothorax")]))
    monkeypatch.setitem(_COMMS, "comm-2", Communication(
        id="comm-2", about=[Reference(reference="ServiceRequest/order-2")],
        sent=NOW - timedelta(hours=3),
        payload=[CommunicationPayload(contentString="[ESCALATED] Aortic dissection")],
        extension=[Extension(url=FINDING_LABEL_URL, valueString="Aortic dissection")]))
    client, _, _, _ = rig([_task("t-mine-1"), _task("t-mine-2", comm="comm-2", patient="pat-2")])
    page = _signed_in(client).get("/inbox").text
    assert len(_rows(page)) == 2
    assert "<td>Large left pneumothorax</td>" in page
    # An escalation keeps its mark.
    assert "<td>[ESCALATED] Aortic dissection</td>" in page
    assert "**" not in page and "Critical Results Communication Protocol" not in page


def test_report_text_is_escaped(rig, monkeypatch):
    monkeypatch.setitem(_COMMS, "comm-1", Communication(
        id="comm-1", payload=[CommunicationPayload(contentString="<script>alert(1)</script>")]))
    client, _, _, _ = rig([_task("t-mine-1")])
    page = _signed_in(client).get("/inbox").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page


# --- rule 4 and the headers -----------------------------------------------------------------

def test_the_inbox_changes_nothing_and_is_never_cached_or_framed(rig):
    client, ledger, _, _ = rig([_task("t-mine-1"), _task("t-esc", status=TaskStatus.FAILED,
                                                         due_in=-5)])
    _signed_in(client)
    for path in ("/inbox", "/inbox/summary"):
        response = client.get(path)
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-frame-options"] == "DENY"
    assert ledger.writes == []
    assert client.post("/inbox").status_code == 405


def test_the_summary_carries_counts_only(rig):
    client, _, _, _ = rig([_task("t-mine-1")])
    body = _signed_in(client).get("/inbox/summary").text
    assert set(_signed_in(client).get("/inbox/summary").json()) == {
        "unacknowledged", "escalated", "held"}
    assert "Ana" not in body and "pneumothorax" not in body.lower()


# --- the front door ---------------------------------------------------------------------------

_CADDYFILE = pathlib.Path(__file__).resolve().parents[3] / "docker" / "caddy" / "Caddyfile"


def test_the_inbox_is_served_under_the_openmrs_session_cookie_path():
    caddy = "\n".join(line.split("#", 1)[0] for line in _CADDYFILE.read_text().splitlines())
    # Exactly the list and its counts: the front door passes on only what the app serves.
    assert re.search(r"^\s*@inbox path /openmrs/inbox /openmrs/inbox/summary\s*$", caddy, re.M)
    block = re.search(r"handle @inbox \{(.*?)\}", caddy, re.S)
    assert block and "uri strip_prefix /openmrs" in block.group(1)
    assert "reverse_proxy worklist-api:8107" in block.group(1)
    # Before the catch-all, or OpenMRS answers /openmrs/inbox itself.
    assert caddy.index("handle @inbox") < caddy.index("handle /openmrs/* {")
