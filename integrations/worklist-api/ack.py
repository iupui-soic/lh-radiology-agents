"""The explicit ack surface (#79): the link a referring physician taps to close the loop.

The chart notification (the comms agent's ehr-inbox write) carries
`{CRITCOM_ACK_BASE_URL}/ack/{task_id}?sig={hmac}`. This module serves that route. Three checks,
in a deliberate order:

1. **Signature first**, before any auth challenge: a forged or enumerated task id is a 403 and
   never even gets a password prompt, so credentials are never solicited by an illegitimate link
   (`radagent_common.ack_link` holds the signing rationale).
2. **Identity is the human, not the link.** Possession of a URL is not "Dr X acknowledged": the
   caller's identity is resolved through `/ws/rest/v1/session`, the same identity OpenMRS
   itself would report, by whichever proof the request already carries, in order:
   the caller's EXISTING OpenMRS session (`JSESSIONID` cookie), and nothing else (#163). In the
   chart the ack is ONE CLICK with no second login. The browser only sends that cookie when the
   ack URL rides under the cookie's `/openmrs` path, i.e. a deployment fronting worklist-api at
   `/openmrs/ack/...` on the same host (a reverse-proxy route) and pointing
   CRITCOM_ACK_BASE_URL there. Without a session (none sent, or a stale one: sessions expire),
   opening the link goes through the OpenMRS sign-in (viewer_sign_in.py) and comes back to it,
   which is how a link opened on a phone works. There is no HTTP Basic fallback any more: Basic
   took its identity from the browser's saved credentials, and in the 2026-08-23 rehearsal that
   offered a physician uninvolved in the study as the acknowledger (#126).
3. **The acknowledgement is a deliberate act, so it is a POST.** `GET /ack/{id}` renders a
   confirmation page and changes nothing; a button on it POSTs. Once identity can come from
   an ambient cookie (a above), a GET that acknowledged would be reachable without any human
   act at all -- browsers prefetch on hover and refetch on tab restore, either of which would
   close the escalation clock with a physician's name on it. Under Basic alone that was
   impossible, because a prefetch carries no credentials. The physician still makes exactly
   one click, and the page says what that click will attest.
4. **The ledger Task closes with WHO on it** (`complete_ack_task`: status COMPLETED + a note
   naming the acknowledger). `comms.checkAck` then reports COMPLETED and the orchestrator's
   escalation never fires, which is the run-book's "acknowledged in time" arc.
5. **WHO and WHEN are checked, and stated before the click** (#127, #128). The endpoint used to
   trust both. It recorded whoever authenticated, without comparing them to the Task's addressee,
   and it accepted an ack after the window had lapsed, overwriting the FAILED status the
   escalation had set. Both were reproduced live on 2026-08-23, one after the other, by a
   physician doing an ordinary thing with a real link.
   * **Non-addressee**: permitted, because covering physicians, night float and handover are
     normal and refusing them would push people to acknowledge from a colleague's logged-in
     browser. Recorded as on-behalf-of, naming BOTH parties, and the confirmation page says so
     before a button is pressed. Compared on the PROVIDER uuid (`session.currentProvider`), and
     an unresolvable provider is never treated as a mismatch, see `Caller`. The addressee is
     NAMED by a best-effort `/provider/<uuid>` read made as the caller, because the live
     `Task.owner` carries no display and a uuid is not something a covering physician can check
     (#130). See `_resolve_addressee_name`.
   * **Late**: permitted, because a physician who finally reads the notification has still
     received it and that is worth recording. But an escalation that already fired stands: the
     Task keeps its FAILED status, the note records the miss and the deadline, and the on-call
     Task is deliberately left open for on-call to close themselves. The page no longer claims
     the escalation clock is closed when it is not, which is what made the live reproduction
     misleading rather than merely wrong. It says on-call has been paged only when the
     escalation recorded on the Task that it paged someone, and that nobody else has been paged
     when it recorded that nobody was (#204). A Task without the record gets neither sentence.
6. **The tap also says what has been done so far** (#139). Acknowledging is not acting: a physician
   can attest they saw a result and do nothing about it, and the record could not tell the two
   apart. So each button on the page is one answer, and its code goes on the same `Task.note` as
   WHO. Every answer closes the escalation clock exactly as the single button did, "seen, action
   pending" included. Only the follow-up check reads it (#139 step 2, on only when
   FOLLOWUP_CHECK_HOURS is set): "already known, no action needed" starts no check. After any other
   answer, whether a reminder follows depends on the deployment and on the chart, not on the
   button. The result page therefore promises no reminder after "seen, action pending" and asks
   for the follow-up to go in the chart.

Still ONE tap on a paged phone: the link opens the confirmation page, and a button on it is
the tap. What the split buys is that everything which is not a tap (a prefetch, a tab restore,
a link-previewing mail client, a security scanner) now lands on a page instead of writing an
attestation. Re-tapping is idempotent either way: an already-acknowledged Task renders the
already-acknowledged page and is never re-written, so there is no duplicated loop. After a tap
that page also says the tap recorded nothing, so a different answer is not dropped in silence.

The RIS has a page of its own for this, inside the OpenMRS header and footer (#222, module_pages.py).
It asks this route for JSON and posts the tap here, through the same checks in the same order, so
the rules above hold for both pages.

Kept as a sibling module (the `assignment.py`/`store.py` pattern) so `main.py` stays the thin
app factory. Inert until a deployment sets CRITCOM_ACK_HMAC_SECRET: without it every signature
verification fails closed and no links are ever minted on the producer side.
"""
from __future__ import annotations

import html
import logging
from datetime import datetime, timezone
from typing import NamedTuple
from urllib.parse import parse_qs, quote, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.requests import ClientDisconnect

from module_pages import goes_to_the_module, to_ack_page, wants_json
from page_headers import NO_STORE, PAGE_HEADERS

from radagent_common.ack_link import verify_ack_task
from radagent_common.comms_ledger import (
    ESCALATION_NOBODY_PAGED,
    ESCALATION_PAGED,
    NO_ACTION_NEEDED,
    escalation_outcome,
    finding_to_show,
)
from radagent_common.fhir_models import TaskStatus
from radagent_common.openmrs_rest import rest_base_url
from radagent_common.tracing import now_iso

_log = logging.getLogger("worklist-api.ack")

_ACKED = (TaskStatus.COMPLETED, TaskStatus.ACCEPTED)

# How `comms_ledger.complete_ack_task` (the only writer of `Task.note`) starts every ack note.
_ACK_NOTE_PREFIXES = ("acknowledged by ", "late acknowledgement by ")


def _already_acknowledged(task) -> bool:
    """True once anyone has acknowledged this Task, whatever its status.

    The status alone cannot say so (#147). A late ack on a Task the escalation already FAILED keeps
    FAILED on purpose (#128), so a status check let every re-tap of that link write another note
    and never showed the already-acknowledged page. The note is the record that survives in both
    cases, so it is what this checks."""
    if task.status in _ACKED:
        return True
    return any(((note or {}).get("text") or "").startswith(_ACK_NOTE_PREFIXES)
               for note in (task.note or []))

# The answers the page offers (#139): code -> button label, in page order. The code is what goes on
# the ledger note, so a label can be reworded without changing the record's vocabulary.
#
# "Seen, action pending" comes FIRST on purpose. A physician usually acknowledges before acting, so
# it is the honest answer at the moment of the tap, and the button a hurried thumb lands on must
# not be a claim that the patient was contacted.
_PENDING = "seen-action-pending"
_DISPOSITIONS: dict[str, str] = {
    _PENDING: "Seen, action pending",
    "patient-contacted": "Patient contacted",
    "test-or-treatment-ordered": "Test or treatment ordered",
    "follow-up-scheduled": "Follow-up scheduled",
    # A real answer, not a gap in care: the result was expected and is already being managed. It
    # gets its own button so the record can tell it apart. It is the one answer after which the
    # follow-up check (#139 step 2) is not started.
    NO_ACTION_NEEDED: "Already known, no action needed",
    "other": "Other",
}
# The page's form posts one short field ("disposition=<code>", under 60 bytes), so a body larger
# than this is not that form and is not read. Without a bound, anyone holding a valid link and a
# session could make this endpoint hold a body of any size in memory.
_MAX_FORM_BYTES = 1024


class Caller(NamedTuple):
    """The resolved acknowledger: a display string for the audit note, plus the OpenMRS Provider
    uuid when the session carries one.

    Two identifier spaces meet here and they are NOT interchangeable. `who` is built from the USER
    uuid ("Marisol Reyes (29defed0-...)"), while `Task.owner` is a PRACTITIONER reference
    ("Practitioner/718bc49a-..."). Comparing the two directly always reports a mismatch, and
    comparing display strings instead would collide for clinicians who share a name (#127).

    `provider_uuid` is None when the session has no `currentProvider`, which is a real state on
    this deployment rather than an error: a user with no Provider record (admin, service accounts)
    returns null there, and the lookups that would map a USER to a PROVIDER -- `/provider?user=`
    and `/user/<uuid>` -- both 403 under the fleet's least-privilege credentials, because both
    need "Get Users". So None means "cannot determine", NEVER "not authorised": the ack still
    lands and the note says the provider was unknown. Refusing on None would lock out exactly the
    clinicians whose Provider records are missing.

    That 403 is about the USER->PROVIDER direction only. Reading a provider BY ITS OWN UUID
    (`/provider/<uuid>`) is a Provider read, needs no user privilege, and does work -- which is
    what lets `_resolve_addressee_name` put a name on the page (#130). The two were conflated in
    the first version of this comment, and the result was a page that offered a covering physician
    a bare uuid to acknowledge on behalf of.
    """
    who: str
    provider_uuid: str | None
    # The OpenMRS USER uuid, None when the session reported none. #163's viewer pass names the
    # person by it.
    user_uuid: str | None = None


class Proof(NamedTuple):
    """How this request proved who the caller is, kept for the lifetime of THIS request only.

    It exists so a follow-up read can be made AS THE CALLER rather than as a service account.
    That is deliberate on three counts. worklist-api holds no OpenMRS credentials at all, and
    giving it some to render a name would widen its blast radius against the #75 least-privilege
    hosting. Reading as the caller means this page can never surface anything the clinician could
    not already read in the RIS. And it keeps the module docstring's promise that identity here is
    the human, not the link.

    Since #163 the only proof is the caller's own OpenMRS session cookie, held for this request
    and never logged, stored, or sent anywhere but OpenMRS. `auth` stays for callers that build a
    Proof themselves; nothing in this module fills it.
    """
    cookies: dict[str, str] | None = None
    auth: tuple[str, str] | None = None


class OpenmrsIdentity:
    """WHO is acknowledging, per OpenMRS. Both resolvers probe `/ws/rest/v1/session` and return
    a `Caller`, or None -- deliberately no distinction between unknown user, wrong password and
    dead session.

    `/ws/rest/v1/session` carries `currentProvider` alongside `user`, so the Provider uuid the
    owner check needs costs no extra request and no extra privilege (#127)."""

    def __init__(self, base_url: str | None = None, timeout: float = 10.0):
        self.base_url = (base_url or rest_base_url()).rstrip("/")
        self._timeout = timeout

    @staticmethod
    def _who(r: httpx.Response, fallback: str = "") -> "Caller | None":
        if r.status_code != 200:
            return None
        body = r.json()
        if not body.get("authenticated"):
            return None
        user = body.get("user") or {}
        display = user.get("display") or fallback
        uuid = user.get("uuid") or ""
        if not (display or uuid):
            return None
        # `currentProvider` is OpenMRS's own answer to "which Provider is this user", already in
        # this response. Absent/null for a user with no Provider record -- see Caller.
        provider = body.get("currentProvider") or {}
        provider_uuid = provider.get("uuid") or None
        if not display:
            # A uuid with no display would render as " (uuid-x)" -- a nameless audit line on
            # the one string that says WHO attested. Name the uuid instead of leading with a
            # blank.
            return Caller(f"unknown user ({uuid})", provider_uuid, uuid or None)
        return Caller(f"{display} ({uuid})" if uuid else display, provider_uuid, uuid or None)

    async def whoami_session(self, jsessionid: str) -> "Caller | None":
        """The one-click path: resolve identity from the caller's EXISTING OpenMRS session
        cookie instead of soliciting credentials again. OpenMRS treats the forwarded JSESSIONID
        exactly like any in-app request, so the answer is the same identity the chart itself is
        rendered for."""
        async with httpx.AsyncClient(timeout=self._timeout,
                                     cookies={"JSESSIONID": jsessionid}) as c:
            return self._who(await c.get(f"{self.base_url}/session"))

    async def provider_name(self, provider_uuid: str, proof: "Proof") -> str | None:
        """The Provider's human name, read AS THE CALLER (#130). None on ANY failure.

        Best-effort by construction: this only ever decorates a page and a note that are already
        correct without it, so a slow or unhappy OpenMRS must cost a name, never the ack. Every
        exception is swallowed for that reason, and the caller falls back to the raw reference.

        `v=custom:(display)` keeps the response small; `display` comes back as
        "dr.reyes - Marisol Reyes", which is what a clinician actually recognises.
        """
        if not provider_uuid:
            return None
        try:
            async with httpx.AsyncClient(timeout=self._timeout, cookies=proof.cookies or {},
                                         auth=proof.auth) as c:
                r = await c.get(f"{self.base_url}/provider/{provider_uuid}",
                                params={"v": "custom:(display)"})
            if r.status_code != 200:
                return None
            return (r.json().get("display") or "").strip() or None
        except Exception:  # noqa: BLE001 -- a name is garnish; the ack must not depend on it
            _log.debug("could not resolve provider %s for the ack page", provider_uuid,
                       exc_info=True)
            return None


def _sign_in_needed(task_id: str, sig: str, method: str) -> Response:
    """No OpenMRS session (#163). Opening the link goes through the OpenMRS sign-in and back to
    this same link under /openmrs/ack, where the session cookie arrives, so an old
    /reading-api/ack link lands there too. A submitted form cannot be replayed through a sign-in,
    so it gets a plain 401. Never a WWW-Authenticate header: no browser login box.

    The target is built exactly as viewer_sign_in.sign_in_url builds it (pinned by a test); it is
    spelled out here because viewer_sign_in imports this module."""
    back = f"/openmrs/ack/{quote(task_id, safe='')}?sig={quote(sig, safe='')}"
    sign_in = f"/openmrs/viewer-session?next={quote(back, safe='')}"
    if method == "GET":
        return RedirectResponse(sign_in, status_code=302, headers=dict(NO_STORE))
    refused = _page("Sign in to OpenMRS", [
        "Your OpenMRS session has ended, so nothing was recorded.",
    ], link=(sign_in, "Sign in and come back to this result"))
    refused.status_code = 401
    return refused


def _from_ack_page(request: Request) -> bool:
    """Whether this POST was submitted by the ack page itself (#166).

    The POST is the attestation, so a form on another site (or a script) must not be able to make
    a signed-in physician's browser send it. The signed link does not stop that: it is in the
    chart and in the notification, so anyone who saw it can embed it. The session cookie does not
    either: the browser attaches it to a cross-site POST like any other.

    Every current browser marks a form POST with where it came from, so this asks, in order:
    `Sec-Fetch-Site` (must be same-origin), else `Origin`, else `Referer` (host must be the one
    this request was sent to). A POST carrying none of them did not come from a browser showing
    the page, and is refused.

    Only the host NAME is compared, not the scheme or port, because the proxies change both on the
    way here: behind the TLS overlay the browser's Origin says https while the proxy speaks http to
    this service, and the viewer's nginx forwards `Host $host`, which drops the port (`localhost`
    for a page at `localhost:3000`).
    """
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site == "same-origin"
    host = urlsplit(f"//{request.headers.get('host') or ''}").hostname
    for header in ("origin", "referer"):
        value = request.headers.get(header)
        if value is not None:
            return bool(host) and urlsplit(value).hostname == host
    return False


def _not_from_page(sig: str) -> HTMLResponse:
    """The refusal for #166. Says nothing was recorded and links back to the confirmation page,
    so a physician who somehow lands here can still acknowledge with one more tap. Query-only, so
    it resolves against this URL whatever prefix served it (the #122 lesson on the form action)."""
    back = f"?sig={quote(sig, safe='')}"
    refused = _page("Nothing was recorded", [
        "This acknowledgement did not come from the acknowledgement page, so it was not recorded.",
    ], link=(back, "Open the acknowledgement page"))
    refused.status_code = 403
    return refused


def _page(title: str, lines: list[str], link: "tuple[str, str] | None" = None) -> HTMLResponse:
    body = "".join(f"<p>{html.escape(line)}</p>" for line in lines if line)
    if link:
        body += f"<p><a href=\"{html.escape(link[0])}\">{html.escape(link[1])}</a></p>"
    return HTMLResponse(
        f"<!doctype html><html><head><meta name=\"viewport\" "
        f"content=\"width=device-width, initial-scale=1\"><title>{html.escape(title)}</title>"
        f"</head><body style=\"font-family: sans-serif; max-width: 30em; margin: 3em auto; "
        f"padding: 0 1em;\">"
        f"<h1 style=\"font-size:1.2em\">{html.escape(title)}</h1>{body}</body></html>",
        headers=dict(PAGE_HEADERS),  # #191: every ack page; see page_headers.py
    )


def _json(body: dict, status_code: int = 200) -> JSONResponse:
    """An answer for the RIS module's own page (#222), sent with the same headers as the pages here.
    Facts only: the module's message file has the words around them."""
    return JSONResponse(body, status_code=status_code, headers=dict(PAGE_HEADERS))


class Anomaly(NamedTuple):
    """What is irregular about this acknowledgement, worked out once and used by both methods.

    Both fields exist because the confirmation page has to state them BEFORE the click. The live
    #127 reproduction was a physician reading a page that named the wrong clinician and said
    nothing about it being wrong; the live #128 reproduction was a page promising the escalation
    clock was closed when on-call had already been paged and stayed paged.
    """
    on_behalf_of: str | None      # the addressee, when the acknowledger is somebody else
    late_deadline_iso: str | None  # the missed deadline, when the window has closed
    escalated: bool                # the escalation already fired (Task is FAILED)
    # What that escalation recorded on the Task (#204): ESCALATION_PAGED, ESCALATION_NOBODY_PAGED,
    # or None. FAILED alone does not say anyone was paged.
    escalation: str | None = None


# Said only when the escalation recorded it (#204), on the confirmation page and the result page.
_NOBODY_ELSE_PAGED = " Nobody else has been paged about this result."


def _attribution(caller: "Caller", anomaly: Anomaly) -> dict:
    """Who, for whom and how late, as the module's page gets them before the tap and after it (#222).
    `escalation` is inside `late` because both pages here state it only for a late one."""
    return {
        "who": caller.who,
        "onBehalfOf": anomaly.on_behalf_of,
        "late": {"deadline": anomaly.late_deadline_iso, "escalation": anomaly.escalation}
        if anomaly.late_deadline_iso else None,
    }


def _owner_display(task) -> str:
    """A name for the Task's addressee from the resource ALONE, falling back to the bare
    reference. `_resolve_addressee_name` is what turns that fallback into a real name."""
    owner = getattr(task, "owner", None)
    if owner is None:
        return "the intended recipient"
    return getattr(owner, "display", None) or getattr(owner, "reference", None) or \
        "the intended recipient"


def _owner_provider_uuid(task) -> str:
    """The bare uuid out of a `Practitioner/<uuid>` owner reference, '' when it is not one."""
    ref = getattr(getattr(task, "owner", None), "reference", "") or ""
    head, _, tail = ref.partition("/")
    return tail if head == "Practitioner" and tail else ""


async def _resolve_addressee_name(task, identity: OpenmrsIdentity, proof: Proof) -> str | None:
    """Turn the addressee into something a clinician can read, or None to keep the fallback.

    #130: the live ledger writes `Task.owner` as a reference with NO `display`, because the comms
    agent carries the requester reference verbatim rather than dereferencing it across stores (see
    that module's docstring, and the note on #130 about why the producer side stays that way). So
    `_owner_display` returned `Practitioner/718bc49a-...` and the page asked a covering physician
    to acknowledge on behalf of a uuid. That defeats the safeguard #127's decision rests on: the
    whole reason a non-addressee ack is permitted is that the acknowledger READS who it was
    actually sent to first.

    Costs nothing on the ordinary path -- the caller only reaches here on a genuine mismatch --
    and costs nothing when the resource already carries a display.
    """
    owner = getattr(task, "owner", None)
    if owner is not None and getattr(owner, "display", None):
        return None  # the resource already names them; no lookup earned
    return await identity.provider_name(_owner_provider_uuid(task), proof)


def _assess(task, caller: "Caller", now: datetime) -> Anomaly:
    """Compare the caller and the clock against the Task. Pure, so both GET and POST agree.

    The owner comparison is on the PROVIDER uuid, never the display string (see `Caller`). When
    the caller's provider cannot be resolved we do NOT claim a mismatch: an unknown provider is
    not evidence of the wrong person, and treating it as one would refuse or mislabel every
    clinician whose Provider record is missing.
    """
    on_behalf_of = None
    owner_ref = getattr(getattr(task, "owner", None), "reference", "") or ""
    owner_uuid = owner_ref.split("/")[-1] if owner_ref else ""
    if caller.provider_uuid and owner_uuid and caller.provider_uuid != owner_uuid:
        on_behalf_of = _owner_display(task)

    late_deadline_iso = None
    period = getattr(getattr(task, "restriction", None), "period", None)
    end = getattr(period, "end", None)
    if end is not None:
        deadline = end if end.tzinfo else end.replace(tzinfo=timezone.utc)
        if now > deadline:
            late_deadline_iso = deadline.isoformat()

    escalated = task.status == TaskStatus.FAILED
    return Anomaly(on_behalf_of, late_deadline_iso, escalated,
                   escalation_outcome(task) if escalated else None)


def _confirm_page(task_id: str, sig: str, who: str, finding: str | None,
                  anomaly: Anomaly) -> HTMLResponse:
    """The GET page: says what is about to be attested, who it will be attributed to, and what is
    irregular about it.

    The buttons POST, which is the whole point of the split -- see `acknowledge` below.
    """
    # Query-only action: resolves against the page's OWN url, so it keeps the path whatever
    # prefix served it and carries the signature forward.
    #
    # A relative "ack/<id>?sig=..." doubled the segment. The page lives at .../ack/<id>, whose
    # base directory is .../ack/, so the browser resolved the action to .../ack/ack/<id> and the
    # POST 404d -- in cluster AND behind the #75 overlay, so the acknowledgement was never
    # completable through the button at all. Found in the #76 arc 2 rehearsal, 2026-08-20, by a
    # referring physician pressing Acknowledge and nothing happening; the ledger Task stayed
    # `requested` and the escalation clock kept running. Same shape as #122 on the sign-off
    # override form, and the same blind spot: the tests POST the endpoint directly, so no test
    # ever resolved the action the browser resolves.
    action = f"?sig={quote(sig)}"

    # The attribution line, and then the anomalies. Each anomaly is stated in the terms the
    # clinician is deciding in -- who this was sent to, and whether anyone else has been paged --
    # rather than in the ledger's terms.
    if anomaly.on_behalf_of:
        attribution = (
            f"<p>This result was sent to <strong>{html.escape(anomaly.on_behalf_of)}</strong>. "
            f"You are signed in as <strong>{html.escape(who)}</strong>, so it will be recorded as "
            f"acknowledged on their behalf by you.</p>")
        act = "Acknowledge on their behalf"
    else:
        attribution = (f"<p>This will be recorded as acknowledged by "
                       f"<strong>{html.escape(who)}</strong>.</p>")
        act = "Acknowledge"

    if anomaly.late_deadline_iso:
        # NOT "closes the escalation clock". The old page said that unconditionally, which is how
        # a physician was told the loop was closed while on-call stayed paged (#128). And on-call
        # is named only when the escalation recorded that it paged someone (#204).
        paged = {
            ESCALATION_PAGED: " On-call has already been paged and remains responsible for this "
                              "result.",
            ESCALATION_NOBODY_PAGED: _NOBODY_ELSE_PAGED,
        }.get(anomaly.escalation, "")
        timing = (
            f"<p>The acknowledgement window for this result closed at "
            f"<strong>{html.escape(anomaly.late_deadline_iso)}</strong>. Your acknowledgement "
            f"will be recorded as <strong>late</strong>.{paged}</p>")
        act = "Record late acknowledgement"
    else:
        timing = ("<p>This closes the care team's escalation clock for this result.</p>")

    # One button per answer, all in the one form, so the tap that attests is also the answer (#139)
    # and the acknowledgement stays one tap. Every submit carries a name and a value: a button
    # without them would attest while recording nothing about action.
    buttons = "".join(
        f"<button type=\"submit\" name=\"disposition\" value=\"{html.escape(code)}\" "
        f"style=\"display:block; width:100%; box-sizing:border-box; margin:0.5em 0; "
        f"font-size:1.1em; padding:0.7em 1.2em;\">{html.escape(label)}</button>"
        for code, label in _DISPOSITIONS.items())

    return HTMLResponse(
        f"<!doctype html><html><head><meta name=\"viewport\" "
        f"content=\"width=device-width, initial-scale=1\">"
        f"<title>Acknowledge critical result</title></head>"
        f"<body style=\"font-family: sans-serif; max-width: 30em; margin: 3em auto; "
        f"padding: 0 1em;\">"
        f"<h1 style=\"font-size:1.2em\">Acknowledge critical result</h1>"
        + (f"<p>Finding: {html.escape(finding)}</p>" if finding else "")
        + attribution + timing
        + f"<p><strong>{html.escape(act)}</strong> by choosing what has been done so far:</p>"
        + f"<form method=\"post\" action=\"{html.escape(action)}\">{buttons}</form></body></html>",
        headers=dict(PAGE_HEADERS),  # #191: see page_headers.py
    )


async def _submitted_disposition(request: Request) -> str | None:
    """The code the pressed button submitted, or None when there is no answer we recognise.

    Never a reason to refuse. A page left open across a deploy, or any client that posts no answer,
    is still a physician acknowledging a critical result, and refusing them would leave the
    escalation clock running against someone acting in good faith. So the ack lands either way and
    the note simply says nothing about action. Only a code from `_DISPOSITIONS` ever reaches the
    ledger, so nothing a client typed can be written into the record.

    At most `_MAX_FORM_BYTES` are read. A body declared or found to be larger is no answer, and it
    is not held in memory. Raises ClientDisconnect when the body never finished arriving.

    Parsed with the stdlib, not request.form(), for the same reason as the sign-off override form
    in orchestrator/ingress.py: starlette delegates all form parsing to the optional
    python-multipart package, which this image does not install.
    """
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > _MAX_FORM_BYTES:
        return None
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > _MAX_FORM_BYTES:
            return None
    code = parse_qs(raw.decode("utf-8", errors="replace")).get("disposition", [""])[0]
    return code if code in _DISPOSITIONS else None


def create_ack_router(ledger, identity: OpenmrsIdentity, relay=None) -> APIRouter:
    """`relay` (#182), if given, is awaited with the Task id after each acknowledgement is written,
    to wake the workflow's ack wait. It must not raise (see ack_relay.AckRelay)."""
    router = APIRouter()

    async def _resolve_caller(task_id: str, request: Request, sig: str):
        """Signature, then identity. Returns `(caller, proof, early_response)`; `early_response`
        is a sign-in redirect or refusal to return as-is. Shared by both methods so the ordering guarantee cannot
        drift between them: the signature is checked BEFORE any credential is solicited or any
        session is consulted, on GET and POST alike.

        `proof` is whichever credential actually resolved the caller, so a follow-up read can be
        made as them rather than as a service account (see `Proof`)."""
        # 1. The link itself must be genuine -- BEFORE any credential prompt.
        if not verify_ack_task(task_id, sig):
            raise HTTPException(status_code=403, detail="invalid acknowledgement link",
                                headers=dict(PAGE_HEADERS))  # #191

        # 1a. The RIS has a page for this (#222): a browser goes on to it, and that page asks here
        # for JSON, which goes through every step below.
        if request.method == "GET" and goes_to_the_module(request):
            return None, None, to_ack_page(task_id, sig)

        # 1b. A POST must come from the ack page (#166), checked before the session is used.
        if request.method == "POST" and not _from_ack_page(request):
            _log.warning("ack task %s: POST refused, not from the ack page", task_id)
            return None, None, (_json({"error": "not from the acknowledgement page"}, 403)
                                if wants_json(request) else _not_from_page(sig))

        # 2. The human, via their EXISTING OpenMRS session: the only identity accepted (#163;
        # see the module docstring for the routing that makes the cookie arrive). A missing or
        # stale session is routine, not suspicious: the caller is sent through the sign-in.
        jsessionid = request.cookies.get("JSESSIONID", "")
        who = await identity.whoami_session(jsessionid) if jsessionid else None
        if who is None:
            return None, None, (_json({"error": "not signed in"}, 401) if wants_json(request)
                                else _sign_in_needed(task_id, sig, request.method))
        return who, Proof(cookies={"JSESSIONID": jsessionid}), None

    async def _load(task_id: str):
        try:
            task = await ledger.get_task(task_id)
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (404, 410):
                raise HTTPException(status_code=404, detail="unknown acknowledgement task",
                                    headers=dict(PAGE_HEADERS)) from e  # #191
            raise

        finding = None
        if task.focus and task.focus.reference:
            try:
                comm = await ledger.get_communication(task.focus.reference.split("/")[-1])
                # The label, and not the message (#241): with the composer on the message is a
                # whole notification in markdown, and this page printed it as the finding.
                finding = finding_to_show(comm)
            except Exception:  # noqa: BLE001 -- the page must not fail over its garnish
                finding = None
        return task, finding

    async def _named(task, caller: Caller, proof: Proof) -> Anomaly:
        """`_assess` plus a readable addressee. Split so `_assess` stays pure and synchronous:
        deciding WHETHER this is a delegated or late ack is a rule, and must be testable without
        a network. Naming the addressee is I/O, is best-effort, and only happens on the mismatch
        path (#130).

        One resolution feeds BOTH the page and the ledger note, which is what stops the audit
        record and the confirmation page telling different stories about the same ack.
        """
        anomaly = _assess(task, caller, datetime.now(timezone.utc))
        if anomaly.on_behalf_of is None:
            return anomaly
        name = await _resolve_addressee_name(task, identity, proof)
        return anomaly._replace(on_behalf_of=name) if name else anomaly

    def _already(request: Request, finding: str | None, *, tapped: bool = False) -> Response:
        if wants_json(request):  # the module's page knows whether it was a tap
            return _json({"state": "acknowledged", "finding": finding})
        return _page("Already acknowledged", [
            f"Finding: {finding}" if finding else "",
            # NOT "nothing further is needed": an acknowledgement is not an action (#139), and the
            # earlier answer may well have been "seen, action pending".
            "This critical result was already acknowledged; no further acknowledgement is needed.",
            # Only after a tap: the button just pressed named an answer, and it was not recorded.
            "This tap recorded nothing: the earlier acknowledgement stands." if tapped else "",
        ])

    @router.get("/ack/{task_id}")
    async def confirm(task_id: str, request: Request, sig: str = "") -> Response:
        """Renders the confirmation page. Deliberately changes NO state.

        An acknowledgement is a clinical attestation that a named physician saw a critical
        result, so it must follow a deliberate act. Once identity can come from an ambient
        cookie, a GET that acknowledges is reachable without one: browsers prefetch on hover
        and refetch on tab restore, and either would silently close the escalation clock with
        a physician's name on it. Under the older Basic-only flow that could not happen,
        because a prefetch carries no credentials. So the state change moved to POST and this
        GET only asks. The click on a button is still the only click the physician makes.
        """
        caller, proof, early = await _resolve_caller(task_id, request, sig)
        if early is not None:
            return early
        task, finding = await _load(task_id)
        if _already_acknowledged(task):
            return _already(request, finding)
        anomaly = await _named(task, caller, proof)
        if wants_json(request):
            return _json({"state": "waiting", "finding": finding, **_attribution(caller, anomaly),
                          "answers": [{"code": code, "label": label}
                                      for code, label in _DISPOSITIONS.items()]})
        return _confirm_page(task_id, sig, caller.who, finding, anomaly)

    @router.post("/ack/{task_id}")
    async def acknowledge(task_id: str, request: Request, sig: str = "") -> Response:
        """The state change: submitted from one of the confirmation page's buttons."""
        caller, proof, early = await _resolve_caller(task_id, request, sig)
        if early is not None:
            return early
        task, finding = await _load(task_id)
        if _already_acknowledged(task):
            return _already(request, finding, tapped=True)

        anomaly = await _named(task, caller, proof)
        try:
            disposition = await _submitted_disposition(request)
        except ClientDisconnect:
            # The request never finished arriving, so it is not a completed tap: record nothing.
            raise HTTPException(status_code=400, detail="incomplete request") from None
        await ledger.complete_ack_task(
            task_id, acknowledged_by=caller.who, at_iso=now_iso(),
            on_behalf_of=anomaly.on_behalf_of,
            late_deadline_iso=anomaly.late_deadline_iso,
            disposition=disposition)
        _log.info("ack task %s acknowledged by %s (on_behalf_of=%s late=%s escalated=%s "
                  "escalation=%s disposition=%s)",
                  task_id, caller.who, anomaly.on_behalf_of,
                  bool(anomaly.late_deadline_iso), anomaly.escalated, anomaly.escalation,
                  disposition)
        # #182: the ledger has the ack; tell the workflow so the worklist row moves now. Best-effort:
        # without it the workflow still finds the ack when it asks the ledger at the deadline.
        if relay is not None:
            await relay(task_id)

        # The result page mirrors the confirmation page's claims, so a screenshot of either tells
        # the same story. It must never assert the clock is closed when an escalation is running.
        if anomaly.on_behalf_of:
            attribution = (f"Recorded as acknowledged by {caller.who}, "
                           f"on behalf of {anomaly.on_behalf_of}.")
        else:
            attribution = f"Recorded as acknowledged by {caller.who}."
        if anomaly.late_deadline_iso:
            closing = (f"Recorded as LATE: the acknowledgement window closed at "
                       f"{anomaly.late_deadline_iso}.")
            if anomaly.escalation == ESCALATION_PAGED:
                closing += (" On-call was paged and remains responsible for this result; "
                            "this acknowledgement does not stand them down.")
            elif anomaly.escalation == ESCALATION_NOBODY_PAGED:
                closing += _NOBODY_ELSE_PAGED
        else:
            closing = "The care team's escalation clock for this result is now closed."
        # Said out loud because the button could suggest otherwise. No reminder is promised: the
        # follow-up check (#139 step 2) is a deployment switch, does not read this answer, and
        # reminds the ordering physician, who may not be the one tapping (a covering physician).
        # So the page asks for the follow-up to be recorded in the chart, which is where that
        # check looks. Not said once on-call has been paged, where on-call remains responsible and
        # the line above says so.
        no_reminder = disposition == _PENDING and anomaly.escalation != ESCALATION_PAGED
        if wants_json(request):
            return _json({"state": "recorded", "finding": finding, **_attribution(caller, anomaly),
                          "answer": _DISPOSITIONS.get(disposition), "noReminder": no_reminder})
        return _page("Critical result acknowledged", [
            f"Finding: {finding}" if finding else "",
            attribution,
            f"Status recorded: {_DISPOSITIONS[disposition]}." if disposition else "",
            closing,
            "Do not count on a reminder: record the follow-up in the chart." if no_reminder else "",
        ])

    return router
