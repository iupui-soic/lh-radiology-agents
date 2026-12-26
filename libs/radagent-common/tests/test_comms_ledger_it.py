"""#52: the comms ledger against a LIVE FHIR server. The one part of CritCom mocks cannot verify.

test_comms_ledger.py mocks the transport, so it asserts what we SEND. It passes even when the
server rejects every write -- which is exactly what happened: HAPI enforces referential integrity,
and the ledger deliberately holds references to resources that live in fhir2 and are absent here
(Communication.subject / Task.for -> Patient/*, basedOn / about -> ServiceRequest/*). Every write
came back HTTP 400 (HAPI-1094), and with integrity merely disabled the references were not INDEXED,
so the audit searches returned 0 rows -- an audit trail that silently does not exist. The compose
fix is `hapi.fhir.auto_create_placeholder_reference_targets`; these tests are what stop it
regressing, in the compose config, the search params, or the reference shapes.

The assertions deliberately overlap the mocked suite, because the failures they catch are all
server-side -- a 400 on write, or a search that silently returns nothing -- and a mock can express
neither. Verified by re-introducing the bug: with the placeholder setting off, five of these fail.

Runs only against a live ledger (the `comms-ledger-it` CI job, or locally):

    docker compose up -d comms-ledger
    cd libs/radagent-common
    COMMS_LEDGER_BASE_URL=http://localhost:8108/fhir python -m pytest tests/test_comms_ledger_it.py

Async is driven with asyncio.run, matching test_comms_ledger.py: the lib's test lanes install
pytest WITHOUT pytest-asyncio, so a coroutine test would not run there.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from urllib.parse import urlencode
from datetime import datetime, timedelta, timezone

import pytest

from radagent_common.comms_ledger import (
    ACK_TASK_CODE,
    ON_CALL_CODE,
    TASK_TYPE_SYSTEM,
    CommsLedgerClient,
    LedgerConflict,
    ack_disposition,
)
from radagent_common.fhir_models import (
    CodeableConcept,
    Coding,
    Communication,
    CommunicationPayload,
    CommunicationStatus,
    Extension,
    Identifier,
    Period,
    Reference,
    Task,
    TaskRestriction,
    TaskStatus,
)

_BASE_URL = os.environ.get("COMMS_LEDGER_BASE_URL")

live = pytest.mark.skipif(
    not _BASE_URL,
    reason="no live ledger; set COMMS_LEDGER_BASE_URL (docker compose up -d comms-ledger)",
)

SPECIALTY = "RAD"


def test_this_lane_is_not_silently_skipping():
    """A skipped integration suite is a green CI job that guards nothing -- the same failure mode as
    the mocked tests it exists to backstop. In GitLab, a missing base URL is a hard error, not a
    skip; locally it stays a skip so the lib's suite still runs without Docker."""
    if os.environ.get("GITLAB_CI") == "true":
        assert _BASE_URL, (
            "COMMS_LEDGER_BASE_URL is unset in CI: the ledger integration lane skipped every test "
            "and the job would have gone green while guarding nothing"
        )


@pytest.fixture
def ledger() -> CommsLedgerClient:
    return CommsLedgerClient(base_url=_BASE_URL)


@pytest.fixture
def case() -> dict:
    """One synthetic case. The Patient / ServiceRequest ids are CROSS-STORE on purpose: they name
    resources that live in fhir2 and are absent from the ledger. Fresh ids per test, so a search
    asserting "exactly one row" cannot be satisfied by a previous run's rows."""
    tag = uuid.uuid4().hex[:12]
    return {
        "patient": f"Patient/p-{tag}",
        "order": f"ServiceRequest/sr-{tag}",
        "practitioner": f"pr-{tag}",
        "role": f"role-{tag}",
    }


def _communication(case: dict) -> Communication:
    return Communication(
        status=CommunicationStatus.IN_PROGRESS,
        subject=Reference(reference=case["patient"]),        # -> fhir2, absent here
        basedOn=[Reference(reference=case["order"])],        # -> fhir2, absent here (search key)
        about=[Reference(reference=case["order"])],
        recipient=[Reference(reference=f"Practitioner/{case['practitioner']}")],
        sent=datetime.now(timezone.utc),
        payload=[CommunicationPayload(contentString="Cat1: tension pneumothorax, right")],
    )


def _task(case: dict, communication_id: str) -> Task:
    """The open loop: who must ack, and by when. The deadline lives in restriction.period.end."""
    return Task(
        status=TaskStatus.REQUESTED,
        focus=Reference(reference=f"Communication/{communication_id}"),
        for_=Reference(reference=case["patient"]),           # serializes as `for` (alias)
        owner=Reference(reference=f"Practitioner/{case['practitioner']}"),
        authoredOn=datetime.now(timezone.utc),
        restriction=TaskRestriction(
            period=Period(end=datetime.now(timezone.utc) + timedelta(minutes=60))
        ),
    )


def _open_loop(ledger: CommsLedgerClient, case: dict) -> tuple[Communication, Task]:
    """The pair every test starts from: we told someone, and they owe us an ack."""

    async def go():
        comm = await ledger.create_communication(_communication(case))
        task = await ledger.create_task(_task(case, comm.id))
        return comm, task

    return asyncio.run(go())


# --- 1. the writes that used to 400 --------------------------------------------------


@live
def test_cross_store_references_write_instead_of_400(ledger, case):
    """HAPI-1094: "Resource Patient/... not found". Without the placeholder-target setting the
    ledger cannot record a single notification, because every reference it holds points into fhir2.
    """
    comm, task = _open_loop(ledger, case)
    assert comm.id, "the ledger did not assign an id to the Communication"
    assert task.id, "the ledger did not assign an id to the Task"


# --- 2. Task.for is an alias, and aliases are where round-trips break -----------------


@live
def test_task_for_round_trips_as_the_patient(ledger, case):
    """`for` is a Python keyword, so the model calls it `for_` with alias="for". If the alias were
    dropped on dump, the Task would post `for_`, HAPI would ignore the unknown element, and the Task
    would come back attached to no patient at all -- an ack loop nobody can trace to a case."""
    _, created = _open_loop(ledger, case)

    fetched = asyncio.run(ledger.get_task(created.id))
    assert fetched.for_ is not None, "Task.for did not round-trip (alias dropped on write?)"
    assert fetched.for_.reference == case["patient"]


# --- 3. read-modify-write: the ack must not destroy the loop it closes ----------------


@live
def test_update_task_status_preserves_focus_owner_and_the_ack_deadline(ledger, case):
    """FHIR PUT REPLACES the resource. A blind status-only PUT would drop focus / owner /
    restriction -- closing the loop by deleting it. update_task_status read-modify-writes; prove it
    on a real server, where those fields would actually be lost."""
    comm, created = _open_loop(ledger, case)
    deadline = created.restriction.period.end

    updated = asyncio.run(ledger.update_task_status(created.id, TaskStatus.COMPLETED))
    assert updated.status == TaskStatus.COMPLETED

    after = asyncio.run(ledger.get_task(created.id))
    assert after.status == TaskStatus.COMPLETED
    assert after.focus.reference == f"Communication/{comm.id}", "focus lost on status update"
    assert after.owner.reference == f"Practitioner/{case['practitioner']}", "owner lost"
    assert after.for_.reference == case["patient"], "for lost"
    assert after.restriction and after.restriction.period, "the ack deadline was dropped"
    assert after.restriction.period.end == deadline, "the ack deadline changed"


@live
def test_the_ack_disposition_round_trips_on_a_real_ledger(ledger, case):
    """#139: the ack page's answer rides on the Task.note entry that names who acknowledged. The
    mocked tests prove the text we build; this proves a real HAPI keeps the note (an Annotation
    with text + time) through the read-modify-write PUT, and that the loop closes as before."""
    _, created = _open_loop(ledger, case)
    at = datetime.now(timezone.utc).isoformat()

    asyncio.run(ledger.complete_ack_task(
        created.id, acknowledged_by=f"Practitioner/{case['practitioner']}", at_iso=at,
        disposition="patient-contacted"))

    after = asyncio.run(ledger.get_task(created.id))
    assert after.status == TaskStatus.COMPLETED
    texts = [n.get("text") if isinstance(n, dict) else getattr(n, "text", None) for n in after.note]
    assert any(t and "acknowledged by" in t and t.endswith("; disposition: patient-contacted")
               for t in texts), texts
    assert ack_disposition(after) == "patient-contacted"      # what comms.checkAck returns
    assert after.restriction.period.end == created.restriction.period.end, "deadline changed"


@live
def test_the_escalation_outcome_survives_a_late_ack(ledger, case):
    """#204: the server keeps the record the escalation writes on the Task it failed, and a late
    ack's read-modify-write carries it through with the Task still FAILED."""
    _, created = _open_loop(ledger, case)

    async def go():
        await ledger.update_task_status(created.id, TaskStatus.FAILED)
        await ledger.record_escalation_outcome(created.id, "nobody-paged")
        await ledger.complete_ack_task(created.id, acknowledged_by="Dr A",
                                       at_iso=datetime.now(timezone.utc).isoformat(),
                                       late_deadline_iso="2026-12-16T00:00:00+00:00")
        return await ledger.get_task(created.id)

    after = asyncio.run(go())
    assert after.status is TaskStatus.FAILED
    assert [(e.url, e.valueCode) for e in after.extension] == [
        ("http://critcom/escalation-outcome", "nobody-paged")]
    assert [n["text"] for n in after.note] == [
        "late acknowledgement by Dr A; deadline was 2026-12-16T00:00:00+00:00"]


# --- 4. the searches that silently returned nothing -----------------------------------


@live
def test_search_by_based_on_and_focus_find_the_rows(ledger, case):
    """THE regression this lane exists for. With referential integrity merely disabled, HAPI accepts
    the write but does not index a reference whose target is absent -- so the searches return 0 rows
    and the audit trail is silently empty. Nothing about the write itself looks wrong."""
    comm, _ = _open_loop(ledger, case)

    by_order = asyncio.run(ledger.search_communications(case["order"]))
    assert [c.id for c in by_order] == [comm.id], (
        "search by based-on found no Communication for the order: the cross-store reference was "
        "accepted but never indexed -- the audit trail that silently does not exist"
    )

    by_patient = asyncio.run(ledger.search_communications_by_patient(case["patient"]))
    assert [c.id for c in by_patient] == [comm.id], "the subject reference was never indexed"

    tasks = asyncio.run(ledger.search_tasks_for_communication(comm.id))
    assert len(tasks) == 1, "search by focus found no Task hanging off the Communication"
    assert tasks[0].focus.reference == f"Communication/{comm.id}"


@live
def test_a_search_reads_past_the_servers_first_page(ledger, case):
    """#200: HAPI answers a search a page at a time. More Communications on one order than a page
    holds must all come back, not the first page's worth."""
    async def go():
        for _ in range(25):
            await ledger.create_communication(_communication(case))
        return await ledger.search_communications(case["order"])

    assert len(asyncio.run(go())) == 25


@live
def test_the_on_call_search_reads_past_the_first_page(ledger, case):
    """#200: more on-call roles in one specialty than a page holds. The last one seeded must be
    found, through the server-side `role=on-call` filter and the next-page links. The roles are
    switched off afterwards, so a run against a dev ledger leaves nobody fake on call."""
    specialty = f"sp-{case['role']}"

    def role(i: int, active: bool) -> dict:
        return {"resourceType": "PractitionerRole", "id": f"{case['role']}-{i}", "active": active,
                "practitioner": {"reference": f"Practitioner/{case['practitioner']}-{i}"},
                "code": [{"coding": [{"system": "http://critcom/role", "code": ON_CALL_CODE}]}],
                "specialty": [{"coding": [{"code": specialty}]}]}

    async def go():
        try:
            for i in range(25):
                await ledger.upsert("PractitionerRole", f"{case['role']}-{i}", role(i, True))
            return await ledger.search_on_call_roles(specialty)
        finally:
            for i in range(25):
                await ledger.upsert("PractitionerRole", f"{case['role']}-{i}", role(i, False))

    found = [r.id for r in asyncio.run(go())]
    assert len(found) == 25 and f"{case['role']}-24" in found


# --- 5. the audit join ----------------------------------------------------------------


@live
def test_search_audit_joins_communications_and_their_tasks(ledger, case):
    """"Who did we tell about this order, and did they ack?" -- the question a safety review asks."""
    comm, task = _open_loop(ledger, case)

    audit = asyncio.run(ledger.search_audit(service_request_id=case["order"]))
    assert [c["id"] for c in audit["communications"]] == [comm.id]
    assert [t["id"] for t in audit["tasks"]] == [task.id]

    by_patient = asyncio.run(ledger.search_audit(patient_id=case["patient"]))
    assert [c["id"] for c in by_patient["communications"]] == [comm.id]


# --- 6. the on-call directory ---------------------------------------------------------


@live
def test_the_on_call_directory_resolves(ledger, case):
    """Seeded by PUT at known ids (upsert), then read back the way the agent reads it: who is on
    call right now, optionally narrowed to a specialty. An empty result here means CritCom has
    nobody to page -- and it escalates rather than erroring, so a broken directory is silent."""

    async def seed():
        await ledger.upsert("Practitioner", case["practitioner"], {
            "resourceType": "Practitioner",
            "id": case["practitioner"],
            "name": [{"family": "Rao", "given": ["Anita"]}],
            "telecom": [{"system": "pager", "value": "555-0101"}],
        })
        await ledger.upsert("PractitionerRole", case["role"], {
            "resourceType": "PractitionerRole",
            "id": case["role"],
            "active": True,
            "practitioner": {"reference": f"Practitioner/{case['practitioner']}"},
            # search_on_call_roles pushes `active`, `specialty` and `role=on-call` to the server
            # and checks the on-call CODE client-side as well. `role=on-call` names no system, so
            # it must match this system-less coding too (#200).
            "code": [{"coding": [{"code": ON_CALL_CODE}]}],
            "specialty": [{"coding": [{"code": SPECIALTY}]}],
        })

    asyncio.run(seed())

    roles = asyncio.run(ledger.search_practitioner_roles(case["practitioner"]))
    assert [r.id for r in roles] == [case["role"]], "the role did not index against its practitioner"

    on_call = asyncio.run(ledger.search_on_call_roles())
    assert case["role"] in [r.id for r in on_call], "the seeded role is not on call"

    narrowed = asyncio.run(ledger.search_on_call_roles(SPECIALTY))
    assert case["role"] in [r.id for r in narrowed], (
        f"specialty={SPECIALTY} narrowed the search to nothing: the server-side specialty filter "
        "does not match how the on-call directory is seeded"
    )


# --- #199: conditional writes, the escalation's marker and the label ---------------------

_MARKER = "http://critcom/escalation-of"


@live
def test_a_write_over_a_newer_version_is_refused_and_the_newer_one_stands(ledger, case):
    """If-Match only guards anything if the server keeps it: a write made at an old version
    must be refused, and the write that got there first must stand."""
    _, task = _open_loop(ledger, case)

    async def go():
        first = await ledger.get_task(task.id)
        second = await ledger.get_task(task.id)
        first.status = TaskStatus.COMPLETED
        await ledger.write_task(first)
        second.status = TaskStatus.FAILED
        with pytest.raises(LedgerConflict):
            await ledger.write_task(second)
        return await ledger.get_task(task.id)

    assert asyncio.run(go()).status is TaskStatus.COMPLETED


@live
def test_a_conditional_create_after_a_search_that_found_nothing(ledger, case):
    """A quick retry: the search ran before the first create, so HAPI can answer it again from its
    search cache as if nothing were there. The conditional create must still return the first."""
    value = f"task-{uuid.uuid4().hex[:12]}"
    query = urlencode({"identifier": f"{_MARKER}|{value}"})

    async def go():
        comm = _communication(case)
        comm.identifier = [Identifier(system=_MARKER, value=value)]
        assert await ledger.search_communications_by_identifier(_MARKER, value) == []
        c1 = await ledger.create_communication(comm, if_none_exist=query)
        await ledger.search_communications_by_identifier(_MARKER, value)
        c2 = await ledger.create_communication(comm, if_none_exist=query)
        return c1, c2

    c1, c2 = asyncio.run(go())
    assert c1.id and c2.id == c1.id


@live
def test_a_conditional_create_returns_the_first_resource(ledger, case):
    """The escalation's retry guard: a second create with the same identifier comes back as the
    first resource, and the identifier search finds exactly that one."""
    value = f"task-{uuid.uuid4().hex[:12]}"
    query = urlencode({"identifier": f"{_MARKER}|{value}"})
    marker = [Identifier(system=_MARKER, value=value)]

    async def go():
        comm = _communication(case)
        comm.identifier = marker
        c1 = await ledger.create_communication(comm, if_none_exist=query)
        c2 = await ledger.create_communication(comm, if_none_exist=query)
        task = _task(case, c1.id)
        task.identifier = marker
        t1 = await ledger.create_task(task, if_none_exist=query)
        t2 = await ledger.create_task(task, if_none_exist=query)
        return (c1, c2, await ledger.search_communications_by_identifier(_MARKER, value),
                t1, t2, await ledger.search_tasks_by_identifier(_MARKER, value))

    c1, c2, comms, t1, t2, tasks = asyncio.run(go())
    assert c1.id and c2.id == c1.id
    assert [c.id for c in comms] == [c1.id]
    assert t1.id and t2.id == t1.id
    assert [t.id for t in tasks] == [t1.id]


@live
def test_the_label_and_the_marker_survive_the_round_trip(ledger, case):
    """The label rides an extension and the marker an identifier. Both must come back from the
    server, and the Task's must survive the acknowledgement's read-modify-write."""
    async def go():
        comm = _communication(case)
        comm.extension = [Extension(url="http://critcom/finding-label",
                                    valueString="tension pneumothorax")]
        created = await ledger.create_communication(comm)
        task = _task(case, created.id)
        task.identifier = [Identifier(system=_MARKER, value="task-x")]
        task = await ledger.create_task(task)
        await ledger.complete_ack_task(task.id, acknowledged_by="Dr A",
                                       at_iso=datetime.now(timezone.utc).isoformat())
        return await ledger.get_communication(created.id), await ledger.get_task(task.id)

    comm, task = asyncio.run(go())
    assert [(e.url, e.valueString) for e in comm.extension] == [
        ("http://critcom/finding-label", "tension pneumothorax")]
    assert [(i.system, i.value) for i in task.identifier] == [(_MARKER, "task-x")]
    assert task.status is TaskStatus.COMPLETED


# --- every search runs against the data (#207) ----------------------------------------
# HAPI answers a search it ran in the last minute from that run's list of matches. Each test below
# runs the same search twice around a change, as the comms agent and the inbox do.


def _on_call_role(case: dict, specialty: str, active: bool) -> dict:
    return {"resourceType": "PractitionerRole", "id": case["role"], "active": active,
            "practitioner": {"reference": f"Practitioner/{case['practitioner']}"},
            "code": [{"coding": [{"system": "http://critcom/role", "code": ON_CALL_CODE}]}],
            "specialty": [{"coding": [{"code": specialty}]}]}


@live
def test_a_role_switched_on_after_a_search_that_found_nobody_is_found_by_the_next_search(ledger, case):
    """Without it, the role stayed unfound for about a minute: a critical result was reported as
    having nobody on call while someone was."""
    specialty = f"sp-{case['role']}"

    async def go():
        try:
            await ledger.upsert("PractitionerRole", case["role"], _on_call_role(case, specialty, False))
            before = await ledger.search_on_call_roles(specialty)
            await ledger.upsert("PractitionerRole", case["role"], _on_call_role(case, specialty, True))
            return before, await ledger.search_on_call_roles(specialty)
        finally:
            await ledger.upsert("PractitionerRole", case["role"], _on_call_role(case, specialty, False))

    before, after = asyncio.run(go())
    assert before == [] and [r.id for r in after] == [case["role"]]


@live
def test_a_role_switched_off_after_a_search_is_gone_from_the_next_search(ledger, case):
    """Without it, the switched-off role came back for about a minute, with `active: false` in its
    body, and a critical result could be paged to a radiologist no longer on call."""
    specialty = f"sp-{case['role']}"

    async def go():
        await ledger.upsert("PractitionerRole", case["role"], _on_call_role(case, specialty, True))
        try:
            before = await ledger.search_on_call_roles(specialty)
        finally:
            await ledger.upsert("PractitionerRole", case["role"], _on_call_role(case, specialty, False))
        return before, await ledger.search_on_call_roles(specialty)

    before, after = asyncio.run(go())
    assert [r.id for r in before] == [case["role"]] and after == []


@live
def test_a_new_ack_task_is_on_the_next_list_of_its_owner(ledger, case):
    """"My critical results" (#161): a result that arrives right after the list was read is on the
    next load, not a minute later."""
    owner = f"Practitioner/{case['practitioner']}"

    async def go():
        before = await ledger.search_ack_tasks_for_owner(owner)
        comm = await ledger.create_communication(_communication(case))
        task = _task(case, comm.id)
        task.code = CodeableConcept(coding=[Coding(system=TASK_TYPE_SYSTEM, code=ACK_TASK_CODE)])
        task = await ledger.create_task(task)
        return before, task, await ledger.search_ack_tasks_for_owner(owner)

    before, task, after = asyncio.run(go())
    assert before == [] and [t.id for t in after] == [task.id]
