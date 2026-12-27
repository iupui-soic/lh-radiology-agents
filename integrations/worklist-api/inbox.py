"""'My critical results' for the signed-in referring physician (#161).

A referring physician's OpenMRS home page says only "Welcome", and the one place a critical result
shows is the Overview tab of that patient's chart (#156). This is the list to come back to: every
critical result addressed to the physician who is signed in, unacknowledged first with the time
left, and each row opening that result's acknowledgement page.

Served under /openmrs/ (the front door strips the prefix, as for the ack route) so the OpenMRS
session cookie arrives. Four rules, each pinned by tests/test_inbox.py:

1. Whose results comes from the session, never from the request. The routes take no physician
   parameter at all: the ledger is searched for the Provider the session belongs to, and every Task
   that comes back is checked against that Provider again before it is shown or counted. A physician
   never sees another physician's results, even from a ledger that ignored the owner filter.
2. No second sign-in and no browser login box. Without a live OpenMRS session the page points to
   the OpenMRS login, and the summary answers 401 with no Basic challenge.
3. The ledger keeps references only. Patient and exam are read from OpenMRS AS the physician, with
   their own session, so the page shows nothing they could not already open in the RIS. fhir2's
   ServiceRequest carries no accession (see radagent_common.openmrs_rest), so the order is read
   from the radiology module's REST view: same server, same session, same privileges. A read that
   fails costs the row its label, never the list.
4. It changes nothing. Both routes are GETs; acknowledging stays on the ack page, behind its signed
   link and its button.

A radiologist finds the reports they signed that verification is holding here too (#227, see
held_reports.py): the same session, the same rules, a list of its own above the critical results.

GET /inbox          the lists: HTML, or JSON for the RIS module's own page (#222, module_pages.py)
GET /inbox/summary  {"unacknowledged": n, "escalated": m, "held": k}: counts only, for the OpenMRS
                    home banner and the header link (lh-radiology), never a name. `held` is null
                    when it could not be checked
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Optional
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from radagent_common.ack_link import ack_secret, sign_ack_task
from radagent_common.comms_ledger import ACK_TASK_CODE, TASK_TYPE_SYSTEM, finding_to_show
from radagent_common.fhir_client import _critical_notification_concept
from radagent_common.fhir_models import Task, TaskStatus
from radagent_common.openmrs_rest import rest_base_url

from ack import _ACK_NOTE_PREFIXES, _ACKED, _DISPOSITIONS, Caller, OpenmrsIdentity, Proof
from held_reports import HeldReport, HeldReports
from module_pages import goes_to_the_module, to_list_page, wants_json
from page_headers import PAGE_HEADERS

_log = logging.getLogger("worklist-api.inbox")

# Acknowledged results stay on the list this long, so "did I answer that one?" has an answer.
RECENT_ACK_DAYS = 30
# Fixed strings, never built from the request, so the page cannot be made to send anyone
# elsewhere. The sign-in goes through the viewer sign-in bridge (viewer_sign_in.sign_in_url, pinned
# by a test), so the physician comes back to this list. The other two are relative: served at
# /openmrs/inbox, they resolve to /openmrs/index.htm and /openmrs/ack/<task>.
_LOGIN_HREF = "/openmrs/viewer-session?next=%2Fopenmrs%2Finbox"
_HOME_HREF = "index.htm"
_HEADERS = PAGE_HEADERS  # shared with the ack page and the viewer sign-in (#191)
# `_ACK_NOTE_PREFIXES` (imported from ack, one definition for both): what complete_ack_task writes.
# An escalated Task keeps its FAILED status when it is acknowledged later, so the note, not the
# status, says it was acknowledged.
_DISPOSITION_SEP = "; disposition: "
_TRAILING_UUID = re.compile(r"\s*\([0-9a-fA-F-]{36}\)")
_DEADLINE_CLAUSE = re.compile(r"; deadline was \S+")
_READ_CONCURRENCY = 6
_NO_PATIENT = "Patient record not available to you"
_H2_STYLE = "font-size:1.1em;margin-top:1.5em"


_ACK_TASK_SEGMENT = "ack task "   # radagent_common.fhir_client._ack_task_marker


class RecordReader:
    """Patient and order labels, read from OpenMRS AS THE PHYSICIAN (rule 3). None on any failure:
    a label decorates a row that is already right without it."""

    def __init__(self, base_url: Optional[str] = None, timeout: float = 8.0):
        # The same OpenMRS REST base the ack page's identity uses (OpenmrsIdentity).
        self.base_url = (base_url or rest_base_url()).rstrip("/")
        self._timeout = timeout

    async def _get(self, path: str, rep: str, proof: Proof,
                   params: Optional[dict] = None) -> Optional[dict]:
        try:
            async with httpx.AsyncClient(timeout=self._timeout, cookies=proof.cookies or {},
                                         auth=proof.auth) as c:
                r = await c.get(f"{self.base_url}/{path}", params={"v": rep, **(params or {})})
            return r.json() if r.status_code == 200 else None
        except Exception:  # noqa: BLE001 - a label is garnish; the list must not depend on it
            _log.debug("could not read a %s label for the inbox", path.split("/")[0], exc_info=True)
            return None

    async def patient_label(self, patient_uuid: str, proof: Proof) -> Optional[str]:
        """OpenMRS's own display, "<identifier> - <name>"."""
        if not patient_uuid:
            return None
        body = await self._get(f"patient/{patient_uuid}", "custom:(display)", proof) or {}
        return (body.get("display") or "").strip() or None

    async def can_read_patient(self, patient_uuid: str, proof: Proof) -> bool:
        """True only when OpenMRS hands this patient to the caller's own session (#156). Any
        failure is False: the chart's acknowledgement state is answered only for a chart the
        caller can already open."""
        if not patient_uuid:
            return False
        body = await self._get(f"patient/{patient_uuid}", "custom:(uuid)", proof) or {}
        return str(body.get("uuid") or "").lower() == patient_uuid.lower()

    async def notification_task_ids(self, patient_uuid: str, proof: Proof) -> Optional[set[str]]:
        """The ack Task ids that this patient's critical-result notifications name, read with the
        caller's own session and the query the chart's box uses (#156). A value reads "<finding> |
        accession <n> | ack task <id> | ack link: <url>", and as in the box only a segment after
        the first can name the Task. None when OpenMRS gives no answer."""
        if not patient_uuid:
            return None
        body = await self._get("obs", "custom:(value)", proof, {
            "patient": patient_uuid, "concept": _critical_notification_concept()})
        if not isinstance(body, dict):
            return None
        named: set[str] = set()
        for obs in body.get("results") or []:
            value = obs.get("value") if isinstance(obs, dict) else None
            if isinstance(value, str):
                named.update(segment[len(_ACK_TASK_SEGMENT):]
                             for segment in value.split(" | ")[1:]
                             if segment.startswith(_ACK_TASK_SEGMENT))
        return named

    async def order_label(self, order_uuid: str, proof: Proof) -> tuple[Optional[str], Optional[str]]:
        """(exam, accession) from the radiology order the ServiceRequest id names."""
        if not order_uuid:
            return None, None
        body = await self._get(f"radiologyorder/{order_uuid}",
                               "custom:(accessionNumber,concept:(display))", proof) or {}
        exam = ((body.get("concept") or {}).get("display") or "").strip() or None
        accession = (body.get("accessionNumber") or "").strip() or None
        return exam, accession

    async def order_patient(self, order_uuid: str, proof: Proof) -> Optional[str]:
        """The patient of an order, "<identifier> - <name>": a report on hold is known by its order
        alone (#227)."""
        if not order_uuid:
            return None
        body = await self._get(f"radiologyorder/{order_uuid}",
                               "custom:(patient:(display))", proof) or {}
        return ((body.get("patient") or {}).get("display") or "").strip() or None

    async def signer(self, accession: str, proof: Proof) -> Optional[tuple[str, str]]:
        """(Provider uuid of who signed, order uuid) for the signed report on this accession number
        (#227). None is an answer: the RIS has no signed report there that this caller may read.
        No answer raises, unlike the labels above, because it must not read as "nobody"."""
        async with httpx.AsyncClient(timeout=self._timeout, cookies=proof.cookies or {},
                                     auth=proof.auth) as c:
            async def ask(path: str, rep: str, **params) -> dict:
                r = await c.get(f"{self.base_url}/{path}", params={"v": rep, **params})
                if r.status_code in (403, 404):     # signed in, but not for this caller, or gone
                    return {}
                r.raise_for_status()
                return r.json()

            found = await ask("radiologyorder", "custom:(uuid,accessionNumber,report)",
                              accessionNumber=accession)
            for order in found.get("results") or []:
                report = order.get("report") or {}
                if order.get("accessionNumber") != accession or report.get("status") != "COMPLETED":
                    continue
                body = await ask(f"radiologyreport/{report['uuid']}",
                                 "custom:(principalResultsInterpreter:(uuid))")
                signer = (body.get("principalResultsInterpreter") or {}).get("uuid")
                if signer:
                    return signer, order["uuid"]
        return None


class HeldRow(NamedTuple):
    patient: str
    exam: str
    since: Optional[datetime]
    workflow_id: str                  # names the study page (#160)


class Row(NamedTuple):
    task_id: str
    patient: str
    exam: str
    finding: str
    sent: Optional[datetime]
    state: str                        # "open" | "escalated" | "acknowledged"
    status: str                       # the words for the state
    deadline: Optional[datetime]
    acknowledged_at: Optional[datetime]
    link: Optional[str]               # the signed ack link; None when the ack surface is off


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _parse_time(value) -> Optional[datetime]:
    try:
        return _aware(datetime.fromisoformat(str(value)))
    except (TypeError, ValueError):
        return None


def _ref_id(ref) -> str:
    reference = getattr(ref, "reference", None) or ""
    return reference.rsplit("/", 1)[-1] if reference else ""


def _is_ack_task(task: Task) -> bool:
    coding = getattr(getattr(task, "code", None), "coding", None) or []
    return any(c.system == TASK_TYPE_SYSTEM and c.code == ACK_TASK_CODE for c in coding)


def _ack_note(task: Task) -> Optional[dict]:
    for note in reversed(task.note or []):
        if ((note or {}).get("text") or "").startswith(_ACK_NOTE_PREFIXES):
            return note
    return None


def _duration(delta: timedelta) -> str:
    minutes = max(0, round(delta.total_seconds() / 60))
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def _deadline(task: Task) -> Optional[datetime]:
    period = getattr(getattr(task, "restriction", None), "period", None)
    return _aware(getattr(period, "end", None))


def assess(task: Task, now: datetime) -> tuple[str, str, Optional[datetime]]:
    """(state, words, acknowledged_at) for one ack Task. Pure: the page, the summary and the
    tests all read state from here."""
    deadline = _deadline(task)
    escalated = task.status == TaskStatus.FAILED
    note = _ack_note(task)
    if task.status in _ACKED or note is not None:
        text = (note or {}).get("text") or "acknowledged"
        who, _, code = text.partition(_DISPOSITION_SEP)
        who = _DEADLINE_CLAUSE.sub("", _TRAILING_UUID.sub("", who))
        words = who[:1].upper() + who[1:]
        if code:
            words += f". {_DISPOSITIONS.get(code.strip(), code.strip())}"
        at = _parse_time((note or {}).get("time")) or _aware(task.lastModified)
        return "acknowledged", words, at
    if escalated:
        # Not "on-call was paged": the Task is marked FAILED before on-call is looked for, and with
        # nobody on call nobody is paged (#156).
        words = "Not acknowledged in time"
        if deadline is not None and now > deadline:
            words += f" (overdue by {_duration(now - deadline)})"
        return "escalated", words, None
    if deadline is None:
        return "open", "Awaiting acknowledgement", None
    if now > deadline:
        return "open", f"Overdue by {_duration(now - deadline)}", None
    return "open", f"Due in {_duration(deadline - now)}", None


def _exam_text(exam: Optional[str], accession: Optional[str]) -> str:
    return " / ".join(x for x in (exam, f"accession {accession}" if accession else None) if x)


def _sort_key(row: Row):
    if row.state != "acknowledged":
        # Most urgent first: an overdue or escalated result sorts above one with time left.
        return (0, row.deadline or datetime.max.replace(tzinfo=timezone.utc))
    at = row.acknowledged_at or datetime.min.replace(tzinfo=timezone.utc)
    return (1, -at.timestamp())


def create_inbox_router(ledger, identity: OpenmrsIdentity, records: RecordReader,
                        held: HeldReports) -> APIRouter:
    router = APIRouter()

    async def _caller(request: Request) -> tuple[Optional[Caller], Proof]:
        # Rule 2: the existing OpenMRS session or nothing. Never a Basic challenge from here.
        jsessionid = request.cookies.get("JSESSIONID", "")
        if not jsessionid:
            return None, Proof()
        caller = await identity.whoami_session(jsessionid)
        return (caller, Proof(cookies={"JSESSIONID": jsessionid})) if caller else (None, Proof())

    async def _my_tasks(caller: Caller) -> list[Task]:
        """Rule 1: searched for, AND re-checked against, the session's own Provider."""
        owner = f"Practitioner/{caller.provider_uuid}"
        tasks = await ledger.search_ack_tasks_for_owner(owner)
        mine = [t for t in tasks
                if getattr(getattr(t, "owner", None), "reference", None) == owner and _is_ack_task(t)]
        if len(mine) != len(tasks):
            _log.warning("inbox: the ledger returned %d Task(s) not addressed to the signed-in "
                         "provider or not ack Tasks; not shown", len(tasks) - len(mine))
        return mine

    async def _row(task: Task, proof: Proof, now: datetime) -> Optional[Row]:
        state, words, acknowledged_at = assess(task, now)
        if (state == "acknowledged" and acknowledged_at is not None
                and now - acknowledged_at > timedelta(days=RECENT_ACK_DAYS)):
            return None
        comm = None
        if task.focus and task.focus.reference:
            try:
                comm = await ledger.get_communication(_ref_id(task.focus))
            except Exception:  # noqa: BLE001 - the row survives without its finding text
                comm = None
        order_uuid = _ref_id(comm.about[0]) if comm and comm.about else ""
        patient, (exam, accession) = await asyncio.gather(
            records.patient_label(_ref_id(task.for_), proof),
            records.order_label(order_uuid, proof))
        link = f"ack/{task.id}?sig={sign_ack_task(task.id)}" if ack_secret() and task.id else None
        return Row(
            task_id=task.id or "",
            patient=patient or _NO_PATIENT,
            exam=_exam_text(exam, accession),
            # The label, as on the ack page (#241), and not the composed message.
            finding=(finding_to_show(comm) if comm else None) or "Critical result",
            sent=_aware(comm.sent) if comm and comm.sent else _aware(task.authoredOn),
            state=state, status=words, deadline=_deadline(task),
            acknowledged_at=acknowledged_at, link=link)

    async def _held_row(report: HeldReport, proof: Proof) -> HeldRow:
        patient, (exam, accession) = await asyncio.gather(
            records.order_patient(report.order_uuid, proof),
            records.order_label(report.order_uuid, proof))
        return HeldRow(patient=patient or _NO_PATIENT, exam=_exam_text(exam, accession),
                       since=_parse_time(report.since), workflow_id=report.workflow_id)

    @router.get("/inbox/summary")
    async def summary(request: Request) -> JSONResponse:
        caller, proof = await _caller(request)
        if caller is None:
            # No WWW-Authenticate header: a browser must never answer this with a login box.
            return JSONResponse({"error": "not signed in"}, status_code=401, headers=_HEADERS)
        if not caller.provider_uuid:
            return JSONResponse({"unacknowledged": 0, "escalated": 0, "held": 0}, headers=_HEADERS)
        now = datetime.now(timezone.utc)
        tasks, on_hold = await asyncio.gather(
            _my_tasks(caller), held.signed_by(caller.provider_uuid, proof))
        states = [assess(t, now)[0] for t in tasks]
        return JSONResponse({"unacknowledged": sum(s != "acknowledged" for s in states),
                             "escalated": states.count("escalated"),
                             "held": None if on_hold is None else len(on_hold)}, headers=_HEADERS)

    @router.get("/inbox")
    async def inbox(request: Request) -> Response:
        if goes_to_the_module(request):
            return to_list_page()
        as_json = wants_json(request)
        caller, proof = await _caller(request)
        if caller is None:
            if as_json:
                return JSONResponse({"error": "not signed in"}, status_code=401, headers=_HEADERS)
            return _page("My critical results",
                         "<p>Sign in to OpenMRS to see the critical results sent to you.</p>"
                         f"<p><a href=\"{_LOGIN_HREF}\">Sign in</a></p>")
        if not caller.provider_uuid:
            if as_json:
                return _json([], [], has_provider=False)
            return _page("My critical results",
                         f"<p>Signed in as {html.escape(_display_name(caller))}.</p>"
                         "<p>Your OpenMRS account is not linked to a provider record, so no "
                         "critical results are addressed to you.</p>")
        now = datetime.now(timezone.utc)
        tasks, on_hold = await asyncio.gather(
            _my_tasks(caller), held.signed_by(caller.provider_uuid, proof))
        semaphore = asyncio.Semaphore(_READ_CONCURRENCY)

        async def one(read):
            async with semaphore:
                return await read

        rows = sorted((r for r in await asyncio.gather(*(one(_row(t, proof, now)) for t in tasks))
                       if r), key=_sort_key)
        held_rows = None if on_hold is None else list(
            await asyncio.gather(*(one(_held_row(h, proof)) for h in on_hold)))
        _log.info("inbox served: %d row(s), %d unacknowledged, %s on hold",
                  len(rows), sum(r.state != "acknowledged" for r in rows),
                  "unknown" if held_rows is None else len(held_rows))
        if as_json:
            return _json(rows, held_rows)
        return _page("Waiting for you" if held_rows else "My critical results",
                     _body(caller, rows, held_rows))

    return router


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _json(rows: list[Row], held: Optional[list[HeldRow]], has_provider: bool = True) -> JSONResponse:
    """The lists for the RIS module's own page (#222), which has the words around them. Names are in
    the body only: a link there carries a Task id and its signature, or a workflow id, as here."""
    states = [r.state for r in rows]
    return JSONResponse({
        "hasProvider": has_provider,
        "unacknowledged": sum(s != "acknowledged" for s in states),
        "escalated": states.count("escalated"),
        "results": [{"patient": r.patient, "exam": r.exam, "finding": r.finding,
                     "sent": _iso(r.sent), "state": r.state, "status": r.status,
                     "ack": {"task": r.task_id, "sig": sign_ack_task(r.task_id)} if r.link else None}
                    for r in rows],
        "held": None if held is None else [
            {"patient": r.patient, "exam": r.exam, "since": _iso(r.since),
             "workflowId": r.workflow_id}
            for r in held],
        "recentDays": RECENT_ACK_DAYS,
    }, headers=_HEADERS)


def _display_name(caller: Caller) -> str:
    """`Caller.who` carries the OpenMRS USER uuid for the audit note ("Name (uuid)"); a page only
    needs the name."""
    return _TRAILING_UUID.sub("", caller.who)


def _time(value: Optional[datetime]) -> str:
    if value is None:
        return ""
    utc = value.astimezone(timezone.utc)
    return (f"<time datetime=\"{utc.isoformat()}\">{utc.strftime('%Y-%m-%d %H:%M')} UTC</time>")


_STATE_STYLE = {
    "escalated": "color:#8a1c1c;font-weight:bold",
    "open": "color:#8a5a00;font-weight:bold",
    "acknowledged": "color:#2d5f2d",
}


def _table(headers: tuple[str, ...], rows: list[str]) -> str:
    return ("<table style=\"border-collapse:collapse;width:100%\"><thead><tr>"
            + "".join(f"<th style=\"text-align:left;border-bottom:1px solid #999;padding:4px\">"
                      f"{h}</th>" for h in headers)
            + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>")


def _held_section(held: Optional[list[HeldRow]]) -> str:
    """The reports on hold that the caller signed (#227). Nothing for everybody else."""
    if held is None:
        # Anybody can meet this one, a referring physician too, so it says whom it is about.
        return ("<p>If you sign radiology reports: whether one of yours is on hold could not be "
                "checked just now. Reload the page to try again.</p>")
    if not held:
        return ""
    lead = ("1 report you signed is on hold" if len(held) == 1
            else f"{len(held)} reports you signed are on hold")
    rows = ["<tr>"
            f"<td>{html.escape(r.patient)}</td>"
            f"<td>{html.escape(r.exam)}</td>"
            f"<td>{_time(r.since)}</td>"
            f"<td><a href=\"study/{quote(r.workflow_id, safe='')}\">Open</a></td>"
            "</tr>" for r in held]
    table = _table(("Patient", "Exam", "On hold since", ""), rows)
    return (f"<h2 style=\"{_H2_STYLE}\">Signed reports on hold</h2><p><strong>{lead}.</strong> "
            "The check after signing found something that needs your attention. The referring "
            f"physician is not notified until the hold ends.</p>{table}"
            f"<h2 style=\"{_H2_STYLE}\">My critical results</h2>")


def _body(caller: Caller, rows: list[Row], held: Optional[list[HeldRow]]) -> str:
    open_rows = [r for r in rows if r.state != "acknowledged"]
    escalated = sum(r.state == "escalated" for r in rows)
    if open_rows:
        lead = (f"{len(open_rows)} critical result{'s' if len(open_rows) != 1 else ''} "
                "waiting for your acknowledgement")
        if escalated:
            # Not "escalated to on-call": with nobody on call nobody was paged (#204), as the
            # row's own words say (#156).
            lead += f", {escalated} not acknowledged in time"
        lead = f"<p><strong>{html.escape(lead)}.</strong></p>"
    else:
        lead = "<p>Nothing is waiting for your acknowledgement.</p>"
    if not rows:
        table = f"<p>No critical results sent to you in the last {RECENT_ACK_DAYS} days.</p>"
    else:
        cells = []
        for r in rows:
            open_link = (f"<a href=\"{html.escape(r.link)}\">Open</a>" if r.link
                         else "<em>acknowledgement page not configured</em>")
            cells.append(
                "<tr>"
                f"<td>{html.escape(r.patient)}</td>"
                f"<td>{html.escape(r.exam)}</td>"
                f"<td>{html.escape(r.finding)}</td>"
                f"<td>{_time(r.sent)}</td>"
                f"<td style=\"{_STATE_STYLE[r.state]}\">{html.escape(r.status)}</td>"
                f"<td>{open_link}</td>"
                "</tr>")
        table = _table(("Patient", "Exam", "Finding", "Sent", "Status", ""), cells)
    return (f"<p>Signed in as {html.escape(_display_name(caller))}. "
            f"<a href=\"{_HOME_HREF}\">Back to OpenMRS</a></p>{_held_section(held)}{lead}{table}"
            # Progressive enhancement: show times in the reader's own zone; UTC without script.
            "<script>document.querySelectorAll('time[datetime]').forEach(function (t) {"
            "var d = new Date(t.getAttribute('datetime')); if (!isNaN(d)) {"
            "t.textContent = d.toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'});}});"
            "</script>")


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html><head><meta charset=\"utf-8\"><meta name=\"viewport\" "
        f"content=\"width=device-width, initial-scale=1\"><title>{html.escape(title)}</title>"
        "<style>td{padding:6px 4px;border-bottom:1px solid #ddd;vertical-align:top}</style>"
        "</head><body style=\"font-family: sans-serif; max-width: 60em; margin: 2em auto; "
        f"padding: 0 1em;\"><h1 style=\"font-size:1.3em\">{html.escape(title)}</h1>{body}"
        "</body></html>", headers=_HEADERS)
