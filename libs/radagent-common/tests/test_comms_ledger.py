"""CommsLedgerClient (#52, MR 2): the Communications Agent's write store.

Mocks the HTTP layer. What matters here is that the RESOURCES WE WRITE are valid FHIR and that
the QUERIES WE SEARCH BY are the ones the resources are actually indexed on — a Communication
written under the wrong element, or a Task searched by the wrong param, is a critical result whose
audit trail silently does not exist.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from radagent_common import comms_ledger
from radagent_common.comms_ledger import CommsLedgerClient, LedgerConflict, ack_disposition
from radagent_common.fhir_models import (
    CodeableConcept,
    Coding,
    Communication,
    CommunicationPayload,
    CommunicationStatus,
    ContactPoint,
    Extension,
    Period,
    PractitionerRole,
    Reference,
    Task,
    TaskRestriction,
    TaskStatus,
)


def _bundle(*resources):
    return {"resourceType": "Bundle", "type": "searchset",
            "entry": [{"resource": r} for r in resources]}


def _role(role_id: str, *codes: str, phone: str | None = None) -> dict:
    return PractitionerRole(
        id=role_id,
        practitioner=Reference(reference=f"Practitioner/{role_id}"),
        code=[CodeableConcept(coding=[Coding(code=c)]) for c in codes],
        telecom=[ContactPoint(system="phone", value=phone)] if phone else [],
    ).model_dump(mode="json", exclude_none=True)


# --- Communication: what we actually POST ------------------------------------------

def test_create_communication_posts_valid_fhir():
    client = CommsLedgerClient(base_url="http://ledger/fhir")
    posted: dict = {}

    async def fake_post(path, resource):
        posted.update(path=path, body=resource)
        return {**resource, "id": "comm-1"}

    client._post = fake_post  # type: ignore[assignment]
    comm = Communication(
        status=CommunicationStatus.COMPLETED,
        subject=Reference(reference="Patient/p1"),
        basedOn=[Reference(reference="ServiceRequest/sr-1")],
        about=[Reference(reference="ServiceRequest/sr-1")],
        recipient=[Reference(reference="Practitioner/dr-1")],
        payload=[CommunicationPayload(contentString="Tension pneumothorax. Call back.")],
    )
    written = asyncio.run(client.create_communication(comm))

    assert posted["path"] == "Communication"
    body = posted["body"]
    assert body["resourceType"] == "Communication"
    assert body["status"] == "completed"
    # basedOn is what search_communications queries on; `about` is the topical twin.
    assert body["basedOn"] == [{"reference": "ServiceRequest/sr-1"}]
    assert body["about"] == [{"reference": "ServiceRequest/sr-1"}]
    # exclude_none: we never POST explicit nulls (an absent element != a null one).
    assert "id" not in body and "sent" not in body
    assert written.id == "comm-1"
    assert written.finding_summary == "Tension pneumothorax. Call back."


# --- Task: the `for` alias, and the read-modify-write that protects the open loop ----

def test_task_serializes_the_for_alias_not_the_python_keyword():
    """`for` is a Python keyword, so the field is `for_` — but FHIR wants `for`. If this ever
    regresses, the Task is written with no patient and every ack query misses it."""
    client = CommsLedgerClient(base_url="http://ledger/fhir")
    posted: dict = {}

    async def fake_post(path, resource):
        posted.update(resource)
        return {**resource, "id": "task-1"}

    client._post = fake_post  # type: ignore[assignment]
    task = Task(
        status=TaskStatus.REQUESTED,
        focus=Reference(reference="Communication/comm-1"),
        for_=Reference(reference="Patient/p1"),
        owner=Reference(reference="Practitioner/dr-1"),
    )
    asyncio.run(client.create_task(task))

    assert posted["for"] == {"reference": "Patient/p1"}
    assert "for_" not in posted


def test_update_task_status_preserves_the_open_loop():
    """FHIR PUT REPLACES the resource. A status-only body would drop focus/owner/restriction —
    destroying the ack deadline and the link to the Communication, i.e. the whole point of the
    Task. So the update must read-modify-write."""
    client = CommsLedgerClient(base_url="http://ledger/fhir")
    existing = Task(
        id="task-1",
        status=TaskStatus.REQUESTED,
        focus=Reference(reference="Communication/comm-1"),
        for_=Reference(reference="Patient/p1"),
        owner=Reference(reference="Practitioner/dr-1"),
        restriction=TaskRestriction(period=Period(end="2026-07-12T01:00:00Z")),
    ).model_dump(mode="json", exclude_none=True, by_alias=True)
    put: dict = {}

    async def fake_get(path, params=None):
        assert path == "Task/task-1"
        return existing

    async def fake_put(path, resource):
        put.update(path=path, body=resource)
        return resource

    client._get = fake_get      # type: ignore[assignment]
    client._put = fake_put      # type: ignore[assignment]
    updated = asyncio.run(client.update_task_status("task-1", TaskStatus.COMPLETED))

    assert updated.status is TaskStatus.COMPLETED
    body = put["body"]
    assert body["status"] == "completed"
    assert body["focus"] == {"reference": "Communication/comm-1"}     # not dropped
    assert body["owner"] == {"reference": "Practitioner/dr-1"}        # not dropped
    assert body["restriction"]["period"]["end"].startswith("2026-07-12T01:00:00")  # deadline kept


# --- the search params the resources are indexed on ---------------------------------

def test_search_communications_queries_based_on_not_about():
    """`about` is NOT a default HAPI search parameter — searching it would return nothing and the
    audit trail would look empty. `based-on` is the one that works."""
    client = CommsLedgerClient(base_url="http://ledger/fhir")
    calls = []

    async def fake_get(path, params=None):
        calls.append((path, params))
        return _bundle({"resourceType": "Communication", "id": "comm-1"})

    client._get = fake_get  # type: ignore[assignment]
    comms = asyncio.run(client.search_communications("sr-1"))

    assert calls[0] == ("Communication", {"based-on": "ServiceRequest/sr-1", "_sort": "-sent"})
    assert [c.id for c in comms] == ["comm-1"]


def test_search_tasks_queries_focus():
    client = CommsLedgerClient(base_url="http://ledger/fhir")
    calls = []

    async def fake_get(path, params=None):
        calls.append((path, params))
        return _bundle({"resourceType": "Task", "id": "task-1", "status": "requested"})

    client._get = fake_get  # type: ignore[assignment]
    tasks = asyncio.run(client.search_tasks_for_communication("comm-1"))

    assert calls[0] == ("Task", {"focus": "Communication/comm-1", "_sort": "-_lastUpdated"})
    assert [t.id for t in tasks] == ["task-1"]


def test_search_ack_tasks_for_owner_asks_for_that_owner_and_the_ack_type_only():
    """#161: the ledger filters by owner AND type, so other physicians' Tasks are not fetched."""
    client = CommsLedgerClient(base_url="http://ledger/fhir")
    calls = []

    async def fake_get(path, params=None):
        calls.append((path, params))
        return _bundle({"resourceType": "Task", "id": "task-1", "status": "requested"})

    client._get = fake_get  # type: ignore[assignment]
    tasks = asyncio.run(client.search_ack_tasks_for_owner("Practitioner/prov-1"))
    assert calls == [("Task", {"owner": "Practitioner/prov-1",
                               "code": "http://critcom/task-type|critical-result-ack",
                               "_sort": "-authored-on", "_count": "100"})]
    assert [t.id for t in tasks] == ["task-1"]
    # No owner, no query: an empty owner must never become "every Task".
    assert asyncio.run(client.search_ack_tasks_for_owner("")) == [] and len(calls) == 1


def test_refs_accept_a_bare_id_or_a_qualified_reference():
    """Callers hold refs in both shapes ('sr-1' from a model id, 'ServiceRequest/sr-1' from a
    StudyContext). Double-prefixing would silently match nothing."""
    client = CommsLedgerClient(base_url="http://ledger/fhir")
    calls = []

    async def fake_get(path, params=None):
        calls.append(params)
        return _bundle()

    client._get = fake_get  # type: ignore[assignment]
    asyncio.run(client.search_communications("sr-1"))
    asyncio.run(client.search_communications("ServiceRequest/sr-1"))
    assert calls[0]["based-on"] == calls[1]["based-on"] == "ServiceRequest/sr-1"


# --- the on-call directory -----------------------------------------------------------

def test_on_call_roles_filter_to_the_on_call_code():
    client = CommsLedgerClient(base_url="http://ledger/fhir")

    async def fake_get(path, params=None):
        assert params["active"] == "true"
        return _bundle(_role("r1", "on-call", phone="555-0100"),
                       _role("r2", "attending"))          # active, but not on call

    client._get = fake_get  # type: ignore[assignment]
    roles = asyncio.run(client.search_on_call_roles())

    assert [r.id for r in roles] == ["r1"]
    assert roles[0].contact("phone") == "555-0100"


def test_nobody_on_call_is_an_empty_answer_not_an_error():
    """An empty on-call list is a real, actionable answer (escalate) — it must not raise."""
    client = CommsLedgerClient(base_url="http://ledger/fhir")

    async def fake_get(path, params=None):
        return _bundle(_role("r2", "attending"))

    client._get = fake_get  # type: ignore[assignment]
    assert asyncio.run(client.search_on_call_roles()) == []


def test_on_call_search_passes_specialty_through():
    client = CommsLedgerClient(base_url="http://ledger/fhir")
    calls = []

    async def fake_get(path, params=None):
        calls.append(params)
        return _bundle()

    client._get = fake_get  # type: ignore[assignment]
    asyncio.run(client.search_on_call_roles(specialty_code="394914008"))
    assert calls[0] == {"active": "true", "role": "on-call", "specialty": "394914008"}


# --- #200: every search reads every page ---------------------------------------------

_LEDGER = "http://ledger/fhir"
_NEXT = f"{_LEDGER}?_getpages=abc&_getpagesoffset=20&_count=20&_bundletype=searchset"
_COMM_ROW = {"resourceType": "Communication", "status": "in-progress"}
_TASK_ROW = {"resourceType": "Task", "status": "requested", "intent": "order"}


def _two_pages(first: list[dict], second: list[dict], next_url: str = _NEXT):
    """A fake `_get` serving one search in two pages, the way HAPI links them."""
    calls: list = []

    async def fake_get(path, params=None):
        calls.append((path, params))
        if len(calls) == 1:
            return {**_bundle(*first), "link": [{"relation": "next", "url": next_url}]}
        assert (path, params) == (next_url, None)
        return _bundle(*second)

    return fake_get, calls


def test_the_on_call_search_finds_a_role_on_the_second_page():
    """The first page held only roles that are not on call. Reading it alone, the search said
    "nobody on call", and a critical result was not paged or not escalated."""
    client = CommsLedgerClient(base_url=_LEDGER)
    client._get, calls = _two_pages([_role("r1", "attending")], [_role("r2", "on-call")])
    assert [r.id for r in asyncio.run(client.search_on_call_roles())] == ["r2"]
    assert len(calls) == 2


@pytest.mark.parametrize("search, row", [
    (lambda c: c.search_communications("sr-1"), _COMM_ROW),
    (lambda c: c.search_communications_by_patient("p-1"), _COMM_ROW),
    (lambda c: c.search_tasks_for_communication("comm-1"), _TASK_ROW),
    (lambda c: c.search_practitioner_roles("pr-1"), _role("x", "attending")),
    (lambda c: c.search_on_call_roles("neuro"), _role("x", "on-call")),
], ids=["communications", "communications-by-patient", "tasks-for-communication",
        "practitioner-roles", "on-call-roles"])
def test_every_search_reads_every_page(search, row):
    client = CommsLedgerClient(base_url=_LEDGER)
    client._get, calls = _two_pages([{**row, "id": "a"}], [{**row, "id": "b"}])
    assert [r.id for r in asyncio.run(search(client))] == ["a", "b"]
    assert len(calls) == 2


def test_the_ack_task_search_stays_one_bounded_page():
    """The one bounded search: search_ack_tasks_for_owner asks for `count` rows, newest first,
    and says so in its docstring."""
    client = CommsLedgerClient(base_url=_LEDGER)
    client._get, calls = _two_pages([{**_TASK_ROW, "id": "a"}], [{**_TASK_ROW, "id": "b"}])
    assert [t.id for t in asyncio.run(client.search_ack_tasks_for_owner("Practitioner/x"))] == ["a"]
    assert len(calls) == 1


def test_a_next_link_outside_the_ledger_is_not_followed():
    """The server writes the next link. The client's credentials never follow it anywhere but
    the ledger: such a link is an error, not a page."""
    client = CommsLedgerClient(base_url=_LEDGER)
    client._get, calls = _two_pages([_role("r1", "on-call")], [],
                                    next_url="http://elsewhere/fhir?_getpages=abc")
    with pytest.raises(ValueError):
        asyncio.run(client.search_on_call_roles())
    assert len(calls) == 1


def test_a_search_that_never_stops_paging_is_cut_off():
    from radagent_common.comms_ledger import MAX_PAGES

    client = CommsLedgerClient(base_url=_LEDGER)
    calls = []

    async def fake_get(path, params=None):
        calls.append(path)
        offset = len(calls) * 20
        return {**_bundle(), "link": [{"relation": "next",
                                       "url": f"{_LEDGER}?_getpages=abc&_getpagesoffset={offset}"}]}

    client._get = fake_get  # type: ignore[assignment]
    with pytest.raises(RuntimeError):
        asyncio.run(client.search_on_call_roles())
    assert len(calls) == MAX_PAGES


def test_a_next_page_is_fetched_from_the_link_itself():
    """_get takes the checked next link as the URL, not as a path under the base."""
    client = CommsLedgerClient(base_url=_LEDGER)
    seen = []

    class _Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None, headers=None):
            seen.append(url)
            return _Response()

    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return _bundle()

    import radagent_common.comms_ledger as ledger_module
    real = ledger_module.httpx.AsyncClient
    ledger_module.httpx.AsyncClient = _Client  # type: ignore[assignment]
    try:
        asyncio.run(client._get(_NEXT))
        asyncio.run(client._get("PractitionerRole"))
    finally:
        ledger_module.httpx.AsyncClient = real  # type: ignore[assignment]
    assert seen == [_NEXT, f"{_LEDGER}/PractitionerRole"]


# --- every search runs against the data (#207) ----------------------------------------

_SEARCHES = {
    "communications": lambda c: c.search_communications("sr-1"),
    "communications-by-patient": lambda c: c.search_communications_by_patient("p-1"),
    "communications-by-identifier": lambda c: c.search_communications_by_identifier("sys", "v"),
    "tasks-by-identifier": lambda c: c.search_tasks_by_identifier("sys", "v"),
    "tasks-for-communication": lambda c: c.search_tasks_for_communication("comm-1"),
    "ack-tasks-for-owner": lambda c: c.search_ack_tasks_for_owner("Practitioner/x"),
    "practitioner-roles": lambda c: c.search_practitioner_roles("pr-1"),
    "on-call-roles": lambda c: c.search_on_call_roles("neuro"),
    "audit": lambda c: c.search_audit(service_request_id="sr-1"),
}
_READS = {
    "communication": lambda c: c.get_communication("c-1"),
    "task": lambda c: c.get_task("t-1"),
    "practitioner": lambda c: c.get_practitioner("p-1"),
    "practitioner-role": lambda c: c.get_practitioner_role("r-1"),
}
_BY_TYPE = {"Communication": _COMM_ROW, "Task": _TASK_ROW, "Practitioner": {"resourceType": "Practitioner"},
            "PractitionerRole": {"resourceType": "PractitionerRole"}}


def _recording(monkeypatch, answer):
    """The real client over httpx.MockTransport, keeping every request it sends."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=answer(request))

    real = httpx.AsyncClient
    monkeypatch.setattr(comms_ledger.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return CommsLedgerClient(base_url=_LEDGER), seen


@pytest.mark.parametrize("search", _SEARCHES.values(), ids=_SEARCHES.keys())
def test_every_search_asks_the_ledger_to_run_it_against_the_data(monkeypatch, search):
    """HAPI answers a search it ran in the last minute from that run's list of matches. A role
    switched on or off, or a new ack Task, was missed for up to a minute (#207)."""
    client, seen = _recording(monkeypatch, lambda request: _bundle())
    asyncio.run(search(client))
    assert seen and all(r.headers.get("Cache-Control") == "no-cache" for r in seen)


def test_a_next_page_is_asked_for_the_same_way(monkeypatch):
    pages = iter([{**_bundle(_role("r1", "attending")), "link": [{"relation": "next", "url": _NEXT}]},
                  _bundle(_role("r2", "on-call"))])
    client, seen = _recording(monkeypatch, lambda request: next(pages))
    assert [r.id for r in asyncio.run(client.search_on_call_roles())] == ["r2"]
    assert len(seen) == 2 and all(r.headers.get("Cache-Control") == "no-cache" for r in seen)


@pytest.mark.parametrize("read", _READS.values(), ids=_READS.keys())
def test_a_read_by_id_is_sent_without_the_header(monkeypatch, read):
    """HAPI does not keep a read by id, so it needs nothing."""
    client, seen = _recording(monkeypatch, lambda request: _BY_TYPE[request.url.path.split("/")[2]])
    asyncio.run(read(client))
    assert len(seen) == 1 and "Cache-Control" not in seen[0].headers


# --- audit ---------------------------------------------------------------------------

def test_audit_joins_each_communication_to_its_tasks():
    client = CommsLedgerClient(base_url="http://ledger/fhir")

    async def fake_get(path, params=None):
        if path == "Communication":
            return _bundle({"resourceType": "Communication", "id": "comm-1"})
        return _bundle({"resourceType": "Task", "id": "task-1", "status": "completed"})

    client._get = fake_get  # type: ignore[assignment]
    audit = asyncio.run(client.search_audit(service_request_id="sr-1"))

    assert [c["id"] for c in audit["communications"]] == ["comm-1"]
    assert [t["id"] for t in audit["tasks"]] == ["task-1"]


def test_audit_without_a_key_returns_empty_and_makes_no_call():
    client = CommsLedgerClient(base_url="http://ledger/fhir")

    async def boom(*a, **k):
        raise AssertionError("should not have queried the ledger")

    client._get = boom  # type: ignore[assignment]
    assert asyncio.run(client.search_audit()) == {"communications": [], "tasks": []}


# --- credentials ---------------------------------------------------------------------

def test_half_set_credentials_fail_loudly(monkeypatch):
    """A ledger that 401s every write is a critical result that was never recorded. Silently
    downgrading to anonymous would hide that (same reasoning as fhir2's, #53)."""
    monkeypatch.setenv("COMMS_LEDGER_USER", "critcom")
    monkeypatch.delenv("COMMS_LEDGER_PASS", raising=False)
    with pytest.raises(ValueError):
        CommsLedgerClient()


def test_no_credentials_stays_unauthenticated(monkeypatch):
    monkeypatch.delenv("COMMS_LEDGER_USER", raising=False)
    monkeypatch.delenv("COMMS_LEDGER_PASS", raising=False)
    assert CommsLedgerClient()._auth is None


def test_base_url_defaults_to_the_compose_service(monkeypatch):
    monkeypatch.delenv("COMMS_LEDGER_BASE_URL", raising=False)
    assert CommsLedgerClient().base_url == "http://comms-ledger:8080/fhir"


def test_complete_ack_task_records_who_and_preserves_the_loop():
    """#79's explicit ack: COMPLETED + a note naming the authenticated acknowledger, while
    owner stays the INTENDED recipient -- "sent to Dr A, acknowledged by Dr B" must remain
    readable from the one resource. Same PUT-replaces-everything hazard as update_task_status."""
    client = CommsLedgerClient(base_url="http://ledger/fhir")
    existing = Task(
        id="task-1",
        status=TaskStatus.REQUESTED,
        focus=Reference(reference="Communication/comm-1"),
        for_=Reference(reference="Patient/p1"),
        owner=Reference(reference="Practitioner/dr-a"),
        restriction=TaskRestriction(period=Period(end="2026-07-12T01:00:00Z")),
        note=[{"text": "paged twice"}],
    ).model_dump(mode="json", exclude_none=True, by_alias=True)
    put: dict = {}

    async def fake_get(path, params=None):
        assert path == "Task/task-1"
        return existing

    async def fake_put(path, resource):
        put.update(path=path, body=resource)
        return resource

    client._get = fake_get      # type: ignore[assignment]
    client._put = fake_put      # type: ignore[assignment]
    updated = asyncio.run(client.complete_ack_task(
        "task-1", acknowledged_by="Dr B (uuid-b)", at_iso="2026-07-19T18:00:00+00:00"))

    assert updated.status is TaskStatus.COMPLETED
    body = put["body"]
    assert body["status"] == "completed"
    assert body["owner"] == {"reference": "Practitioner/dr-a"}          # intended recipient kept
    assert body["restriction"]["period"]["end"].startswith("2026-07-12T01:00:00")
    assert body["note"][0]["text"] == "paged twice"                     # earlier notes kept
    assert body["note"][1] == {"text": "acknowledged by Dr B (uuid-b)",
                               "time": "2026-07-19T18:00:00+00:00"}


def _ack_rig(status: TaskStatus, note=None):
    """A CommsLedgerClient wired to fakes, returning (client, put_capture)."""
    client = CommsLedgerClient(base_url="http://ledger/fhir")
    existing = Task(
        id="task-1", status=status,
        focus=Reference(reference="Communication/comm-1"),
        owner=Reference(reference="Practitioner/dr-a"),
        note=note or [],
    ).model_dump(mode="json", exclude_none=True, by_alias=True)
    put: dict = {}

    async def fake_get(path, params=None):
        return existing

    async def fake_put(path, resource):
        put.update(path=path, body=resource)
        return resource

    client._get = fake_get      # type: ignore[assignment]
    client._put = fake_put      # type: ignore[assignment]
    return client, put


def test_a_late_ack_does_not_overwrite_the_failed_status(monkeypatch):
    """#128, the core of it. `escalate_to_on_call` sets FAILED when the window lapses, and that
    status IS the record that nobody acknowledged in time and on-call was paged. A late ack must
    add to that record, never replace it.

    Reproduced live 2026-08-23: the endpoint flipped a FAILED task to COMPLETED, so the ledger
    read like a clean in-time acknowledgement of a result that was actually missed, while the
    on-call task stayed open and nobody stood them down.
    """
    client, put = _ack_rig(TaskStatus.FAILED)
    updated = asyncio.run(client.complete_ack_task(
        "task-1", acknowledged_by="Dr A (uuid-a)", at_iso="2026-08-23T19:14:00+00:00",
        late_deadline_iso="2026-08-23T19:03:06+00:00"))

    assert updated.status is TaskStatus.FAILED          # the lapse survives
    assert put["body"]["status"] == "failed"
    assert put["body"]["note"][0]["text"] == (
        "late acknowledgement by Dr A (uuid-a); deadline was 2026-08-23T19:03:06+00:00")


def test_a_late_ack_on_a_task_that_never_escalated_still_completes():
    """No second human was engaged, so there is no lapse to preserve -- but the note still tells
    the truth about the timing."""
    client, put = _ack_rig(TaskStatus.REQUESTED)
    updated = asyncio.run(client.complete_ack_task(
        "task-1", acknowledged_by="Dr A (uuid-a)", at_iso="2026-08-23T19:14:00+00:00",
        late_deadline_iso="2026-08-23T19:03:06+00:00"))
    assert updated.status is TaskStatus.COMPLETED
    assert "late acknowledgement" in put["body"]["note"][0]["text"]


def test_an_on_behalf_of_ack_names_both_parties():
    """#127: a covering physician acknowledging for the addressee is normal, and the record has to
    show BOTH rather than silently substituting one clinician for the other."""
    client, put = _ack_rig(TaskStatus.REQUESTED)
    asyncio.run(client.complete_ack_task(
        "task-1", acknowledged_by="Dr B (uuid-b)", at_iso="2026-08-23T19:14:00+00:00",
        on_behalf_of="Dr A"))
    assert put["body"]["note"][0]["text"] == "acknowledged by Dr B (uuid-b) (on behalf of Dr A)"
    # owner is untouched: the addressee is still who it was SENT to
    assert put["body"]["owner"] == {"reference": "Practitioner/dr-a"}


def test_an_ordinary_ack_note_is_unchanged():
    """The #79 wording must not drift for the normal case; it is what the run-book screenshots."""
    client, put = _ack_rig(TaskStatus.REQUESTED)
    asyncio.run(client.complete_ack_task(
        "task-1", acknowledged_by="Dr A (uuid-a)", at_iso="2026-08-23T19:14:00+00:00"))
    assert put["body"]["status"] == "completed"
    assert put["body"]["note"][0]["text"] == "acknowledged by Dr A (uuid-a)"


def test_the_disposition_goes_on_the_note_beside_who():
    """#139: what the acknowledger says has been done so far joins the audit note. It never touches
    the status, so even "seen, action pending" closes the loop the way every ack does."""
    client, put = _ack_rig(TaskStatus.REQUESTED)
    updated = asyncio.run(client.complete_ack_task(
        "task-1", acknowledged_by="Dr A (uuid-a)", at_iso="2026-11-03T19:14:00+00:00",
        disposition="seen-action-pending"))
    assert updated.status is TaskStatus.COMPLETED
    assert put["body"]["note"][0] == {
        "text": "acknowledged by Dr A (uuid-a); disposition: seen-action-pending",
        "time": "2026-11-03T19:14:00+00:00"}


def test_the_disposition_follows_the_late_and_delegated_wording():
    """All three facts on the one note, and an answer never erases the lapse (#128)."""
    client, put = _ack_rig(TaskStatus.FAILED)
    updated = asyncio.run(client.complete_ack_task(
        "task-1", acknowledged_by="Dr B (uuid-b)", at_iso="2026-11-03T19:14:00+00:00",
        on_behalf_of="Dr A", late_deadline_iso="2026-08-23T19:03:06+00:00",
        disposition="patient-contacted"))
    assert updated.status is TaskStatus.FAILED
    assert put["body"]["note"][0]["text"] == (
        "late acknowledgement by Dr B (uuid-b); deadline was 2026-08-23T19:03:06+00:00 "
        "(on behalf of Dr A); disposition: patient-contacted")


@pytest.mark.parametrize("wording", [
    {}, {"on_behalf_of": "Dr A"}, {"late_deadline_iso": "2026-08-23T19:03:06+00:00"}])
def test_the_answer_reads_back_from_the_note_that_was_written(wording):
    """#139: comms.checkAck returns the answer, so it has to read back whatever comes before it."""
    client, _ = _ack_rig(TaskStatus.REQUESTED)
    ack = {"acknowledged_by": "Dr B (uuid-b)", "at_iso": "2026-11-03T19:14:00+00:00", **wording}
    assert ack_disposition(asyncio.run(client.complete_ack_task(
        "task-1", disposition="patient-contacted", **ack))) == "patient-contacted"
    assert ack_disposition(asyncio.run(client.complete_ack_task("task-1", **ack))) is None


def test_the_answer_is_the_last_notes_and_an_open_task_has_none():
    """The last note is the one the physician's inbox shows."""
    task = Task(id="task-1", status=TaskStatus.REQUESTED)
    assert ack_disposition(task) is None
    first = {"text": "acknowledged by Dr A (uuid-a); disposition: seen-action-pending"}
    task.note = [first, {"text": "acknowledged by Dr B (uuid-b); disposition: patient-contacted"}]
    assert ack_disposition(task) == "patient-contacted"
    task.note = [first, {"text": "acknowledged by Dr B (uuid-b)"}]
    assert ack_disposition(task) is None


# --- #199: writes over a read are conditional ------------------------------------------

class _Ledger:
    """One Task behind httpx.MockTransport, versioned and If-Match-checked the way HAPI does it:
    a stale or missing If-Match gets `conflict` (409, HAPI's answer; the FHIR spec names 412).
    `before_put` runs callables before a PUT is judged: another writer landing first."""

    def __init__(self, status: str = "requested", conflict: int = 409):
        self.conflict = conflict
        self.task = {"resourceType": "Task", "id": "task-1", "status": status, "intent": "order",
                     "meta": {"versionId": "1"}, "focus": {"reference": "Communication/comm-1"}}
        self.requests: list[httpx.Request] = []
        self.before_put: list = []

    def bump(self, **changes) -> None:
        self.task.update(changes)
        self.task["meta"] = {"versionId": str(int(self.task["meta"]["versionId"]) + 1)}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "GET" and request.url.path.endswith("/Task/task-1"):
            return httpx.Response(200, json=self.task)
        if request.method == "GET":
            return httpx.Response(200, json={"resourceType": "Bundle", "type": "searchset"})
        if request.method == "POST":
            return httpx.Response(201, json={**json.loads(request.content), "id": "new-1"})
        if self.before_put:
            self.before_put.pop(0)()
        if request.headers.get("If-Match") != f'W/"{self.task["meta"]["versionId"]}"':
            return httpx.Response(self.conflict, json={"resourceType": "OperationOutcome"})
        version = self.task["meta"]["versionId"]
        self.task = {**json.loads(request.content), "meta": {"versionId": version}}
        self.bump()
        return httpx.Response(200, json=self.task)

    def methods(self) -> list[str]:
        return [r.method for r in self.requests]


def _over(monkeypatch, ledger: _Ledger) -> CommsLedgerClient:
    real = httpx.AsyncClient
    monkeypatch.setattr(comms_ledger.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(ledger.handler), **kw))
    return CommsLedgerClient(base_url="http://ledger/fhir")


def test_a_task_write_carries_if_match_on_the_version_it_read(monkeypatch):
    ledger = _Ledger()
    ledger.bump()                                   # the Task is at version 2 when it is read
    asyncio.run(_over(monkeypatch, ledger).update_task_status("task-1", TaskStatus.FAILED))
    put = [r for r in ledger.requests if r.method == "PUT"][0]
    assert put.headers["If-Match"] == 'W/"2"'
    assert ledger.task["status"] == "failed"


@pytest.mark.parametrize("conflict", [409, 412])
def test_a_write_over_a_newer_version_is_a_conflict_and_the_other_write_stands(monkeypatch,
                                                                                 conflict):
    """HAPI answers a stale If-Match with 409 (seen on the v7.4.0 ledger), the FHIR spec with
    412. Either is a LedgerConflict, and the write that got there first stands."""
    ledger = _Ledger(conflict=conflict)
    ledger.before_put.append(lambda: ledger.bump(status="completed"))
    with pytest.raises(LedgerConflict):
        asyncio.run(_over(monkeypatch, ledger).update_task_status("task-1", TaskStatus.FAILED))
    assert ledger.task["status"] == "completed"


def test_an_ack_that_races_the_escalation_reads_again_and_keeps_failed(monkeypatch):
    """The escalation fails the Task between the ack's read and its write. The ack is refused,
    reads again, applies the #128 rule to what is there now, and writes its note once."""
    ledger = _Ledger()
    ledger.before_put.append(lambda: ledger.bump(status="failed"))
    updated = asyncio.run(_over(monkeypatch, ledger).complete_ack_task(
        "task-1", acknowledged_by="Dr A (uuid-a)", at_iso="2026-12-10T12:00:00+00:00"))
    assert updated.status is TaskStatus.FAILED
    assert [n["text"] for n in ledger.task["note"]] == ["acknowledged by Dr A (uuid-a)"]
    assert ledger.methods() == ["GET", "PUT", "GET", "PUT"]


def test_an_ack_gives_up_after_three_conflicts_and_writes_nothing(monkeypatch):
    ledger = _Ledger()
    ledger.before_put.extend([ledger.bump] * comms_ledger.CONFLICT_ATTEMPTS)
    with pytest.raises(LedgerConflict):
        asyncio.run(_over(monkeypatch, ledger).complete_ack_task(
            "task-1", acknowledged_by="Dr A (uuid-a)", at_iso="2026-12-10T12:00:00+00:00"))
    assert ledger.methods().count("PUT") == comms_ledger.CONFLICT_ATTEMPTS
    assert "note" not in ledger.task


# --- #204: the escalation says on the FAILED Task whether it paged anyone -------------------------

def _outcome(task: dict) -> list:
    return [e for e in task.get("extension", []) if e["url"] == comms_ledger.ESCALATION_OUTCOME_URL]


def test_the_escalation_outcome_is_written_on_the_task_it_read(monkeypatch):
    ledger = _Ledger(status="failed")
    written = asyncio.run(_over(monkeypatch, ledger).record_escalation_outcome(
        "task-1", comms_ledger.ESCALATION_NOBODY_PAGED))
    assert _outcome(ledger.task) == [{"url": comms_ledger.ESCALATION_OUTCOME_URL,
                                      "valueCode": "nobody-paged"}]
    assert ledger.task["status"] == "failed" and ledger.task["focus"]   # the rest of the loop stays
    assert comms_ledger.escalation_outcome(written) == comms_ledger.ESCALATION_NOBODY_PAGED
    assert [r.headers.get("If-Match") for r in ledger.requests if r.method == "PUT"] == ['W/"1"']


def test_an_outcome_already_recorded_is_not_written_again(monkeypatch):
    ledger = _Ledger(status="failed")
    client = _over(monkeypatch, ledger)
    asyncio.run(client.record_escalation_outcome("task-1", comms_ledger.ESCALATION_PAGED))
    asyncio.run(client.record_escalation_outcome("task-1", comms_ledger.ESCALATION_PAGED))
    assert ledger.methods() == ["GET", "PUT", "GET"]
    assert len(_outcome(ledger.task)) == 1


def test_a_new_outcome_replaces_the_old_one_and_keeps_other_extensions(monkeypatch):
    ledger = _Ledger(status="failed")
    ledger.task["extension"] = [{"url": "http://example.org/other", "valueString": "kept"},
                                {"url": comms_ledger.ESCALATION_OUTCOME_URL,
                                 "valueCode": "nobody-paged"}]
    asyncio.run(_over(monkeypatch, ledger).record_escalation_outcome(
        "task-1", comms_ledger.ESCALATION_PAGED))
    assert ledger.task["extension"] == [
        {"url": "http://example.org/other", "valueString": "kept"},
        {"url": comms_ledger.ESCALATION_OUTCOME_URL, "valueCode": "paged"}]


def test_a_late_ack_that_races_the_record_is_kept_and_the_record_still_lands(monkeypatch):
    """The ack page writes its note between the record's read and its write. The record is
    refused, reads again and writes once over the note."""
    ledger = _Ledger(status="failed")
    ledger.before_put.append(lambda: ledger.bump(note=[{"text": "late acknowledgement by Dr A"}]))
    asyncio.run(_over(monkeypatch, ledger).record_escalation_outcome(
        "task-1", comms_ledger.ESCALATION_PAGED))
    assert [n["text"] for n in ledger.task["note"]] == ["late acknowledgement by Dr A"]
    assert [e["valueCode"] for e in _outcome(ledger.task)] == ["paged"]
    assert ledger.methods() == ["GET", "PUT", "GET", "PUT"]


def test_a_late_ack_keeps_the_outcome_on_the_task(monkeypatch):
    """The ack's own read-modify-write must carry the record through: the model keeps it."""
    ledger = _Ledger(status="failed")
    ledger.task["extension"] = [{"url": comms_ledger.ESCALATION_OUTCOME_URL, "valueCode": "paged"}]
    asyncio.run(_over(monkeypatch, ledger).complete_ack_task(
        "task-1", acknowledged_by="Dr A (uuid-a)", at_iso="2026-12-16T12:00:00+00:00",
        late_deadline_iso="2026-12-16T11:00:00+00:00"))
    assert ledger.task["status"] == "failed"
    assert [e["valueCode"] for e in _outcome(ledger.task)] == ["paged"]


@pytest.mark.parametrize("extension, expected", [
    ([], None),
    ([{"url": "http://critcom/escalation-outcome", "valueCode": "paged"}], "paged"),
    ([{"url": "http://critcom/escalation-outcome", "valueCode": "nobody-paged"}], "nobody-paged"),
    ([{"url": "http://critcom/escalation-outcome", "valueCode": "something-else"}], None),
    ([{"url": "http://example.org/other", "valueCode": "paged"}], None),
], ids=["none", "paged", "nobody", "unknown-code", "other-url"])
def test_escalation_outcome_reads_only_the_two_codes_it_knows(extension, expected):
    task = Task.model_validate({"resourceType": "Task", "status": "failed", "extension": extension})
    assert comms_ledger.escalation_outcome(task) == expected


def test_a_conditional_create_sends_if_none_exist_and_a_plain_one_does_not(monkeypatch):
    ledger = _Ledger()
    client = _over(monkeypatch, ledger)
    asyncio.run(client.create_task(Task(status=TaskStatus.REQUESTED),
                                   if_none_exist="identifier=sys%7Cval"))
    asyncio.run(client.create_communication(Communication()))
    first, second = [r for r in ledger.requests if r.method == "POST"]
    assert first.headers["If-None-Exist"] == "identifier=sys%7Cval"
    assert "If-None-Exist" not in second.headers


def test_the_identifier_searches_ask_for_system_and_value(monkeypatch):
    ledger = _Ledger()
    client = _over(monkeypatch, ledger)
    asyncio.run(client.search_tasks_by_identifier("http://critcom/escalation-of", "task-9"))
    asyncio.run(client.search_communications_by_identifier("http://critcom/escalation-of", "task-9"))
    tasks, comms = ledger.requests
    assert tasks.url.path.endswith("/Task") and comms.url.path.endswith("/Communication")
    for r in (tasks, comms):
        assert r.url.params["identifier"] == "http://critcom/escalation-of|task-9"


def test_a_409_on_a_write_without_if_match_stays_an_http_error(monkeypatch):
    """A conflict only means "read again" when the write asked for one. The seeding upsert sends
    no If-Match, so a refusal there is an error to surface, not a version race."""
    ledger = _Ledger()
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_over(monkeypatch, ledger).upsert("Task", "task-1", {"resourceType": "Task"}))


# --- #241: what a page shows as the finding -----------------------------------------------

# A sample in the format agents/communications/composer.py asks the model for.
_COMPOSED = (
    "**Critical Results Communication Protocol**\n\n"
    "**Finding:** A pneumothorax is present and needs urgent clinical review.\n"
    "**ACR Category:** Cat1 \u2014 an immediately life-threatening finding.\n\n"
    "**Action plan:**\n"
    "- The ordering physician has been notified via pager and EHR inbox.\n"
    "- Acknowledge within 60 minutes; an unacknowledged result escalates to the on-call\n"
    "  provider on a shorter window.")


def _comm(message: str | None, label: str | None) -> Communication:
    return Communication(
        status=CommunicationStatus.IN_PROGRESS,
        payload=[CommunicationPayload(contentString=message)] if message is not None else [],
        extension=([Extension(url=comms_ledger.FINDING_LABEL_URL, valueString=label)]
                   if label else []))


@pytest.mark.parametrize("message, label, shown", [
    # With the composer on the message is a whole notification. The finding is the label.
    (_COMPOSED, "pneumothorax", "pneumothorax"),
    # With the composer off the message is the label already.
    ("pneumothorax", "pneumothorax", "pneumothorax"),
    # An escalation keeps its mark, once, however the message spells it.
    ("[ESCALATED] pneumothorax", "pneumothorax", "[ESCALATED] pneumothorax"),
    ("[ESCALATED] [ESCALATED] pneumothorax", "pneumothorax", "[ESCALATED] pneumothorax"),
    (" [escalated] pneumothorax", "pneumothorax", "[ESCALATED] pneumothorax"),
    # Recorded before #199: no label, so the message as it is.
    ("pneumothorax", None, "pneumothorax"),
    ("[ESCALATED] pneumothorax", None, "[ESCALATED] pneumothorax"),
    (_COMPOSED, None, _COMPOSED),
    # A label with no message is still the finding, and neither is nothing.
    (None, "pneumothorax", "pneumothorax"),
    (None, None, None),
])
def test_a_page_names_the_finding_by_its_label_and_not_by_the_message(message, label, shown):
    assert comms_ledger.finding_to_show(_comm(message, label)) == shown


def test_the_label_is_read_from_its_own_extension_only():
    comm = _comm("pneumothorax", "pneumothorax")
    comm.extension.insert(0, Extension(url="http://critcom/routing", valueString="neuro"))
    assert comms_ledger.finding_label(comm) == "pneumothorax"
    comm.extension = comm.extension[:1]
    assert comms_ledger.finding_label(comm) is None
    assert comms_ledger.finding_label(_comm("pneumothorax", None)) is None


def test_the_mark_an_escalation_writes_is_the_one_the_page_looks_for():
    """The comms agent builds an escalation's message from ESCALATED_MARK and the reader looks for
    it, so the two are one definition. Pinned here because a changed mark would otherwise show as
    an on-call page that silently lost it."""
    assert comms_ledger.ESCALATED_MARK == "[ESCALATED] "
    assert comms_ledger.finding_to_show(
        _comm(f"{comms_ledger.ESCALATED_MARK}pneumothorax", "pneumothorax")) == (
        "[ESCALATED] pneumothorax")
