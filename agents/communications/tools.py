"""CritCom's clinical tools, ported onto the two-store split (#52, MR 3). Owner: Pranathi (lead).

CritCom's originals each open their own FHIR client against ONE server. Ours cannot: clinical
context is read from fhir2 (read-only) and the communication record is written to the comms
ledger (see radagent_common/comms_ledger.py for why). So every tool here takes its clients as
arguments -- which also makes them trivially fake-able in tests, with no network and no monkey-
patching of module globals.

ONE DELIBERATE DEVIATION FROM CRITCOM, and it is the important one:

CritCom resolves the ordering physician by dereferencing `ServiceRequest.requester` into a
`Practitioner` on the same server. We do NOT dereference it. The order lives in fhir2 and the
on-call directory lives in the ledger, so following that reference would mean reading a
practitioner out of fhir2 and hoping the ids line up across two stores. Instead the requester
reference is carried VERBATIM onto `Communication.recipient` and `Task.owner`: a FHIR reference is
already a stable identifier, and nothing in v1 needs the practitioner's name or phone number --
recording who was notified does not require dialling them. Real delivery (M3) is where contact
details are needed, and by then the deployment has told us which directory to dial from.

The on-call provider is different: `PractitionerRole` does not exist in fhir2 at any version, so
the on-call directory is ledger-native and IS dereferenced there.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from radagent_common.comms_ledger import ACK_TASK_CODE as _ACK_TASK_CODE
from radagent_common.comms_ledger import TASK_TYPE_SYSTEM as _TASK_TYPE_SYSTEM
from radagent_common.comms_ledger import CONFLICT_ATTEMPTS, CommsLedgerClient, LedgerConflict
from radagent_common.comms_ledger import ESCALATION_NOBODY_PAGED, ESCALATION_PAGED, escalation_outcome
from radagent_common.fhir_client import Fhir2Client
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

from routing import FALLBACK_ANY_ON_CALL, FALLBACK_NONE

_log = logging.getLogger("agents.communications.tools")

_ACR_SYSTEM = "http://critcom/acr-category"
# _TASK_TYPE_SYSTEM and _ACK_TASK_CODE are imported from radagent_common.comms_ledger, so the
# worklist-api's search for ack Tasks (#161) and this agent's writes share one definition.
_ROUTING_SYSTEM = "http://critcom/routing"
OUT_OF_SPECIALTY_CODE = "out-of-specialty"
# The finding's short label, kept on every Communication (#199). payload[0] is what the recipient
# reads, and with the composer on it is prose written for that recipient; the chart entry and an
# escalation need the label itself.
FINDING_LABEL_URL = "http://critcom/finding-label"
# The identifier on the Communication and Task an escalation opens, valued with the id of the
# overdue Task it escalated (#199). A retried escalation finds them by it instead of paging again.
ESCALATION_OF_SYSTEM = "http://critcom/escalation-of"
# The same for a first dispatch, valued with the key the workflow gave it (#232).
DISPATCH_KEY_SYSTEM = "http://critcom/dispatch-key"
# Either status means the recipient acknowledged; ack_state reports both as COMPLETED.
_ACKNOWLEDGED = (TaskStatus.COMPLETED, TaskStatus.ACCEPTED)


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def finding_label(comm: Communication) -> str | None:
    """The finding's short label from a Communication, or None when it has none (one recorded
    before #199)."""
    for ext in comm.extension:
        if ext.url == FINDING_LABEL_URL and ext.valueString:
            return ext.valueString
    return None


def _once(escalation_of: str | None, dispatch_key: str | None) -> tuple[list[Identifier], dict]:
    """The identifier that marks what one escalation (#199) or one dispatch (#232) writes, and the
    matching conditional-create argument: none of either when there is nothing to mark it with."""
    system, value = ((ESCALATION_OF_SYSTEM, escalation_of) if escalation_of
                     else (DISPATCH_KEY_SYSTEM, dispatch_key))
    if not value:
        return [], {}
    query = urlencode({"identifier": f"{system}|{value}"})
    return [Identifier(system=system, value=value)], {"if_none_exist": query}


async def dispatched_before(ledger: CommsLedgerClient, dispatch_key: str | None) -> Communication | None:
    """The Communication an earlier try of the same dispatch recorded, or None (#232)."""
    if not dispatch_key:
        return None
    found = await ledger.search_communications_by_identifier(DISPATCH_KEY_SYSTEM, dispatch_key)
    return found[0] if found else None


async def resolve_ordering_provider(fhir: Fhir2Client, service_request_ref: str) -> str | None:
    """The reference of the physician who ordered the study -- our notification recipient.

    Returned as an opaque FHIR reference (e.g. 'Practitioner/123'), NOT dereferenced; see the
    module docstring. None when the order is missing or carries no requester, which is a real
    outcome on a study ingested with an unresolved order (#11) -- the caller falls back to on-call
    rather than dropping the notification.
    """
    if not service_request_ref:
        return None
    order = await fhir.get_service_request(service_request_ref)
    if order is None or order.requester is None:
        return None
    return order.requester.reference


@dataclass(frozen=True)
class OnCallResolution:
    """Who the on-call search found, and whether they were the second choice.

    `reference` is None when nobody eligible is on call. `out_of_specialty` is True only when a
    specialty was requested, nobody tagged for it was on call, and the any-on-call fallback found
    someone else -- the fact the dispatch record must carry (#58)."""
    reference: str | None
    out_of_specialty: bool = False


def _first_practitioner(roles) -> str | None:
    for role in roles:
        if role.practitioner and role.practitioner.reference:
            return role.practitioner.reference
    return None


async def resolve_on_call_provider(
    ledger: CommsLedgerClient,
    *,
    specialty: str | None = None,
    fallback: str = FALLBACK_ANY_ON_CALL,
) -> OnCallResolution:
    """Whoever is on call right now, from the ledger's directory.

    With a `specialty` the search is narrowed to roles tagged for it (#58): a critical
    intracranial finding should page neuro call, not whoever the directory lists first. When
    nobody in that specialty is on call, `fallback` picks the failure direction --
    FALLBACK_ANY_ON_CALL re-searches unnarrowed and marks the result out-of-specialty;
    FALLBACK_NONE resolves nobody, so the caller reports the miss honestly instead of paging out
    of specialty. Nothing downstream re-pages in response to that miss: the sign-off ladder
    (#29) pages only at the post-sign verification hold, decoupled from dispatch, so under
    FALLBACK_NONE a miss is only as loud as its log line and the workflow's record.

    A None reference is a real answer, not an error: the caller must surface it (an
    unescalatable critical result is exactly the thing a human has to hear about) rather than
    treat an empty directory as a delivered page.
    """
    if specialty:
        ref = _first_practitioner(await ledger.search_on_call_roles(specialty_code=specialty))
        if ref:
            return OnCallResolution(ref)
        if fallback == FALLBACK_NONE:
            return OnCallResolution(None)
        ref = _first_practitioner(await ledger.search_on_call_roles())
        return OnCallResolution(ref, out_of_specialty=ref is not None)
    return OnCallResolution(_first_practitioner(await ledger.search_on_call_roles()))


async def dispatch_communication(
    ledger: CommsLedgerClient,
    *,
    patient_ref: str,
    service_request_ref: str,
    recipient_ref: str,
    acr_category: str,
    finding: str,
    out_of_specialty: bool = False,
    label: str | None = None,
    escalation_of: str | None = None,
    dispatch_key: str | None = None,
) -> Communication:
    """Record that a critical result was communicated. This is the durable "we told someone".

    `out_of_specialty` stamps the record when the recipient was the any-on-call fallback rather
    than the study's own specialty rota (#58) -- the audit trail must say the page landed on the
    wrong someone, or a chart review reads it as a properly-routed communication.

    `label` is kept beside the message (#199, FINDING_LABEL_URL). `escalation_of` marks the
    Communication as the escalation of that Task, and makes the write a conditional create, so
    a second attempt gets the first one back instead of a second page. `dispatch_key` does the
    same for a first dispatch (#232)."""
    category = [CodeableConcept(
        coding=[Coding(system=_ACR_SYSTEM, code=acr_category)], text=acr_category)]
    if out_of_specialty:
        # Appended, never first: readers (including _escalate's category re-derive) take the ACR
        # category from category[0].
        category.append(CodeableConcept(
            coding=[Coding(system=_ROUTING_SYSTEM, code=OUT_OF_SPECIALTY_CODE)],
            text="recipient was not on call for the study's specialty"))
    comm = Communication(
        status=CommunicationStatus.IN_PROGRESS,
        category=category,
        subject=Reference(reference=patient_ref),
        # basedOn is the searchable link (`based-on`); about is the topical twin. See fhir_models.
        basedOn=[Reference(reference=service_request_ref)],
        about=[Reference(reference=service_request_ref)],
        recipient=[Reference(reference=recipient_ref)],
        sent=_now(),
        payload=[CommunicationPayload(contentString=finding)],
        extension=[Extension(url=FINDING_LABEL_URL, valueString=label)] if label else [],
    )
    comm.identifier, once = _once(escalation_of, dispatch_key)
    created = await ledger.create_communication(comm, **once)
    _log.info("communication %s recorded for %s (%s)", created.id, service_request_ref, acr_category)
    return created


async def deliver_critical_result_to_chart(
    fhir: Fhir2Client,
    *,
    patient_ref: str,
    service_request_ref: str,
    finding: str,
    accession: str,
    ack_task_id: str,
    sent_iso: str,
) -> str:
    """The ehr-inbox channel's status for a CRITICAL result: really deliver the notification into
    the chart when the #79 write is enabled, and report what actually happened.

    Flag off (the default): no I/O, returns "SENT" -- the stubbed v1 claim, byte-identical to the
    pre-#79 behaviour. Flag on: "SENT" only when the Observation write landed, "FAILED" (plus an
    exception log) when it raised. EVERY exception is swallowed here, deliberately including the
    transport refusal the Orthanc SC write re-raises: by this point the ledger Communication and
    ack Task exist, so raising would fail the whole dispatch activity, and Temporal would retry it
    for as long as the chart cannot be written, with nobody watching the Task's deadline. A
    misconfigured deployment still surfaces -- every critical dispatch logs the exception and
    records the FAILED channel result.
    """
    try:
        # `service_request_ref` is for the log lines only: live fhir2 cannot take an Observation
        # basedOn (translator NPE, see write_critical_result_notification), so the chart entry
        # correlates by accession + ack-task marker instead.
        obs_id = await fhir.write_critical_result_notification(
            patient_ref=patient_ref,
            finding=finding,
            accession=accession,
            ack_task_id=ack_task_id,
            sent_iso=sent_iso,
        )
    except Exception:
        _log.exception(
            "ehr-inbox chart write failed for %s; the page and the ledger record stand",
            service_request_ref)
        return "FAILED"
    if obs_id:
        _log.info("critical-result notification Observation/%s written for %s",
                  obs_id, service_request_ref)
    return "SENT"


async def open_ack_task(
    ledger: CommsLedgerClient,
    *,
    communication_ref: str,
    patient_ref: str,
    owner_ref: str,
    ack_minutes: int,
    escalation_of: str | None = None,
    dispatch_key: str | None = None,
) -> tuple[Task, datetime]:
    """Open the ack clock: a Task the recipient must complete, with the deadline on its
    restriction period. Returns (task, deadline) -- the orchestrator holds the durable timer
    against that deadline (MR 4); this agent never self-fires. `escalation_of` and
    `dispatch_key`: as in dispatch_communication."""
    now = _now()
    deadline = now + timedelta(minutes=ack_minutes)
    task = Task(
        status=TaskStatus.REQUESTED,
        intent="order",
        priority="stat",
        code=CodeableConcept(
            coding=[Coding(system=_TASK_TYPE_SYSTEM, code=_ACK_TASK_CODE)],
            text="Critical result acknowledgment"),
        focus=Reference(reference=communication_ref),
        for_=Reference(reference=patient_ref),
        authoredOn=now,
        lastModified=now,
        owner=Reference(reference=owner_ref),
        restriction=TaskRestriction(repetitions=1, period=Period(start=now, end=deadline)),
    )
    task.identifier, once = _once(escalation_of, dispatch_key)
    created = await ledger.create_task(task, **once)
    if once and _deadline(created):
        # A retry's conditional create hands back the first attempt's Task: its deadline is the
        # one the ledger holds, not this attempt's clock.
        deadline = _deadline(created)
    _log.info("ack task %s opened, due %s", created.id, deadline.isoformat())
    return created, deadline


def _deadline(task: Task) -> datetime | None:
    period = task.restriction.period if task.restriction else None
    return period.end if period else None


def ack_state(task: Task, now: datetime | None = None) -> tuple[str, datetime | None, bool]:
    """(ackStatus, deadline, overdue) for a Task -- three of the comms.checkAck contract's fields.

    ACCEPTED counts as acknowledged alongside COMPLETED: a physician whose system marks the task
    accepted has seen it, and treating that as unacknowledged would escalate a result that already
    landed. A task past its deadline that is neither is OVERDUE -- the trigger for comms.escalate.
    """
    now = now or _now()
    deadline = _deadline(task)
    if task.status in _ACKNOWLEDGED:
        return "COMPLETED", deadline, False
    overdue = deadline is not None and now > deadline
    return ("OVERDUE" if overdue else "REQUESTED"), deadline, overdue


async def _fail_unless_acknowledged(ledger: CommsLedgerClient, task_id: str) -> bool:
    """Mark the overdue Task FAILED unless it was acknowledged after the workflow's last check
    (#199). False when it was: there is nothing to escalate. True when the Task is FAILED now, by
    this call or by an earlier attempt of the same escalation. The write is conditional on the
    version read, so an acknowledgement that lands in between is read and kept, not overwritten."""
    for _ in range(CONFLICT_ATTEMPTS - 1):
        try:
            return await _fail_once(ledger, task_id)
        except LedgerConflict:
            pass  # another write landed in between: read the Task again and decide again
    return await _fail_once(ledger, task_id)


async def _fail_once(ledger: CommsLedgerClient, task_id: str) -> bool:
    task = await ledger.get_task(task_id)
    if task.status in _ACKNOWLEDGED:
        return False
    if task.status is not TaskStatus.FAILED:
        task.status = TaskStatus.FAILED
        await ledger.write_task(task)
    return True


async def _record_escalation(ledger: CommsLedgerClient, task_id: str, outcome: str) -> None:
    """Say on the FAILED Task whether this escalation paged anyone (#204), so the ack page says
    on-call has been paged only when it was. Best-effort: without the record the page says nothing
    about on-call, which is true either way, and a failed write must not cost the page itself."""
    try:
        await ledger.record_escalation_outcome(task_id, outcome)
    except Exception:  # noqa: BLE001 - see above; logged, never raised
        _log.warning("could not record %s on %s", outcome, task_id, exc_info=True)


async def fail_if_overdue(ledger: CommsLedgerClient, task_id: str) -> None:
    """Record a missed deadline on the last Task of an acknowledgement loop: FAILED, and that nobody
    else was paged. An escalation does this for every Task before it, and none follows this one, so
    it stayed `requested` for good and read as a clock that still runs.

    A Task that was acknowledged, is not overdue yet, or already says what its escalation did is
    left as it is, so running this twice changes nothing."""
    task = await ledger.get_task(task_id)
    if not ack_state(task)[2] or escalation_outcome(task) is not None:
        return
    if await _fail_unless_acknowledged(ledger, task_id):
        await _record_escalation(ledger, task_id, ESCALATION_NOBODY_PAGED)


def _is_out_of_specialty(comm: Communication) -> bool:
    return any(c.system == _ROUTING_SYSTEM and c.code == OUT_OF_SPECIALTY_CODE
               for cc in comm.category for c in cc.coding)


async def escalate_to_on_call(
    ledger: CommsLedgerClient,
    *,
    overdue_task_id: str,
    patient_ref: str,
    service_request_ref: str,
    acr_category: str,
    finding: str,
    ack_minutes: int,
    specialty: str | None = None,
    fallback: str = FALLBACK_ANY_ON_CALL,
    label: str | None = None,
) -> dict:
    """Nobody acknowledged. Fail the open loop, find the on-call provider, and open a new one.

    The original Task is marked FAILED rather than left hanging, so the ledger says plainly that
    this loop was never closed by its intended recipient -- that is the audit fact a chart review
    needs. The FAILED Task then also says whether this escalation paged anyone (#204).
    `specialty`/`fallback` route the on-call search the same way dispatch's fallback does
    (#58). Returns a dict shaped for the comms.escalate contract.

    Safe to run twice (#199). A Task acknowledged since the workflow's check is left as it is and
    nobody is paged. The Communication and Task opened here carry the overdue Task's id
    (ESCALATION_OF_SYSTEM), so a retried escalation finds what an earlier attempt opened and
    returns it: one page, one open Task. HAPI can answer the retry's search from its search
    cache, for up to a minute, as if nothing were there; the conditional creates then hand the
    first Communication and Task back, with the Task's deadline. `label` goes on the new
    Communication, as on dispatch's.
    """
    if not await _fail_unless_acknowledged(ledger, overdue_task_id):
        _log.info("%s was acknowledged before the escalation ran; nobody paged", overdue_task_id)
        return {"escalated": False,
                "reason": "acknowledged before the escalation ran; nobody was paged"}

    earlier = await ledger.search_communications_by_identifier(
        ESCALATION_OF_SYSTEM, overdue_task_id)
    if earlier:
        # An earlier attempt of this escalation already paged: keep its recipient, page nobody.
        comm = earlier[0]
        on_call_ref = comm.recipient[0].reference
        out_of_specialty = _is_out_of_specialty(comm)
        _log.warning("%s was already escalated (Communication/%s); not paging again",
                     overdue_task_id, comm.id)
    else:
        resolution = await resolve_on_call_provider(ledger, specialty=specialty, fallback=fallback)
        on_call_ref = resolution.reference
        if not on_call_ref:
            # An unescalatable critical result. Say so loudly and truthfully rather than reporting
            # a page nobody received -- and say WHICH miss it was: "the policy chose not to page
            # out of specialty" and "the directory is empty" are different audit facts.
            if specialty and fallback == FALLBACK_NONE:
                reason = (f"nobody is on call for '{specialty}' and the routing policy "
                          "(outOfSpecialtyFallback: none) does not page out of specialty")
            else:
                reason = "no on-call provider is configured in the ledger"
            _log.error("%s; %s cannot be escalated", reason, overdue_task_id)
            await _record_escalation(ledger, overdue_task_id, ESCALATION_NOBODY_PAGED)
            return {"escalated": False, "reason": reason}
        out_of_specialty = resolution.out_of_specialty
        comm = await dispatch_communication(
            ledger,
            patient_ref=patient_ref,
            service_request_ref=service_request_ref,
            recipient_ref=on_call_ref,
            acr_category=acr_category,
            finding=f"[ESCALATED] {finding}",
            out_of_specialty=out_of_specialty,
            label=label,
            escalation_of=overdue_task_id,
        )
    await _record_escalation(ledger, overdue_task_id, ESCALATION_PAGED)

    opened = await ledger.search_tasks_by_identifier(ESCALATION_OF_SYSTEM, overdue_task_id)
    if opened and _deadline(opened[0]):
        task, deadline = opened[0], _deadline(opened[0])
    else:
        task, deadline = await open_ack_task(
            ledger,
            communication_ref=f"Communication/{comm.id}",
            patient_ref=patient_ref,
            owner_ref=on_call_ref,
            ack_minutes=ack_minutes,
            escalation_of=overdue_task_id,
        )
    reason = f"no acknowledgement before the deadline; escalated to {on_call_ref}"
    if out_of_specialty:
        reason += f" (out of specialty: nobody on call for '{specialty}')"
    return {
        "escalated": True,
        "newCommunicationId": comm.id or "",
        "newTaskId": task.id or "",
        "newDeadline": deadline.isoformat(),
        "reason": reason,
    }
