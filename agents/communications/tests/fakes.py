"""In-memory doubles for the two stores the agent talks to (#52, MR 3).

Doubles rather than mocks: they hold state, so a test can dispatch, then check the ack, then
escalate, and assert on what actually ended up in the ledger. That is the only way to catch the
things that matter here -- an ack Task whose focus points at the wrong Communication, or an
escalation that leaves the original loop hanging open.
"""
from __future__ import annotations

from urllib.parse import parse_qs

from radagent_common.comms_ledger import CommsLedgerClient, LedgerConflict
from radagent_common.fhir_client import ehr_inbox_write_enabled
from radagent_common.fhir_models import (
    CodeableConcept,
    Coding,
    Communication,
    Meta,
    PractitionerRole,
    Reference,
    ServiceRequest,
    Task,
    TaskStatus,
)


class FakeFhir2:
    """fhir2: read-only clinical context, plus the #79 chart-notification write."""

    def __init__(self, requester: str | None = "Practitioner/dr-order"):
        self.requester = requester
        self.orders_read: list[str] = []
        self.notifications_written: list[dict] = []
        self.fail_notification_write = False

    async def get_service_request(self, ref: str):
        self.orders_read.append(ref)
        if not ref:
            return None
        return ServiceRequest(
            id=ref.split("/")[-1],
            subject=Reference(reference="Patient/1"),
            requester=Reference(reference=self.requester) if self.requester else None,
        )

    async def write_critical_result_notification(self, **kwargs):
        """Mirrors the real client's contract: the EHR_INBOX_WRITE_ENABLED gate lives INSIDE the
        write (None + zero I/O when off), so the handler tests exercise the same seam production
        does -- a fake that ignored the flag would pass on a handler that forgot it exists."""
        if not ehr_inbox_write_enabled():
            return None
        if self.fail_notification_write:
            raise RuntimeError("fhir2 unreachable (test-injected)")
        self.notifications_written.append(kwargs)
        return f"obs-{len(self.notifications_written)}"


class FakeLedger:
    """The comms ledger: Communication + Task + the on-call directory.

    The directory is one role: `on_call` is its practitioner, `on_call_specialty` its specialty
    tag (None = untagged, a general rota). `on_call_searches` records every specialty_code the
    agent searched with, so a test can assert the search really WAS narrowed (#58) -- not just
    that the right person happened to come back.

    Versioned like the real ledger (#199): reads hand out copies, every write moves
    meta.versionId on, write_task refuses a Task read at an older version (LedgerConflict), and a
    create with `if_none_exist` returns the match instead of creating. `before_next_write` lets
    another writer land between the agent's read and its write; `fail_next_task_create` stops an
    escalation after its Communication, as a crash would."""

    def __init__(self, on_call: str | None = "Practitioner/dr-oncall",
                 on_call_specialty: str | None = None):
        self.communications: dict[str, Communication] = {}
        self.tasks: dict[str, Task] = {}
        self.on_call = on_call
        self.on_call_specialty = on_call_specialty
        self.on_call_searches: list[str | None] = []
        self.before_next_write = None
        self.fail_next_task_create = False
        self._n = 0

    def _next(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}-{self._n}"

    @staticmethod
    def _with_identifier(store: dict, system: str, value: str) -> list:
        return [r for r in store.values()
                if any(i.system == system and i.value == value for i in r.identifier)]

    def _conditional_match(self, store: dict, if_none_exist: str | None):
        if not if_none_exist:
            return None
        system, value = parse_qs(if_none_exist)["identifier"][0].split("|", 1)
        found = self._with_identifier(store, system, value)
        return found[0].model_copy(deep=True) if found else None

    def acknowledge(self, task_id: str) -> None:
        """Another writer (the ack page) completes the Task, so its version moves on."""
        task = self.tasks[task_id]
        task.status = TaskStatus.COMPLETED
        task.meta = Meta(versionId=str(int(task.meta.versionId) + 1))

    async def create_communication(self, comm: Communication, *,
                                   if_none_exist: str | None = None) -> Communication:
        existing = self._conditional_match(self.communications, if_none_exist)
        if existing:
            return existing
        comm = comm.model_copy(deep=True)
        comm.id, comm.meta = self._next("comm"), Meta(versionId="1")
        self.communications[comm.id] = comm
        return comm.model_copy(deep=True)

    async def get_communication(self, resource_id: str) -> Communication:
        return self.communications[resource_id].model_copy(deep=True)

    async def search_communications_by_identifier(self, system: str,
                                                  value: str) -> list[Communication]:
        return [c.model_copy(deep=True)
                for c in self._with_identifier(self.communications, system, value)]

    async def create_task(self, task: Task, *, if_none_exist: str | None = None) -> Task:
        if self.fail_next_task_create:
            self.fail_next_task_create = False
            raise RuntimeError("ledger unreachable (test-injected)")
        existing = self._conditional_match(self.tasks, if_none_exist)
        if existing:
            return existing
        task = task.model_copy(deep=True)
        task.id, task.meta = self._next("task"), Meta(versionId="1")
        self.tasks[task.id] = task
        return task.model_copy(deep=True)

    async def get_task(self, resource_id: str) -> Task:
        return self.tasks[resource_id].model_copy(deep=True)

    async def search_tasks_by_identifier(self, system: str, value: str) -> list[Task]:
        return [t.model_copy(deep=True) for t in self._with_identifier(self.tasks, system, value)]

    async def write_task(self, task: Task) -> Task:
        if self.before_next_write:
            hook, self.before_next_write = self.before_next_write, None
            hook()
        stored = self.tasks[task.id]
        if (task.meta.versionId if task.meta else None) != stored.meta.versionId:
            raise LedgerConflict(f"Task/{task.id} changed after it was read")
        task = task.model_copy(deep=True)
        task.meta = Meta(versionId=str(int(stored.meta.versionId) + 1))
        self.tasks[task.id] = task
        return task.model_copy(deep=True)

    async def update_task_status(self, resource_id: str, status: TaskStatus) -> Task:
        task = await self.get_task(resource_id)
        task.status = status
        return await self.write_task(task)

    # The real client's read-decide-write (#204), run over this store's versions and conflicts, so
    # a test exercises the client's own handling rather than a copy of it.
    record_escalation_outcome = CommsLedgerClient.record_escalation_outcome
    _record_outcome = CommsLedgerClient._record_outcome

    async def search_on_call_roles(self, specialty_code: str | None = None):
        """Mirrors the real search's contract: `specialty` is a server-side token filter, so a
        role with NO specialty tag does not match a narrowed search."""
        self.on_call_searches.append(specialty_code)
        if not self.on_call:
            return []
        if specialty_code and specialty_code != self.on_call_specialty:
            return []
        return [PractitionerRole(
            id="role-oncall",
            practitioner=Reference(reference=self.on_call),
            code=[CodeableConcept(coding=[Coding(code="on-call")])],
        )]
