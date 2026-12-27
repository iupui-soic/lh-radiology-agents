"""The comms ledger: a FHIR R4 store for the *communication record* (#52, MR 2).

WHY THIS IS A SEPARATE STORE FROM fhir2
---------------------------------------
The Communications Agent has to answer two questions durably and forever: "did we tell someone?"
(`Communication`) and "did they acknowledge?" (`Task`, with the ack deadline on
`Task.restriction.period`). It also needs an on-call directory (`PractitionerRole`) to know WHO to
tell.

Our OpenMRS fhir2 implements none of those: no `Communication`, no `PractitionerRole` at any
version, and its `Task` has nowhere to put an ack deadline. So they cannot live there — and the
locked decision keeps fhir2 a READ-ONLY source of clinical context anyway. The writes therefore
land in a small, separate FHIR server (HAPI, `comms-ledger` in docker-compose), and CritCom's
clinical logic runs essentially as-built against it.

The split, and it is the whole point of this module:

    fhir2         READ-ONLY.  Patient / ServiceRequest / DiagnosticReport  -> Fhir2Client
    comms ledger  READ+WRITE. Communication / Task / Practitioner(Role)    -> CommsLedgerClient

Nothing here writes to fhir2, and nothing here is a source of clinical truth: a report's content
is always fetched from fhir2, never copied into the ledger. What the ledger stores is what WE did.

NO RETRIES HERE, on purpose. Every caller is a Temporal activity (see the escalation path in
orchestrator/activities.py), and Temporal owns the durable retry clock — a second retry layer
underneath it just multiplies attempts and hides failures from the workflow's history. Errors
propagate; the activity's RetryPolicy decides.

WRITES OVER A READ ARE CONDITIONAL (#199). A Task PUT carries If-Match on the version it was read
at, so a write that raced another writer (the escalation failing a Task while a physician
acknowledges it) comes back as LedgerConflict instead of silently replacing the other write. A
conflict is not a transport error: the caller reads again and decides again. complete_ack_task
does that itself, a bounded number of times.
"""
from __future__ import annotations

import os
import re
from typing import Any, Optional

import httpx

from .fhir_models import (
    Bundle,
    Communication,
    Extension,
    Practitioner,
    PractitionerRole,
    Task,
    TaskStatus,
)

# The on-call directory marks a role as reachable-right-now with this code. `search_on_call_roles`
# asks the server for it (`role=on-call`, a token match on PractitionerRole.code in any system) and
# checks it client-side as well, because a store that ignored the parameter would return every
# active role (#200).
ON_CALL_CODE = "on-call"

# A search that is still paging after this many pages is cut off with an error (#200).
MAX_PAGES = 50

# The ack Task's type (#79): one Task per critical result, owned by the physician who must
# acknowledge it. The comms agent opens them (tools.open_ack_task) and the worklist-api reads them
# (the ack page; the "My critical results" list, #161). One definition, so a search by type can
# never drift from what the producer writes.
TASK_TYPE_SYSTEM = "http://critcom/task-type"
ACK_TASK_CODE = "critical-result-ack"

# How many times a read-decide-write is tried again after a version conflict before giving up.
CONFLICT_ATTEMPTS = 3

# What an escalation did, recorded on the Task it marked FAILED (#204). FAILED alone says the
# deadline was missed, not that anyone was paged: the escalation marks the Task FAILED before it
# looks for on-call, and with nobody on call it pages nobody. The comms agent writes it and the ack
# page reads it. A Task without it, as every one written before #204, says nothing either way.
ESCALATION_OUTCOME_URL = "http://critcom/escalation-outcome"
ESCALATION_PAGED = "paged"
ESCALATION_NOBODY_PAGED = "nobody-paged"


def escalation_outcome(task: Task) -> str | None:
    """ESCALATION_PAGED or ESCALATION_NOBODY_PAGED as recorded on the Task (#204), else None."""
    for ext in task.extension:
        if ext.url == ESCALATION_OUTCOME_URL and ext.valueCode in (
                ESCALATION_PAGED, ESCALATION_NOBODY_PAGED):
            return ext.valueCode
    return None


# The finding's short label, kept on every Communication the comms agent writes (#199). payload[0]
# is what the recipient reads, and with the composer on it is prose written for that recipient.
# The chart entry and an escalation need the label itself, and so do the pages that name the
# finding (#241: the ack page and "My critical results"). The comms agent writes it and both sides
# read it through here, so the two cannot drift.
FINDING_LABEL_URL = "http://critcom/finding-label"
# How the message of an escalation starts: this, then the finding. The comms agent writes it
# (escalate_to_on_call). It says why the result reached on-call and is not part of the finding.
ESCALATED_MARK = "[ESCALATED] "


def finding_label(comm: Communication) -> str | None:
    """The finding's short label from a Communication, or None when it has none (one recorded
    before #199)."""
    for ext in comm.extension:
        if ext.url == FINDING_LABEL_URL and ext.valueString:
            return ext.valueString
    return None


def finding_to_show(comm: Communication) -> str | None:
    """The finding as a page names it (#241): the label, and not the message written around it.

    With the composer on, the message is a whole notification in markdown. A page that printed it
    as the finding showed its headings and its asterisks to the physician. An escalation's message
    is ESCALATED_MARK and the finding, and the mark is kept in front of the label. A Communication
    with no label (one recorded before #199) shows its message, as it did before.
    """
    message = comm.finding_summary
    label = finding_label(comm)
    if not label:
        return message
    escalated = (message or "").lstrip().upper().startswith(ESCALATED_MARK.strip())
    return f"{ESCALATED_MARK}{label}" if escalated else label


# How complete_ack_task, the only writer of Task.note, ends a note that carries the acknowledger's
# answer (#139): this, then the code of the button pressed on the ack page.
_DISPOSITION_SEP = "; disposition: "
_DISPOSITION_AT_END = re.compile(re.escape(_DISPOSITION_SEP) + r"([a-z]+(?:-[a-z]+)*)$")
# The one answer that leaves nothing to follow up: the result was expected and is being managed.
NO_ACTION_NEEDED = "already-known-no-action-needed"


def ack_disposition(task: Task) -> str | None:
    """What the acknowledger answered on the ack page (#139), as its code, else None: nobody
    acknowledged the Task, or somebody did without an answer. Read from the last note, the one the
    physician's inbox shows."""
    text = ((task.note or [{}])[-1] or {}).get("text") or ""
    found = _DISPOSITION_AT_END.search(text)
    return found.group(1) if found else None


class LedgerConflict(Exception):
    """The ledger refused a write because the resource changed after it was read (#199): the
    answer to a stale If-Match. Read it again and decide again; never write over the newer
    version."""


def _basic_auth_from_env() -> Optional[tuple[str, str]]:
    """(user, pass) for a secured ledger, or None for the unauthenticated compose default.

    A half-set pair is rejected loudly rather than silently downgraded to anonymous: a ledger that
    401s every write is a critical result that never got recorded, and the caller would only see
    an activity failure with no hint why (same reasoning as fhir2's, #53). Never logged.
    """
    user = os.environ.get("COMMS_LEDGER_USER")
    password = os.environ.get("COMMS_LEDGER_PASS")
    if bool(user) != bool(password):
        raise ValueError("COMMS_LEDGER_USER and COMMS_LEDGER_PASS must be set together")
    return (user, password) if user else None


def _dump(resource: Any) -> dict:
    """FHIR JSON for a model. by_alias so Task.for_ serializes as `for`; exclude_none so we never
    POST explicit nulls (HAPI rejects some, and a null is not the same as an absent element)."""
    return resource.model_dump(mode="json", exclude_none=True, by_alias=True)


class CommsLedgerClient:
    """FHIR R4 client for the comms ledger. Read+write — unlike Fhir2Client, that is the point."""

    def __init__(self, base_url: Optional[str] = None, timeout: float = 15.0):
        self.base_url = (
            base_url
            or os.environ.get("COMMS_LEDGER_BASE_URL", "http://comms-ledger:8080/fhir")
        ).rstrip("/")
        self._timeout = timeout
        self._auth = _basic_auth_from_env()

    # --- transport ------------------------------------------------------------------

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        # `path` is relative to the ledger, or a next-page link _get_all has checked is under it.
        page = path.startswith(f"{self.base_url}?")
        url = path if page else f"{self.base_url}/{path.lstrip('/')}"
        # A search (`Type`, or a page of one), not a read by id. HAPI answers a search it ran in the
        # last minute from that run's list of matches: a role switched on or off, or a new ack Task,
        # is missed for up to a minute. `no-cache` makes it run the search against the data (#207).
        search = page or "/" not in path.strip("/")
        headers = {"Cache-Control": "no-cache"} if search else None
        async with httpx.AsyncClient(timeout=self._timeout, auth=self._auth) as c:
            r = await c.get(url, params=params, headers=headers)
            r.raise_for_status()
            return r.json()

    async def _post(self, path: str, resource: dict, *, if_none_exist: str | None = None) -> dict:
        """POST a resource. `if_none_exist` (a search query, e.g. `identifier=sys|val`) makes it
        a FHIR conditional create: when a match already exists the server returns that one and
        creates nothing."""
        headers = {"If-None-Exist": if_none_exist} if if_none_exist else None
        async with httpx.AsyncClient(timeout=self._timeout, auth=self._auth) as c:
            r = await c.post(f"{self.base_url}/{path.lstrip('/')}", json=resource, headers=headers)
            r.raise_for_status()
            return r.json()

    async def _put(self, path: str, resource: dict, *, if_match: str | None = None) -> dict:
        """PUT a resource. `if_match` is the versionId it was read at: the server then refuses the
        write when a newer version exists, raised here as LedgerConflict. The FHIR spec answers
        that with 412; HAPI (the ledger's image, v7.4.0) answers 409, so both count."""
        headers = {"If-Match": f'W/"{if_match}"'} if if_match else None
        async with httpx.AsyncClient(timeout=self._timeout, auth=self._auth) as c:
            r = await c.put(f"{self.base_url}/{path.lstrip('/')}", json=resource, headers=headers)
            if if_match and r.status_code in (409, 412):
                raise LedgerConflict(f"{path} changed after version {if_match} was read")
            r.raise_for_status()
            return r.json()

    @staticmethod
    def _entries(bundle_json: dict) -> list[dict]:
        return [e.resource for e in Bundle.model_validate(bundle_json).entry if e.resource]

    async def _get_all(self, path: str, params: dict[str, Any] | None = None) -> dict:
        """Every page of a search, as one searchset Bundle (#200). The server answers a page at a
        time (HAPI's default is 20 rows) and links the next one; a reader that stops at the first
        page misses whatever is past it, an on-call radiologist included.

        The next link is server-written, so it is followed only when it is a page of this ledger
        (`<base_url>?...`); credentials never go anywhere else. A search still paging after
        MAX_PAGES pages is an error, not a partial answer."""
        entries: list[dict] = []
        target, query = path, params
        for _ in range(MAX_PAGES):
            bundle = await self._get(target, query)
            entries.extend(bundle.get("entry") or [])
            link = _next_link(bundle)
            if not link:
                return {"resourceType": "Bundle", "type": "searchset", "entry": entries}
            if not link.startswith(f"{self.base_url}?"):
                raise ValueError(f"next-page link outside the ledger at {self.base_url}: {link}")
            target, query = link, None
        raise RuntimeError(f"the {path} search was still paging after {MAX_PAGES} pages")

    # --- Communication: "we told someone" -------------------------------------------

    async def create_communication(self, comm: Communication, *,
                                   if_none_exist: str | None = None) -> Communication:
        once = {"if_none_exist": if_none_exist} if if_none_exist else {}
        return Communication.model_validate(await self._post("Communication", _dump(comm), **once))

    async def get_communication(self, resource_id: str) -> Communication:
        return Communication.model_validate(await self._get(f"Communication/{resource_id}"))

    async def search_communications(self, service_request_id: str) -> list[Communication]:
        """Every notification sent for one order — the precise audit key.

        Searches `based-on`, which is why Communication.basedOn is populated alongside `about`
        (`about` is not a default HAPI search parameter; see fhir_models.Communication).
        """
        bundle = await self._get_all("Communication", {
            "based-on": _ref("ServiceRequest", service_request_id), "_sort": "-sent"})
        return [Communication.model_validate(r) for r in self._entries(bundle)]

    async def search_communications_by_patient(self, patient_id: str) -> list[Communication]:
        bundle = await self._get_all("Communication", {
            "subject": _ref("Patient", patient_id), "_sort": "-sent"})
        return [Communication.model_validate(r) for r in self._entries(bundle)]

    async def search_communications_by_identifier(self, system: str,
                                                  value: str) -> list[Communication]:
        """One page: at most one Communication carries an identifier, because an escalation (#199)
        and a dispatch (#232) write it as a conditional create."""
        bundle = await self._get("Communication", {"identifier": f"{system}|{value}"})
        return [Communication.model_validate(r) for r in self._entries(bundle)]

    # --- Task: "did they acknowledge?" ----------------------------------------------

    async def create_task(self, task: Task, *, if_none_exist: str | None = None) -> Task:
        once = {"if_none_exist": if_none_exist} if if_none_exist else {}
        return Task.model_validate(await self._post("Task", _dump(task), **once))

    async def get_task(self, resource_id: str) -> Task:
        return Task.model_validate(await self._get(f"Task/{resource_id}"))

    async def write_task(self, task: Task) -> Task:
        """PUT back a Task read from the ledger, only if nobody wrote it since (#199): If-Match on
        the versionId it was read at. LedgerConflict when the ledger holds a newer version. A Task
        without a version (not read from the ledger) is written unconditionally, as before."""
        version = task.meta.versionId if task.meta else None
        guard = {"if_match": version} if version else {}
        return Task.model_validate(await self._put(f"Task/{task.id}", _dump(task), **guard))

    async def update_task_status(self, resource_id: str, status: TaskStatus) -> Task:
        """Read-modify-write: FHIR PUT replaces the whole resource, so the current one is fetched
        first. A blind PUT of a status-only body would silently drop `focus`, `owner`, and the ack
        deadline in `restriction` — i.e. destroy the open loop we are trying to close. The write
        is conditional on the version read (write_task): LedgerConflict if another write landed
        in between."""
        task = await self.get_task(resource_id)
        task.status = status
        return await self.write_task(task)

    async def complete_ack_task(self, resource_id: str, *, acknowledged_by: str,
                                at_iso: str, on_behalf_of: str | None = None,
                                late_deadline_iso: str | None = None,
                                disposition: str | None = None) -> Task:
        """Close the loop AND say who closed it (#79's explicit ack): a FHIR Annotation on
        `Task.note` naming the authenticated acknowledger, and status -> COMPLETED unless the loop
        already terminated. The note is the audit fact the plain status flip cannot carry —
        `Task.owner` stays the INTENDED recipient, so "sent to Dr A, acknowledged by Dr B" remains
        readable from one resource. Same read-modify-write rationale as update_task_status.

        `on_behalf_of` (#127): set when the acknowledger is NOT the Task's addressee. Both parties
        go in the note, because a covering physician acknowledging for the addressee is normal and
        the record has to show it happened rather than silently substituting one clinician for the
        other. Pass the addressee's reference/display; None means the acknowledger IS the owner.

        `late_deadline_iso` (#128): set when the ack arrives after `restriction.period.end`. The
        note then records the lateness AND the deadline it missed.

        `disposition` (#139): what the acknowledger says has been done so far, as the code the ack
        page validated. It only adds to the note and never touches the status, so every answer
        closes the loop the same way. None means no answer was recorded, and the note then says
        nothing about action.

        CONFLICTS (#199): the write is conditional on the version read. If another write landed
        in between, typically the escalation failing this Task, the Task is read again and the
        status rule below is applied to what is there now, up to CONFLICT_ATTEMPTS times.

        STATUS RULE, and the reason this method no longer just assigns COMPLETED: a Task the
        escalation already marked FAILED keeps that status. FAILED is the record that nobody
        acknowledged in time and that the result was escalated (whether anyone was paged is
        recorded beside it, #204); overwriting it to COMPLETED erased the
        miss and left the ledger reading like a clean in-time acknowledgement of a result that was
        actually missed (#128, reproduced live 2026-08-23). A late ack on a Task that has NOT yet
        escalated still completes: no second human was engaged, so there is no lapse to preserve,
        and the note carries the timing truth either way.
        """
        if late_deadline_iso:
            text = (f"late acknowledgement by {acknowledged_by}; deadline was "
                    f"{late_deadline_iso}")
        else:
            text = f"acknowledged by {acknowledged_by}"
        if on_behalf_of:
            text = f"{text} (on behalf of {on_behalf_of})"
        if disposition:
            text = f"{text}{_DISPOSITION_SEP}{disposition}"
        for _ in range(CONFLICT_ATTEMPTS - 1):
            try:
                return await self._close_ack_task(resource_id, text, at_iso)
            except LedgerConflict:
                pass  # another write landed in between: read it again and decide again
        return await self._close_ack_task(resource_id, text, at_iso)

    async def _close_ack_task(self, resource_id: str, text: str, at_iso: str) -> Task:
        """One read-decide-write of complete_ack_task; LedgerConflict if the Task moved on."""
        task = await self.get_task(resource_id)
        if task.status != TaskStatus.FAILED:
            task.status = TaskStatus.COMPLETED
        task.note = list(task.note) + [{"text": text, "time": at_iso}]
        return await self.write_task(task)

    async def record_escalation_outcome(self, resource_id: str, outcome: str) -> Task:
        """Say on a Task the escalation marked FAILED what it then did (#204): ESCALATION_PAGED or
        ESCALATION_NOBODY_PAGED. It replaces an earlier record, and is not written again when it
        is already there, so a retried escalation leaves one. Conditional on the version read,
        and tried again after a conflict, as complete_ack_task is."""
        for _ in range(CONFLICT_ATTEMPTS - 1):
            try:
                return await self._record_outcome(resource_id, outcome)
            except LedgerConflict:
                pass  # another write landed in between, typically a late ack: read it again
        return await self._record_outcome(resource_id, outcome)

    async def _record_outcome(self, resource_id: str, outcome: str) -> Task:
        task = await self.get_task(resource_id)
        if escalation_outcome(task) == outcome:
            return task
        task.extension = [e for e in task.extension if e.url != ESCALATION_OUTCOME_URL] + [
            Extension(url=ESCALATION_OUTCOME_URL, valueCode=outcome)]
        return await self.write_task(task)

    async def search_tasks_by_identifier(self, system: str, value: str) -> list[Task]:
        """One page: at most one Task carries an identifier, because an escalation (#199) and a
        dispatch (#232) write it as a conditional create."""
        bundle = await self._get("Task", {"identifier": f"{system}|{value}"})
        return [Task.model_validate(r) for r in self._entries(bundle)]

    async def search_tasks_for_communication(self, communication_id: str) -> list[Task]:
        bundle = await self._get_all("Task", {
            "focus": _ref("Communication", communication_id), "_sort": "-_lastUpdated"})
        return [Task.model_validate(r) for r in self._entries(bundle)]

    async def search_ack_tasks_for_owner(self, owner_ref: str, *, count: int = 100) -> list[Task]:
        """The critical-result ack Tasks addressed to one physician (#161), newest first.

        `owner_ref` is the reference the comms agent writes as `Task.owner`: `Practitioner/<the
        OpenMRS provider uuid>`. The ledger filters by owner AND by the ack type, so other
        physicians' Tasks and Tasks of any other kind are not even fetched. Callers still check
        the owner on what comes back: a store that ignored a search parameter would otherwise
        hand one physician everyone's results. Bounded at `count`, newest first."""
        if not owner_ref:
            return []
        bundle = await self._get("Task", {
            "owner": owner_ref,
            "code": f"{TASK_TYPE_SYSTEM}|{ACK_TASK_CODE}",
            "_sort": "-authored-on",
            "_count": str(count),
        })
        return [Task.model_validate(r) for r in self._entries(bundle)]

    # --- the on-call directory ------------------------------------------------------

    async def get_practitioner(self, resource_id: str) -> Practitioner:
        return Practitioner.model_validate(await self._get(f"Practitioner/{resource_id}"))

    async def get_practitioner_role(self, resource_id: str) -> PractitionerRole:
        return PractitionerRole.model_validate(await self._get(f"PractitionerRole/{resource_id}"))

    async def search_practitioner_roles(self, practitioner_id: str) -> list[PractitionerRole]:
        bundle = await self._get_all("PractitionerRole", {
            "practitioner": _ref("Practitioner", practitioner_id), "active": "true"})
        return [PractitionerRole.model_validate(r) for r in self._entries(bundle)]

    async def search_on_call_roles(self, specialty_code: str | None = None) -> list[PractitionerRole]:
        """Active roles currently tagged on-call, optionally narrowed to a specialty.

        `active=true`, `role=on-call` and `specialty` are pushed to the server, and the on-call
        code is checked client-side as well (see ON_CALL_CODE). Every page is read (#200): an
        on-call radiologist past the first page was invisible, and the result then read as
        "nobody on call". An empty result is a real answer -- nobody is on call -- and the caller
        must escalate rather than treat it as an error.
        """
        params: dict[str, Any] = {"active": "true", "role": ON_CALL_CODE}
        if specialty_code:
            params["specialty"] = specialty_code
        roles = [PractitionerRole.model_validate(r)
                 for r in self._entries(await self._get_all("PractitionerRole", params))]
        return [r for r in roles
                if any(c.code == ON_CALL_CODE for cc in r.code for c in cc.coding)]

    # --- audit ----------------------------------------------------------------------

    async def search_audit(self, service_request_id: str | None = None,
                           patient_id: str | None = None) -> dict[str, list[dict]]:
        """The full communication history for a case: every Communication and the Tasks hanging
        off each one. By order when we have it (precise), else by patient (broad)."""
        if service_request_id:
            comms = await self.search_communications(service_request_id)
        elif patient_id:
            comms = await self.search_communications_by_patient(patient_id)
        else:
            return {"communications": [], "tasks": []}

        tasks: list[dict] = []
        for c in comms:
            if c.id:
                tasks.extend(t.model_dump(mode="json") for t
                             in await self.search_tasks_for_communication(c.id))
        return {"communications": [c.model_dump(mode="json") for c in comms], "tasks": tasks}

    # --- seeding (fixtures / the compose demo) ---------------------------------------

    async def upsert(self, resource_type: str, resource_id: str, body: dict) -> dict:
        """PUT a resource at a known id (create-or-update). Used to seed the on-call directory."""
        return await self._put(f"{resource_type}/{resource_id}", body)


def _next_link(bundle: dict) -> Optional[str]:
    """The Bundle's `next` page link, if the server paged the result."""
    for link in bundle.get("link") or []:
        if isinstance(link, dict) and link.get("relation") == "next":
            return link.get("url") or None
    return None


def _ref(resource_type: str, id_or_ref: str) -> str:
    """Accept either a bare id ('123') or an already-qualified reference ('Patient/123')."""
    return id_or_ref if "/" in id_or_ref else f"{resource_type}/{id_or_ref}"
