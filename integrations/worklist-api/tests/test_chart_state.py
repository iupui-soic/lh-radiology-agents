"""The state of the critical results in one patient's chart (#156): GET /critical-results/state.

TestClient + injected fakes, like test_inbox.py. The fake ledger hands back any Task it holds,
whichever patient the Task is for, so these tests prove the route's own checks rather than trusting
the store.
"""
from __future__ import annotations

import asyncio
import pathlib
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from radagent_common.comms_ledger import ACK_TASK_CODE, TASK_TYPE_SYSTEM, CommsLedgerClient
from radagent_common.fhir_models import (
    CodeableConcept,
    Coding,
    Period,
    Reference,
    Task,
    TaskRestriction,
    TaskStatus,
)

from ack import _DISPOSITIONS, Caller, Proof
from inbox import RecordReader
from main import create_app

PATIENT = "9d41e0c6-0000-4000-8000-0000000000a1"
OTHER_PATIENT = "9d41e0c6-0000-4000-8000-0000000000a2"
NOW = datetime.now(timezone.utc)


def _task(task_id: str, *, patient: str = PATIENT, status: TaskStatus = TaskStatus.REQUESTED,
          due_in: int = 30, ack_type: bool = True) -> Task:
    return Task(
        id=task_id, status=status,
        code=CodeableConcept(coding=[Coding(system=TASK_TYPE_SYSTEM,
                                            code=ACK_TASK_CODE if ack_type else "something-else")]),
        focus=Reference(reference="Communication/comm-1"),
        for_=Reference(reference=f"Patient/{patient}"),
        authoredOn=NOW - timedelta(minutes=20),
        owner=Reference(reference="Practitioner/prov-referrer"),
        restriction=TaskRestriction(repetitions=1, period=Period(
            start=NOW - timedelta(minutes=20), end=NOW + timedelta(minutes=due_in))),
        note=[])


class FakeLedger:
    """Answers any Task id it holds, whichever patient the Task is for: rule 2 is the route's."""

    def __init__(self, tasks: list[Task], broken: tuple[str, ...] = ()):
        self.tasks = {t.id: t for t in tasks}
        self.broken = set(broken)
        self.reads: list[str] = []
        self.writes: list[str] = []

    async def get_task(self, task_id: str) -> Task:
        self.reads.append(task_id)
        if task_id in self.broken:
            raise RuntimeError("ledger down")
        return self.tasks[task_id]          # an unknown id fails like a missing resource

    async def complete_ack_task(self, *args, **kwargs):
        self.writes.append("complete_ack_task")

    async def update_task_status(self, *args, **kwargs):
        self.writes.append("update_task_status")


class FakeIdentity:
    async def whoami_session(self, jsessionid: str):
        return (Caller("Dr Chart Reader (5b2c7a90-0000-4000-8000-000000000003)", "prov-reader")
                if jsessionid == "sess-live" else None)

    async def whoami(self, username: str, password: str):
        raise AssertionError("the chart state must never fall back to Basic credentials")


class FakeRecords:
    """`named`: the Task ids the patient's notification entries name; None when OpenMRS gives no
    answer for them."""

    def __init__(self, readable: tuple[str, ...] = (PATIENT,), named=()):
        self.readable = {p.lower() for p in readable}
        self.named = None if named is None else set(named)
        self.checks: list = []
        self.notification_reads: list = []

    async def can_read_patient(self, patient_uuid: str, proof) -> bool:
        self.checks.append((patient_uuid, proof))
        return patient_uuid.lower() in self.readable

    async def notification_task_ids(self, patient_uuid: str, proof):
        self.notification_reads.append((patient_uuid, proof))
        return self.named


class _NullStore:
    def size(self) -> int:
        return 0

    def all(self) -> dict:
        return {}


_EVERY_TASK = object()


@pytest.fixture()
def rig():
    def build(tasks: list[Task], *, readable: tuple[str, ...] = (PATIENT,),
              broken: tuple[str, ...] = (), named=_EVERY_TASK):
        ledger = FakeLedger(tasks, broken)
        # By default the chart's entries name every Task the ledger holds, so the tests below that
        # are about other rules are not decided by this one.
        if named is _EVERY_TASK:
            named = [t.id for t in tasks] + list(broken)
        records = FakeRecords(readable, named)
        client = TestClient(create_app(
            orthanc=object(), assignment=object(), store=_NullStore(),
            ledger=ledger, identity=FakeIdentity(), records=records))
        return client, ledger, records
    return build


def _signed_in(client: TestClient) -> TestClient:
    client.cookies.set("JSESSIONID", "sess-live")
    return client


def _ask(client: TestClient, *task_ids: str, patient: str = PATIENT):
    return client.get("/critical-results/state",
                      params=[("patient", patient)] + [("task", t) for t in task_ids])


# --- rule 1: the session -----------------------------------------------------------------------

def test_without_a_session_it_is_401_with_no_login_box_and_reads_nothing(rig):
    client, ledger, records = rig([_task("t-1")])
    r = _ask(client, "t-1")
    assert r.status_code == 401
    assert "www-authenticate" not in {k.lower() for k in r.headers}
    assert ledger.reads == [] and records.checks == []


def test_a_session_openmrs_does_not_know_is_401(rig):
    client, ledger, records = rig([_task("t-1")])
    client.cookies.set("JSESSIONID", "sess-dead")
    assert _ask(client, "t-1").status_code == 401
    assert ledger.reads == [] and records.checks == []



def test_without_a_session_even_a_malformed_request_is_401(rig):
    client, _, _ = rig([_task("t-1")])
    assert client.get("/critical-results/state", params=[("task", "../x")]).status_code == 401

# --- rule 2: only a chart the caller can open --------------------------------------------------

def test_a_chart_the_caller_cannot_open_is_404_and_no_task_is_read(rig):
    client, ledger, _ = rig([_task("t-1")], readable=())
    r = _ask(_signed_in(client), "t-1")
    assert r.status_code == 404 and r.json() == {"error": "patient not available"}
    assert ledger.reads == []


def test_the_chart_is_checked_with_the_callers_own_session(rig):
    client, _, records = rig([_task("t-1")])
    _ask(_signed_in(client), "t-1")
    (patient, proof), = records.checks
    assert patient == PATIENT
    assert proof.cookies == {"JSESSIONID": "sess-live"} and proof.auth is None


def test_a_task_of_another_patient_or_of_another_kind_is_left_out(rig):
    client, _, _ = rig([_task("t-mine"), _task("t-theirs", patient=OTHER_PATIENT),
                        _task("t-other-kind", ack_type=False)])
    body = _ask(_signed_in(client), "t-mine", "t-theirs", "t-other-kind").json()
    assert set(body["tasks"]) == {"t-mine"}
    assert body["unacknowledged"] == 1



@pytest.mark.parametrize("answer, readable", [
    ({"uuid": PATIENT}, True),
    ({"uuid": PATIENT.upper()}, True),
    ({"uuid": OTHER_PATIENT}, False),
    ({}, False),
    (None, False),                              # OpenMRS refused, or could not be reached
], ids=["same patient", "same patient, upper case", "another patient", "no uuid", "refused"])
def test_the_real_check_passes_only_when_openmrs_hands_back_that_patient(monkeypatch, answer, readable):
    reader = RecordReader(base_url="http://openmrs.invalid/ws/rest/v1")
    asked = []

    async def get(path, rep, proof):
        asked.append((path, rep, proof))
        return answer

    monkeypatch.setattr(reader, "_get", get)
    proof = Proof(cookies={"JSESSIONID": "sess-live"})
    assert asyncio.run(reader.can_read_patient(PATIENT, proof)) is readable
    assert asked == [(f"patient/{PATIENT}", "custom:(uuid)", proof)]


def test_the_real_check_asks_nothing_for_an_empty_patient(monkeypatch):
    reader = RecordReader(base_url="http://openmrs.invalid/ws/rest/v1")

    async def get(*_args):
        raise AssertionError("asked OpenMRS about no patient")

    monkeypatch.setattr(reader, "_get", get)
    assert asyncio.run(reader.can_read_patient("", Proof(cookies={}))) is False


def test_the_real_check_passes_for_a_patient_asked_about_in_capitals(monkeypatch):
    reader = RecordReader(base_url="http://openmrs.invalid/ws/rest/v1")

    async def get(path, rep, proof):
        return {"uuid": PATIENT}

    monkeypatch.setattr(reader, "_get", get)
    assert asyncio.run(reader.can_read_patient(PATIENT.upper(), Proof(cookies={}))) is True

# --- rule 2: only the Tasks the chart's own notifications name (#156 review) -------------------

def test_only_the_tasks_the_charts_notifications_name_are_answered(rig):
    """Ledger ids are sequential numbers. A caller who may open the patient but not read its
    observations could otherwise try ids and learn of results the box would not show them."""
    client, ledger, _ = rig([_task("t-named"), _task("t-guessed")], named=("t-named",))
    body = _ask(_signed_in(client), "t-named", "t-guessed").json()
    assert set(body["tasks"]) == {"t-named"} and body["unacknowledged"] == 1
    assert ledger.reads == ["t-named"]                  # the guessed id is never looked up


def test_when_the_charts_notifications_cannot_be_read_nothing_is_answered(rig):
    client, ledger, _ = rig([_task("t-1")], named=None)
    r = _ask(_signed_in(client), "t-1")
    assert r.status_code == 200 and r.json() == {"tasks": {}, "unacknowledged": 0}
    assert ledger.reads == []


def test_the_notifications_are_read_with_the_callers_own_session_after_the_chart_check(rig):
    client, _, records = rig([_task("t-1")])
    _ask(_signed_in(client), "t-1")
    (patient, proof), = records.notification_reads
    assert patient == PATIENT
    assert proof.cookies == {"JSESSIONID": "sess-live"} and proof.auth is None


def test_a_chart_the_caller_cannot_open_has_no_notifications_read(rig):
    client, _, records = rig([_task("t-1")], readable=())
    _ask(_signed_in(client), "t-1")
    assert records.notification_reads == []


_ENTRY = "Pneumothorax (critical) | accession ACC-1 | ack task {} | ack link: https://ehr.invalid/ack/{}"


def test_the_real_reader_takes_the_task_ids_the_entries_name(monkeypatch):
    from radagent_common.fhir_client import _critical_notification_concept
    reader = RecordReader(base_url="http://openmrs.invalid/ws/rest/v1")
    asked = []

    async def get(path, rep, proof, params=None):
        asked.append((path, rep, proof, params))
        return {"results": [
            {"value": _ENTRY.format("15", "15")},
            {"value": "Effusion | ack task 16"},
            {"value": "ack task 99 | the first segment is the finding, never a Task"},
            {"value": "Edema | accession ACC-3"},          # no Task named
            {"value": "Edema | see ack task 17 in the other entry"},   # not at a segment's start
            {"value": None}, "not an object",
        ]}

    monkeypatch.setattr(reader, "_get", get)
    proof = Proof(cookies={"JSESSIONID": "sess-live"})
    assert asyncio.run(reader.notification_task_ids(PATIENT, proof)) == {"15", "16"}
    # The box's own query (patient and concept), so the ids are those of the entries it lists.
    assert asked == [("obs", "custom:(value)", proof, {
        "patient": PATIENT, "concept": _critical_notification_concept()})]


@pytest.mark.parametrize("answer", [None, ["not", "an", "object"]], ids=["refused", "not an object"])
def test_the_real_reader_gives_none_when_openmrs_gives_no_answer(monkeypatch, answer):
    reader = RecordReader(base_url="http://openmrs.invalid/ws/rest/v1")

    async def get(*_args, **_kwargs):
        return answer

    monkeypatch.setattr(reader, "_get", get)
    assert asyncio.run(reader.notification_task_ids(PATIENT, Proof(cookies={}))) is None


def test_the_real_reader_asks_nothing_for_an_empty_patient(monkeypatch):
    reader = RecordReader(base_url="http://openmrs.invalid/ws/rest/v1")

    async def get(*_args, **_kwargs):
        raise AssertionError("asked OpenMRS about no patient")

    monkeypatch.setattr(reader, "_get", get)
    assert asyncio.run(reader.notification_task_ids("", Proof(cookies={}))) is None


def test_the_real_reader_takes_the_task_id_from_what_the_real_writer_puts_in_the_chart(monkeypatch):
    """The writer (radagent_common.fhir_client) and the reader each spell "ack task" themselves,
    so a change to one alone must fail here, not leave every chart without a state."""
    from radagent_common.fhir_client import Fhir2Client
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    monkeypatch.setenv("CRITCOM_ACK_BASE_URL", "https://ehr.invalid/openmrs")
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", "test-secret")
    writer = Fhir2Client(base_url="http://localhost:8080/openmrs/ws/fhir2/R4")
    written = []

    async def no_entry_yet(path, params=None):
        return {"entry": []}

    async def post(path, resource):
        written.append(resource["valueString"])
        return {"id": "obs-1"}

    monkeypatch.setattr(writer, "_get", no_entry_yet)
    monkeypatch.setattr(writer, "_post", post)
    asyncio.run(writer.write_critical_result_notification(
        patient_ref=f"Patient/{PATIENT}", finding="Pneumothorax (critical)", accession="ACC-1",
        ack_task_id="31", sent_iso="2026-12-08T12:00:00Z"))
    reader = RecordReader(base_url="http://openmrs.invalid/ws/rest/v1")

    async def get(path, rep, proof, params=None):
        return {"results": [{"value": value} for value in written]}

    monkeypatch.setattr(reader, "_get", get)
    assert len(written) == 1 and "ack link: " in written[0]
    assert asyncio.run(reader.notification_task_ids(PATIENT, Proof(cookies={}))) == {"31"}


# --- the states ----------------------------------------------------------------------------------

def test_an_open_result_gives_its_deadline_and_the_inbox_words(rig):
    task = _task("t-open", due_in=47)
    client, _, _ = rig([task])
    body = _ask(_signed_in(client), "t-open").json()
    entry = body["tasks"]["t-open"]
    assert set(entry) == {"state", "status", "deadline", "acknowledgedAt"}   # rule 3: nothing else
    assert entry["state"] == "open" and entry["acknowledgedAt"] is None
    assert entry["status"].startswith("Due in 4")             # 47 min, less the time the test took
    assert datetime.fromisoformat(entry["deadline"]) == task.restriction.period.end
    assert body["unacknowledged"] == 1


def test_an_acknowledged_result_says_who_when_and_what_was_done(rig, monkeypatch):
    """The note comes from comms_ledger.complete_ack_task itself, not written by hand, so a change
    to the writer's wording fails here instead of leaving an answered result shown as waiting."""
    writer = CommsLedgerClient(base_url="http://ledger.invalid/fhir")
    waiting = _task("t-acked")

    async def get_task(_task_id):
        return waiting

    async def put(_path, body):
        return body

    monkeypatch.setattr(writer, "get_task", get_task)
    monkeypatch.setattr(writer, "_put", put)
    acked_at = NOW - timedelta(minutes=5)
    written = asyncio.run(writer.complete_ack_task(
        "t-acked", acknowledged_by="Dr Cover (5b2c7a90-0000-4000-8000-000000000004)",
        at_iso=acked_at.isoformat(), disposition="patient-contacted"))

    client, _, _ = rig([written])
    body = _ask(_signed_in(client), "t-acked").json()
    entry = body["tasks"]["t-acked"]
    assert entry["state"] == "acknowledged"
    assert entry["status"] == "Acknowledged by Dr Cover. " + _DISPOSITIONS["patient-contacted"]
    assert datetime.fromisoformat(entry["acknowledgedAt"]) == acked_at
    assert body["unacknowledged"] == 0
    assert "5b2c7a90" not in str(body)                       # the user uuid stays out


def test_an_escalated_result_still_counts_as_waiting(rig):
    client, _, _ = rig([_task("t-esc", status=TaskStatus.FAILED, due_in=-90)])
    body = _ask(_signed_in(client), "t-esc").json()
    assert body["tasks"]["t-esc"]["state"] == "escalated"
    assert body["tasks"]["t-esc"]["status"].startswith("Not acknowledged in time (overdue by ")
    assert "paged" not in body["tasks"]["t-esc"]["status"]
    assert body["unacknowledged"] == 1


def test_a_task_the_ledger_cannot_give_is_left_out_and_the_rest_answered(rig):
    client, _, _ = rig([_task("t-ok")], broken=("t-down",), named=("t-ok", "t-down", "t-unknown"))
    body = _ask(_signed_in(client), "t-ok", "t-down", "t-unknown").json()
    assert set(body["tasks"]) == {"t-ok"}


def test_a_task_the_ledger_cannot_give_is_not_counted_either(rig):
    """Documented in chart_state.py: with one of two waiting Tasks unreadable, the count is 1."""
    client, _, _ = rig([_task("t-ok")], broken=("t-down",))
    assert _ask(_signed_in(client), "t-ok", "t-down").json()["unacknowledged"] == 1


# --- the request ---------------------------------------------------------------------------------

@pytest.mark.parametrize("params", [
    [("patient", PATIENT)],
    [("task", "t-1")],
    [("patient", "../patient"), ("task", "t-1")],
    [("patient", PATIENT), ("task", "../Communication/c-1")],
    [("patient", PATIENT), ("task", "t.1")],
    [("patient", PATIENT), ("task", "")],
    [("patient", PATIENT)] + [("task", f"t-{i}") for i in range(101)],
    [("patient", "p" * 65), ("task", "t-1")],
    [("patient", PATIENT), ("task", "t" * 65)],
], ids=["no task", "no patient", "patient path", "task path", "task dot", "empty task", "101 tasks",
        "patient over 64", "task over 64"])
def test_ids_that_could_leave_their_path_or_too_many_are_refused_before_anything_is_read(rig, params):
    client, ledger, records = rig([_task("t-1")])
    assert _signed_in(client).get("/critical-results/state", params=params).status_code == 400
    assert ledger.reads == [] and records.checks == []


def test_exactly_the_most_task_ids_the_box_sends_are_accepted(rig):
    ids = [f"t-{i}" for i in range(100)]
    client, ledger, _ = rig([_task(t) for t in ids])
    r = _ask(_signed_in(client), *ids)
    assert r.status_code == 200 and len(r.json()["tasks"]) == 100
    assert sorted(ledger.reads) == sorted(ids)


def test_the_limit_counts_task_ids_once_each(rig):
    client, ledger, _ = rig([_task("t-1")])
    assert _ask(_signed_in(client), *["t-1"] * 101).status_code == 200
    assert ledger.reads == ["t-1"]


def test_a_task_for_the_patient_written_in_capitals_is_still_answered(rig):
    client, _, _ = rig([_task("t-1", patient=PATIENT.upper())])
    assert set(_ask(_signed_in(client), "t-1").json()["tasks"]) == {"t-1"}


def test_a_patient_asked_about_in_capitals_is_still_answered(rig):
    client, _, _ = rig([_task("t-1")])
    assert set(_ask(_signed_in(client), "t-1", patient=PATIENT.upper()).json()["tasks"]) == {"t-1"}


def test_a_repeated_task_id_is_read_once(rig):
    client, ledger, _ = rig([_task("t-1")])
    _ask(_signed_in(client), "t-1", "t-1", "t-1")
    assert ledger.reads == ["t-1"]


def test_it_changes_nothing_and_is_never_cached(rig):
    client, ledger, _ = rig([_task("t-1")])
    _signed_in(client)
    assert client.post("/critical-results/state",
                       params=[("patient", PATIENT), ("task", "t-1")]).status_code == 405
    r = _ask(client, "t-1")
    assert r.headers["cache-control"] == "no-store"
    assert ledger.writes == []


# --- the front door ------------------------------------------------------------------------------

_CADDYFILE = pathlib.Path(__file__).resolve().parents[3] / "docker" / "caddy" / "Caddyfile"


def test_the_route_is_served_under_the_openmrs_session_cookie_path():
    caddy = "\n".join(line.split("#", 1)[0] for line in _CADDYFILE.read_text().splitlines())
    # Exactly that one path: the front door passes on only what the app serves.
    assert re.search(r"^\s*@chart_state path /openmrs/critical-results/state\s*$", caddy, re.M)
    block = re.search(r"handle @chart_state \{(.*?)\}", caddy, re.S)
    assert block and "uri strip_prefix /openmrs" in block.group(1)
    assert "reverse_proxy worklist-api:8107" in block.group(1)
    # Before the catch-all, or OpenMRS answers /openmrs/critical-results/state itself.
    assert caddy.index("handle @chart_state") < caddy.index("handle /openmrs/* {")
