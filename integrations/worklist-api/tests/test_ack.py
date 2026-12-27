"""The /ack/{task_id} surface (#79). TestClient + injected fakes, like test_api.py.

The ordering property is the load-bearing one: signature BEFORE identity (a forged link never
solicits credentials), identity BEFORE the ledger (an anonymous tap never reads the loop), and
an already-closed loop is never re-written.
"""
from __future__ import annotations

import asyncio
import httpx
import html as html_mod
import pathlib
import re
from urllib.parse import quote, urljoin

import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect, Request

from radagent_common.ack_link import sign_ack_task
from radagent_common.comms_ledger import (
    ESCALATION_NOBODY_PAGED,
    ESCALATION_OUTCOME_URL,
    ESCALATION_PAGED,
    FINDING_LABEL_URL,
)
from radagent_common.fhir_models import (
    Extension,
    Period,
    TaskRestriction,
    Communication,
    CommunicationPayload,
    Reference,
    Task,
    TaskStatus,
)

import ack as ack_module
from ack import Caller
from main import create_app
from viewer_sign_in import sign_in_url

_SECRET = "ack-test-secret"


class FakeLedger:
    def __init__(self, task: Task | None = None):
        self.task = task
        self.completed: list[tuple[str, str]] = []
        self.calls: list[dict] = []
        self.comm_reads: list[str] = []
        # What the Task's Communication holds. A plain label and no extension: one written with
        # the composer off and before #199. The #241 tests replace it.
        self.comm = Communication(
            status="in-progress",
            payload=[CommunicationPayload(contentString="pneumothorax")])

    async def get_task(self, task_id: str) -> Task:
        if self.task is None:
            req = httpx.Request("GET", f"http://ledger/fhir/Task/{task_id}")
            raise httpx.HTTPStatusError(
                "404", request=req, response=httpx.Response(404, request=req))
        return self.task

    async def get_communication(self, comm_id: str) -> Communication:
        self.comm_reads.append(comm_id)
        return self.comm

    async def complete_ack_task(self, task_id: str, *, acknowledged_by: str,
                                at_iso: str, on_behalf_of: str | None = None,
                                late_deadline_iso: str | None = None,
                                disposition: str | None = None) -> Task:
        self.completed.append((task_id, acknowledged_by))
        self.calls.append({"task_id": task_id, "acknowledged_by": acknowledged_by,
                           "on_behalf_of": on_behalf_of,
                           "late_deadline_iso": late_deadline_iso,
                           "disposition": disposition})
        done = self.task.model_copy(deep=True)
        # Mirrors the real ledger's status rule (#128): a Task the escalation already FAILED keeps
        # that status, so a late ack cannot erase the miss. A fake that always set COMPLETED would
        # pass a handler that reverted it, which is the #118 lesson about fakes narrower than the
        # contract they stand in for.
        if done.status != TaskStatus.FAILED:
            done.status = TaskStatus.COMPLETED
        # Keeps the write, as the real ledger does: the note is what a second tap must find (#147).
        # A fake that forgot it let every re-tap of an escalated Task look like the first one.
        prefix = "late acknowledgement by" if late_deadline_iso else "acknowledged by"
        done.note = list(done.note) + [{"text": f"{prefix} {acknowledged_by}", "time": at_iso}]
        self.task = done
        return done


class FakeIdentity:
    """Accepts exactly dr-ref/refpass (Basic) and sess-live (session cookie); records every
    attempt on each path so tests can pin WHEN and BY WHICH proof identity is consulted."""

    def __init__(self, provider_uuid: str | None = "prov-ref",
                 provider_names: dict | None = None):
        self.attempts: list[str] = []
        self.session_attempts: list[str] = []
        # The Provider uuid OpenMRS would report in session.currentProvider. Defaults to the one
        # _open_task() addresses, so the default rig is the ordinary same-person acknowledgement.
        self.provider_uuid = provider_uuid
        # #130: what GET /provider/<uuid> would answer. Empty by default, so a test that does not
        # opt in sees the un-resolvable case rather than a name conjured by the fake.
        self.provider_names = provider_names or {}
        self.name_lookups: list[tuple] = []

    async def provider_name(self, provider_uuid: str, proof) -> str | None:
        # Records the PROOF as well as the uuid: the lookup being made with the caller's own
        # credential rather than a service account is a property worth pinning, not an accident.
        self.name_lookups.append((provider_uuid, proof))
        return self.provider_names.get(provider_uuid)

    async def whoami(self, username: str, password: str) -> "Caller | None":
        self.attempts.append(username)
        if (username, password) == ("dr-ref", "refpass"):
            return Caller("Dr Referrer (uuid-ref)", self.provider_uuid)
        return None

    async def whoami_session(self, jsessionid: str) -> "Caller | None":
        self.session_attempts.append(jsessionid)
        if jsessionid == "sess-live":
            return Caller("Dr Referrer (uuid-ref)", self.provider_uuid)
        return None


def _open_task(task_id: str = "task-7") -> Task:
    return Task(id=task_id, status=TaskStatus.REQUESTED,
                focus=Reference(reference="Communication/comm-1"))


def _as_the_ack_page(client) -> None:
    """What a browser sends with a POST from the ack page itself (#166). The tests below are about
    what that POST does; the #166 tests at the end of this file are about where it comes from."""
    client.headers["Sec-Fetch-Site"] = "same-origin"


@pytest.fixture()
def rig(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    ledger = FakeLedger(task=_open_task())
    identity = FakeIdentity()
    client = TestClient(create_app(
        orthanc=object(), assignment=object(),  # never touched by /ack
        store=_NullStore(), ledger=ledger, identity=identity))
    _as_the_ack_page(client)
    return client, ledger, identity


class _NullStore:
    def size(self) -> int:
        return 0

    def all(self) -> dict:
        return {}


def _sig(task_id: str = "task-7") -> str:
    return sign_ack_task(task_id, _SECRET)


def test_forged_signature_is_403_and_never_solicits_credentials(rig):
    client, ledger, identity = rig
    r = client.get("/ack/task-7", params={"sig": "not-a-real-signature"})
    assert r.status_code == 403
    assert identity.attempts == []          # no credential prompt for a forged link
    assert ledger.completed == []


def test_unconfigured_secret_fails_closed(rig, monkeypatch):
    client, ledger, identity = rig
    monkeypatch.delenv("CRITCOM_ACK_HMAC_SECRET", raising=False)
    r = client.get("/ack/task-7", params={"sig": _sig()})
    assert r.status_code == 403             # the surface does not exist without the secret


def test_without_a_session_the_link_goes_through_the_openmrs_sign_in(rig):
    """#163: no Basic prompt any more. Opening the link signs the physician in to OpenMRS and
    comes back to this same link under /openmrs/ack, where the session cookie arrives."""
    client, ledger, identity = rig
    r = client.get("/ack/task-7", params={"sig": _sig()}, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == sign_in_url(f"/openmrs/ack/task-7?sig={_sig()}")
    assert "www-authenticate" not in r.headers
    assert ledger.completed == []


def test_a_basic_login_is_ignored_and_never_checked(rig):
    """A Basic header proves nothing here any more (#163): Basic took its identity from the
    browser's saved credentials (#126). It is not even passed on to OpenMRS."""
    client, ledger, identity = rig
    r = client.get("/ack/task-7", params={"sig": _sig()}, auth=("dr-ref", "refpass"),
                   follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"].startswith("/openmrs/viewer-session?next=")
    r = client.post("/ack/task-7", params={"sig": _sig()}, auth=("dr-ref", "refpass"))
    assert r.status_code == 401 and "www-authenticate" not in r.headers
    assert identity.attempts == []
    assert ledger.completed == []
    # The signature is still checked before anything else.
    r = client.get("/ack/task-70", params={"sig": _sig("task-7")}, auth=("dr-ref", "refpass"))
    assert r.status_code == 403


def test_authenticated_tap_closes_the_loop_with_who(rig):
    client, ledger, identity = rig
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.post("/ack/task-7", params={"sig": _sig()})
    assert r.status_code == 200
    assert ledger.completed == [("task-7", "Dr Referrer (uuid-ref)")]
    assert "acknowledged" in r.text.lower()
    assert "Dr Referrer" in r.text
    assert "pneumothorax" in r.text         # the finding label from the Communication


def test_already_completed_is_idempotent(rig):
    client, ledger, identity = rig
    ledger.task = _open_task()
    ledger.task.status = TaskStatus.COMPLETED
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.get("/ack/task-7", params={"sig": _sig()})
    assert r.status_code == 200
    assert "already acknowledged" in r.text.lower()
    assert ledger.completed == []           # never re-written


def test_accepted_counts_as_acknowledged(rig):
    """ack_state treats ACCEPTED as acknowledged; the surface must agree or a tap would
    re-complete a loop the orchestrator already considers closed."""
    client, ledger, identity = rig
    ledger.task = _open_task()
    ledger.task.status = TaskStatus.ACCEPTED
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.get("/ack/task-7", params={"sig": _sig()})
    assert r.status_code == 200
    assert ledger.completed == []


def test_unknown_task_is_404(rig):
    client, ledger, identity = rig
    ledger.task = None
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.get("/ack/task-404", params={"sig": _sig("task-404")})
    assert r.status_code == 404


def test_signature_for_another_task_does_not_open_this_one(rig):
    """The prefix trap, at the surface: task-7's signature must not acknowledge task-70."""
    client, ledger, identity = rig
    r = client.get("/ack/task-70", params={"sig": _sig("task-7")}, auth=("dr-ref", "refpass"))
    assert r.status_code == 403
    assert ledger.completed == []


def test_live_openmrs_session_acks_in_one_click(rig):
    """The in-EHR path: the browser already holds an authenticated OpenMRS session, so the tap
    needs no second login -- identity comes from the forwarded JSESSIONID and Basic is never
    consulted."""
    client, ledger, identity = rig
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.post("/ack/task-7", params={"sig": _sig()})
    assert r.status_code == 200
    assert ledger.completed == [("task-7", "Dr Referrer (uuid-ref)")]
    assert identity.session_attempts == ["sess-live"]
    assert identity.attempts == []          # no Basic prompt on the one-click path


def test_a_stale_session_goes_through_the_sign_in_again(rig):
    """A dead cookie is routine (sessions expire), not suspicious: the link goes through the
    OpenMRS sign-in again instead of a refusal."""
    client, ledger, identity = rig
    client.cookies.set("JSESSIONID", "sess-expired")
    r = client.get("/ack/task-7", params={"sig": _sig()}, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == sign_in_url(f"/openmrs/ack/task-7?sig={_sig()}")
    assert "www-authenticate" not in r.headers
    assert identity.session_attempts == ["sess-expired"]
    assert ledger.completed == []


def test_a_stale_session_with_a_basic_login_does_not_ack(rig):
    client, ledger, identity = rig
    client.cookies.set("JSESSIONID", "sess-expired")
    r = client.post("/ack/task-7", params={"sig": _sig()}, auth=("dr-ref", "refpass"))
    assert r.status_code == 401 and "www-authenticate" not in r.headers
    assert ledger.completed == []
    assert identity.session_attempts == ["sess-expired"]
    assert identity.attempts == []


def test_forged_signature_never_consults_the_session_either(rig):
    """Ordering is unchanged by the new path: signature FIRST, so a forged link learns nothing
    from -- and sends nothing to -- the caller's live session."""
    client, ledger, identity = rig
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.get("/ack/task-7", params={"sig": "not-a-real-signature"})
    assert r.status_code == 403
    assert identity.session_attempts == []
    assert identity.attempts == []
    assert ledger.completed == []


def test_finding_fetch_failure_never_costs_the_ack(rig):
    """The Communication read is garnish for the page; a ledger hiccup there must not fail the
    acknowledgement itself."""
    client, ledger, identity = rig

    async def boom(comm_id):
        raise RuntimeError("ledger hiccup")

    ledger.get_communication = boom
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.post("/ack/task-7", params={"sig": _sig()})
    assert r.status_code == 200
    assert ledger.completed == [("task-7", "Dr Referrer (uuid-ref)")]


# --- the GET/POST split: only a deliberate act attests -----------------------

def test_get_renders_a_confirmation_page_and_acknowledges_nothing(rig):
    """The prefetch-safety property. A browser preloading the link on hover, a restored tab, a
    mail client previewing it, or a security scanner following it all issue a GET -- and with
    the cookie path in play they can carry the physician's live session. None of them is a
    human acknowledging a critical result, so none of them may write one."""
    client, ledger, identity = rig
    client.cookies.set("JSESSIONID", "sess-live")

    r = client.get("/ack/task-7", params={"sig": _sig()})

    assert r.status_code == 200
    assert ledger.completed == []                 # nothing attested
    assert "<form" in r.text and 'method="post"' in r.text
    assert "Dr Referrer (uuid-ref)" in r.text     # says who it will be attributed to


def test_the_confirm_page_button_posts_back_to_the_same_signed_link(rig):
    """The page must carry the signature forward, or the button 403s and the one-click promise
    breaks."""
    client, _, _ = rig
    client.cookies.set("JSESSIONID", "sess-live")

    page = client.get("/ack/task-7", params={"sig": _sig()}).text

    assert f"sig={_sig()}" in page


def _form_action(page: str) -> str:
    m = re.search(r'<form[^>]*action="([^"]*)"', page)
    assert m, "the confirm page must carry a form action"
    return html_mod.unescape(m.group(1))


@pytest.mark.parametrize("served_at", [
    "http://host/ack/task-7",                 # in cluster
    "http://host/reading-api/ack/task-7",     # behind the #75 Caddy overlay
    "http://host/deep/prefix/ack/task-7",     # any other future prefix
])
def test_the_button_resolves_to_the_page_it_was_served_from(rig, served_at):
    """THE regression. A relative "ack/<id>?sig=..." resolves against the page's base directory
    (.../ack/), producing .../ack/ack/<id> -- a 404, so pressing Acknowledge silently did nothing
    and the escalation clock kept running. Resolve the action the way a browser does and require
    it to land back on the same path."""
    client, _, _ = rig
    client.cookies.set("JSESSIONID", "sess-live")
    page = client.get("/ack/task-7", params={"sig": _sig()}).text

    resolved = urljoin(served_at + f"?sig={_sig()}", _form_action(page))

    assert resolved.split("?")[0] == served_at, f"POST would go to {resolved}"
    assert f"sig={_sig()}" in resolved
    assert "/ack/ack/" not in resolved


def test_the_action_is_not_an_absolute_in_cluster_path(rig):
    """An absolute "/ack/<id>" would fix the doubling and reintroduce #122: behind the overlay
    the POST would leave the prefix and miss the route entirely."""
    client, _, _ = rig
    client.cookies.set("JSESSIONID", "sess-live")
    page = client.get("/ack/task-7", params={"sig": _sig()}).text

    assert not _form_action(page).startswith("/")


def test_post_still_refuses_a_forged_signature_before_any_identity_work(rig):
    """The ordering guarantee has to hold on BOTH methods, not just the one it was written on."""
    client, ledger, identity = rig
    client.cookies.set("JSESSIONID", "sess-live")

    r = client.post("/ack/task-7", params={"sig": "not-a-real-signature"})

    assert r.status_code == 403
    assert identity.session_attempts == []
    assert identity.attempts == []
    assert ledger.completed == []


def test_a_post_without_a_session_is_refused_without_a_login_box(rig):
    client, ledger, _ = rig

    r = client.post("/ack/task-7", params={"sig": _sig()})

    assert r.status_code == 401
    assert "www-authenticate" not in r.headers
    assert "nothing was recorded" in r.text
    assert ledger.completed == []
    # It offers the way back: the OpenMRS sign-in, then this same signed link.
    back = quote(f"/openmrs/ack/task-7?sig={_sig()}", safe="")
    assert f'href="/openmrs/viewer-session?next={back}"' in r.text


def test_get_on_an_already_acknowledged_task_shows_the_done_page_not_a_button(rig):
    """No button to press twice: a re-tap lands on the already-acknowledged page."""
    client, ledger, _ = rig
    ledger.task.status = TaskStatus.COMPLETED
    client.cookies.set("JSESSIONID", "sess-live")

    r = client.get("/ack/task-7", params={"sig": _sig()})

    assert r.status_code == 200
    assert "<form" not in r.text
    assert ledger.completed == []


# --- #126: the deployment condition the session path depends on ------------------------------
#
# The four session tests above hand a JSESSIONID straight to the endpoint, so they pass whether
# or not a real browser would ever send one. On the demo host it never did: OpenMRS scopes the
# cookie to `Path=/openmrs` and the ack was routed at `/reading-api/ack/*`, so `whoami_session`
# was unreachable in production while fully covered in the suite. Every acknowledgement silently
# took the Basic path, which reads identity from the browser's credential store rather than from
# the clinician. These two tests pin the ROUTING, which is the part the mocks cannot see.

_CADDYFILE = (
    pathlib.Path(__file__).resolve().parents[3] / "docker" / "caddy" / "Caddyfile"
)
_RUNBOOK = (
    pathlib.Path(__file__).resolve().parents[3] / "docs" / "showcase-runbook.md"
)


def test_the_ack_route_is_served_under_the_jsessionid_cookie_path():
    """OpenMRS sets `JSESSIONID=...; Path=/openmrs`, so only a route under /openmrs receives it."""
    caddyfile = _CADDYFILE.read_text()
    assert "handle /openmrs/ack/*" in caddyfile, (
        "the ack surface must be served under /openmrs so the browser sends JSESSIONID; "
        "without it whoami_session is dead code in production and every ack falls back to Basic"
    )
    # and it has to be matched BEFORE the catch-all /openmrs/* proxy to OpenMRS, or the app
    # swallows it and the ack 404s -- the same ordering the vendor-assets override needs.
    assert caddyfile.index("handle /openmrs/ack/*") < caddyfile.index("handle /openmrs/* {"), (
        "/openmrs/ack/* must precede /openmrs/* or Caddy routes the ack to OpenMRS itself"
    )


def test_the_runbook_configures_the_ack_base_url_under_openmrs():
    """The route alone is not enough: the minted link has to point at it.

    `CRITCOM_ACK_BASE_URL` is what `communications` stamps into the chart notification, so a
    correct route with a /reading-api base URL still produces Basic-path links.
    """
    runbook = _RUNBOOK.read_text()
    assert "CRITCOM_ACK_BASE_URL=https://demo.example.org/openmrs" in runbook, (
        "the run-book's setup step must configure the ack base URL under /openmrs (#126)"
    )


# --- #127 (WHO) and #128 (WHEN): the endpoint used to trust both -------------------------------
#
# Reproduced live on 2026-08-23, one after the other, in a single #79 rehearsal. First the confirm
# page offered to record a physician uninvolved in the study, because identity had fallen back to
# HTTP Basic and Basic takes its credential from the browser's store. Then, on the next attempt,
# an ack landed after the window had lapsed and the escalation had fired, and the endpoint
# overwrote the FAILED task to COMPLETED while telling the physician the escalation clock was
# closed. On-call stayed paged.
#
# The rig's default identity provider is "prov-ref", so a task owned by Practitioner/prov-ref is
# the ordinary same-person case and everything above stays untouched.

def _addressed_task(task_id: str = "task-7", *, owner: str = "prov-ref",
                    deadline: str | None = None,
                    status: TaskStatus = TaskStatus.REQUESTED,
                    owner_display: str | None = "Dr Addressee",
                    escalation: str | None = None) -> Task:
    """An ack Task with an addressee, and optionally a deadline and a terminal status.

    `escalation` is what the escalation recorded on a Task it failed (#204); None is a Task without
    the record, as every one written before #204.

    `owner_display=None` is the shape the LIVE ledger actually writes (#130): the comms agent
    carries the requester reference verbatim and never dereferences it, so there is no display on
    the resource. Both shapes are exercised on purpose. A fixture that only ever carried a display
    is what let a page ship that offered a covering physician a bare uuid to acknowledge on behalf
    of, which is the #118 lesson landing a second time on this surface.
    """
    owner_ref = Reference(reference=f"Practitioner/{owner}", display=owner_display) \
        if owner_display else Reference(reference=f"Practitioner/{owner}")
    kwargs: dict = {
        "id": task_id, "status": status,
        "focus": Reference(reference="Communication/comm-1"),
        "owner": owner_ref,
    }
    if deadline:
        kwargs["restriction"] = TaskRestriction(period=Period(end=deadline))
    if escalation:
        kwargs["extension"] = [Extension(url=ESCALATION_OUTCOME_URL, valueCode=escalation)]
    return Task(**kwargs)


def _rig_for(task: Task, provider_uuid: str | None = "prov-ref",
             provider_names: dict | None = None):
    ledger = FakeLedger(task=task)
    identity = FakeIdentity(provider_uuid=provider_uuid, provider_names=provider_names)
    client = TestClient(create_app(
        orthanc=object(), assignment=object(),
        store=_NullStore(), ledger=ledger, identity=identity))
    # Signed in through the OpenMRS session, the only identity the ack accepts (#163).
    client.cookies.set("JSESSIONID", "sess-live")
    _as_the_ack_page(client)
    return client, ledger, identity

_PAST = "2020-01-01T00:00:00+00:00"
_FUTURE = "2999-01-01T00:00:00+00:00"


# --- #127: the acknowledger is not the addressee ----------------------------------------------

def test_a_non_addressee_is_told_before_the_click_who_it_was_sent_to(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ident = _rig_for(_addressed_task(owner="prov-someone-else"))
    r = client.get(f"/ack/task-7?sig={_sig()}")
    assert r.status_code == 200
    body = html_mod.unescape(r.text)
    assert "Dr Addressee" in body            # who it was actually sent to
    assert "on their behalf" in body         # and what pressing the button will mean
    assert "Acknowledge on their behalf" in body


def test_a_non_addressee_ack_is_recorded_naming_both_parties(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ident = _rig_for(_addressed_task(owner="prov-someone-else"))
    r = client.post(f"/ack/task-7?sig={_sig()}")
    assert r.status_code == 200
    assert ledger.calls[0]["acknowledged_by"] == "Dr Referrer (uuid-ref)"
    assert ledger.calls[0]["on_behalf_of"] == "Dr Addressee"
    body = html_mod.unescape(r.text)
    assert "on behalf of Dr Addressee" in body


def test_the_addressee_acking_their_own_result_says_nothing_about_delegation(monkeypatch):
    """The ordinary case must not grow scary copy: prov-ref owns it and prov-ref is acking."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ident = _rig_for(_addressed_task(owner="prov-ref"))
    body = html_mod.unescape(client.get(f"/ack/task-7?sig={_sig()}").text)
    assert "on their behalf" not in body
    client.post(f"/ack/task-7?sig={_sig()}")
    assert ledger.calls[0]["on_behalf_of"] is None


def test_an_unresolvable_provider_is_not_treated_as_a_mismatch(monkeypatch):
    """#127's load-bearing degradation. `currentProvider` is null for a user with no Provider
    record, and the lookups that would map it 403 under the fleet's least-privilege credentials.
    Calling that a mismatch would mislabel every such clinician as acknowledging on someone
    else's behalf; refusing on it would lock them out entirely."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ident = _rig_for(_addressed_task(owner="prov-someone-else"), provider_uuid=None)
    r = client.post(f"/ack/task-7?sig={_sig()}")
    assert r.status_code == 200                      # still lands
    assert ledger.calls[0]["on_behalf_of"] is None   # and is not claimed to be delegated


def test_a_task_with_no_owner_is_not_a_mismatch(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ident = _rig_for(_open_task())
    client.post(f"/ack/task-7?sig={_sig()}")
    assert ledger.calls[0]["on_behalf_of"] is None


# --- #128: the window has lapsed ---------------------------------------------------------------

def test_a_late_ack_is_announced_as_late_before_the_click(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ident = _rig_for(_addressed_task(deadline=_PAST))
    body = html_mod.unescape(client.get(f"/ack/task-7?sig={_sig()}").text)
    assert "closed at" in body and "late" in body
    assert "Record late acknowledgement" in body
    # the old unconditional promise must be gone
    assert "This closes the care team's escalation clock" not in body


def test_a_late_ack_after_escalation_says_on_call_remains_responsible(monkeypatch):
    """The sentence that made the live reproduction misleading rather than merely wrong."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ident = _rig_for(_addressed_task(deadline=_PAST, status=TaskStatus.FAILED,
                                                 escalation=ESCALATION_PAGED))
    body = html_mod.unescape(client.get(f"/ack/task-7?sig={_sig()}").text)
    assert "On-call has already been paged" in body
    assert "remains responsible" in body


def test_a_late_ack_does_not_erase_the_lapse(monkeypatch):
    """The core of #128: an escalated Task keeps FAILED, and the deadline it missed is recorded."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    task = _addressed_task(deadline=_PAST, status=TaskStatus.FAILED, escalation=ESCALATION_PAGED)
    client, ledger, _ident = _rig_for(task)
    r = client.post(f"/ack/task-7?sig={_sig()}")
    assert r.status_code == 200
    assert ledger.calls[0]["late_deadline_iso"] is not None
    body = html_mod.unescape(r.text)
    assert "LATE" in body
    assert "does not stand them down" in body
    assert "escalation clock for this result is now closed" not in body


def test_an_ack_inside_the_window_is_not_late(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ident = _rig_for(_addressed_task(deadline=_FUTURE))
    body = html_mod.unescape(client.get(f"/ack/task-7?sig={_sig()}").text)
    assert "late" not in body.lower()
    assert "This closes the care team's escalation clock" in body
    client.post(f"/ack/task-7?sig={_sig()}")
    assert ledger.calls[0]["late_deadline_iso"] is None


def test_a_task_with_no_deadline_is_never_late(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ident = _rig_for(_addressed_task())
    client.post(f"/ack/task-7?sig={_sig()}")
    assert ledger.calls[0]["late_deadline_iso"] is None


def test_both_anomalies_at_once_are_both_stated(monkeypatch):
    """A covering physician acknowledging a result that already escalated. The page has to carry
    both facts without either hiding the other."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ident = _rig_for(
        _addressed_task(owner="prov-someone-else", deadline=_PAST, status=TaskStatus.FAILED,
                        escalation=ESCALATION_PAGED))
    body = html_mod.unescape(client.get(f"/ack/task-7?sig={_sig()}").text)
    assert "Dr Addressee" in body and "on their behalf" in body
    assert "late" in body and "On-call has already been paged" in body
    client.post(f"/ack/task-7?sig={_sig()}")
    assert ledger.calls[0]["on_behalf_of"] == "Dr Addressee"
    assert ledger.calls[0]["late_deadline_iso"] is not None


# --- #130: the addressee has to be readable, not a uuid ----------------------------------------
#
# Found by running !180 on the demo host, 2026-08-24. The delegation copy was correct and the
# ledger note was correct, but both named the addressee `Practitioner/718bc49a-...` because the
# LIVE Task.owner carries no display and the fixture above always did. A covering physician was
# asked to acknowledge on behalf of a uuid, which defeats the safeguard #127's decision rests on.

_LIVE_SHAPE = dict(owner="prov-someone-else", owner_display=None)   # what the ledger really writes
_NAMES = {"prov-someone-else": "dr.reyes - Marisol Reyes"}


def test_a_display_less_owner_is_named_from_the_provider_record(monkeypatch):
    """The #130 reproduction, inverted. The owner reference has no display, exactly as the live
    ledger writes it, and the page must still name a human."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, ident = _rig_for(_addressed_task(**_LIVE_SHAPE), provider_names=_NAMES)
    body = html_mod.unescape(client.get(f"/ack/task-7?sig={_sig()}").text)
    assert "dr.reyes - Marisol Reyes" in body
    assert "Practitioner/prov-someone-else" not in body    # the raw reference is gone
    assert ident.name_lookups[0][0] == "prov-someone-else"  # looked up by the OWNER's uuid


def test_the_ledger_note_names_the_addressee_the_same_way_the_page_does(monkeypatch):
    """One resolution feeds both, so the audit record and the confirmation page cannot tell
    different stories about the same acknowledgement."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task(**_LIVE_SHAPE), provider_names=_NAMES)
    page = html_mod.unescape(client.get(f"/ack/task-7?sig={_sig()}").text)
    result = html_mod.unescape(client.post(f"/ack/task-7?sig={_sig()}").text)
    assert ledger.calls[0]["on_behalf_of"] == "dr.reyes - Marisol Reyes"
    for surface in (page, result):
        assert "dr.reyes - Marisol Reyes" in surface
        assert "Practitioner/prov-someone-else" not in surface


def test_an_unresolvable_name_falls_back_to_the_reference_and_still_acks(monkeypatch):
    """Best-effort by construction: OpenMRS being slow, down or stingy with privileges costs a
    name, never the acknowledgement. This is the degradation #127 already insisted on, one field
    further in."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task(**_LIVE_SHAPE), provider_names={})  # lookup misses
    r = client.post(f"/ack/task-7?sig={_sig()}")
    assert r.status_code == 200                                          # the ack still lands
    assert ledger.calls[0]["on_behalf_of"] == "Practitioner/prov-someone-else"
    assert "on behalf of" in html_mod.unescape(r.text)                   # still declared delegated


def test_an_owner_that_already_has_a_display_is_not_looked_up(monkeypatch):
    """The resource answering the question already means no request is earned."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, ident = _rig_for(_addressed_task(owner="prov-someone-else"),
                                     provider_names=_NAMES)
    body = html_mod.unescape(client.get(f"/ack/task-7?sig={_sig()}").text)
    assert "Dr Addressee" in body
    assert ident.name_lookups == []


def test_the_ordinary_same_person_ack_costs_no_lookup(monkeypatch):
    """The common path must not pay for the rare one: no mismatch, no request."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, ident = _rig_for(_addressed_task(owner="prov-ref", owner_display=None),
                                provider_names=_NAMES)
    client.get(f"/ack/task-7?sig={_sig()}")
    client.post(f"/ack/task-7?sig={_sig()}")
    assert ident.name_lookups == []


def test_the_name_is_read_with_the_callers_own_credential_not_a_service_account(monkeypatch):
    """worklist-api holds no OpenMRS credentials (#75 least privilege), and reading as the caller
    means this page can never surface what that clinician could not already read in the RIS."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, ident = _rig_for(_addressed_task(**_LIVE_SHAPE), provider_names=_NAMES)

    client.get(f"/ack/task-7?sig={_sig()}")
    _, cookie_proof = ident.name_lookups[-1]
    assert cookie_proof.cookies == {"JSESSIONID": "sess-live"} and cookie_proof.auth is None


# --- #139: the tap also says what has been done so far -----------------------------------------
#
# Feedback at SIIM CAIMI26, 2026-10-26: in a similar deployed system, physicians acknowledged
# critical results but did not always act on them. Acknowledging is not acting, and a record that
# holds only WHO and WHEN cannot tell the two apart.
#
# `_press` works from what the page renders rather than POSTing a constant, for the reason the #76
# arc 2 comment in ack.py gives: a test that POSTs the endpoint directly passes whether or not the
# button on the page could ever send that request.

_ANSWERS = [   # the order is part of the design, see _DISPOSITIONS
    ("seen-action-pending", "Seen, action pending"),
    ("patient-contacted", "Patient contacted"),
    ("test-or-treatment-ordered", "Test or treatment ordered"),
    ("follow-up-scheduled", "Follow-up scheduled"),
    ("already-known-no-action-needed", "Already known, no action needed"),
    ("other", "Other"),
]
_CLOCK_CLOSED = "escalation clock for this result is now closed"


def _url() -> str:
    return f"http://testserver/ack/task-7?sig={_sig()}"


def _buttons(page: str) -> list[tuple[str, str]]:
    """Every answer button on the page, as (submitted value, label)."""
    return [(html_mod.unescape(value), html_mod.unescape(label)) for value, label in re.findall(
        r'<button\b[^>]*\bname="disposition"[^>]*\bvalue="([^"]*)"[^>]*>([^<]*)</button>', page)]


def _press(client, code: str):
    """What a browser does when this button is tapped: read the form off the rendered page, resolve
    its action against the page's URL, and POST the pressed button's name=value form-encoded."""
    page = client.get(_url()).text
    assert code in [value for value, _ in _buttons(page)], f"the page offers no {code} button"
    return client.post(urljoin(_url(), _form_action(page)), data={"disposition": code})


def test_every_answer_is_a_button_on_the_one_form(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task())
    page = client.get(_url()).text
    assert _buttons(page) == _ANSWERS
    assert page.count("<form") == 1
    # No other submit: a button without a name and value would attest while recording no answer.
    assert page.count("<button") == len(_ANSWERS)
    assert ledger.completed == []                    # rendering them still changes nothing


@pytest.mark.parametrize("task_kwargs, act", [
    ({}, "Acknowledge"),
    ({"owner": "prov-someone-else"}, "Acknowledge on their behalf"),
    ({"deadline": _PAST}, "Record late acknowledgement"),
])
def test_the_page_says_what_the_tap_attests_above_the_buttons(monkeypatch, task_kwargs, act):
    """The buttons now name answers, so the line above them has to carry what #127 and #128 made
    the old single button say. A covering physician must still read "on their behalf" before the
    tap, and a late one must still read "late"."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ident = _rig_for(_addressed_task(**task_kwargs))
    page = client.get(_url()).text
    line = f"<strong>{act}</strong> by choosing what has been done so far"
    assert line in page
    assert page.index(line) < page.index("<form")


@pytest.mark.parametrize("code, label", _ANSWERS)
def test_pressing_a_button_records_that_answer_and_closes_the_clock(monkeypatch, code, label):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task())
    r = _press(client, code)
    assert r.status_code == 200
    assert ledger.completed == [("task-7", "Dr Referrer (uuid-ref)")]
    assert ledger.calls[0]["disposition"] == code
    body = html_mod.unescape(r.text)
    assert f"Status recorded: {label}." in body      # the result page mirrors what was recorded
    assert _CLOCK_CLOSED in body                     # every answer closes it the same way


def test_a_post_with_no_answer_still_acknowledges(monkeypatch):
    """A page left open across a deploy posts no answer. That is still a physician acknowledging a
    critical result, and refusing them would leave the escalation clock running against someone
    acting in good faith."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task())
    r = client.post(_url())
    assert r.status_code == 200
    assert ledger.completed == [("task-7", "Dr Referrer (uuid-ref)")]
    assert ledger.calls[0]["disposition"] is None
    assert "Status recorded" not in r.text


@pytest.mark.parametrize("post_kwargs", [
    {"data": {"disposition": "<script>alert(1)</script>"}},   # not one of ours
    {"data": {"disposition": ""}},
    {"data": {"something_else": "patient-contacted"}},
    {"content": b"\xff\xfe%zz&&==",                           # not even valid text
     "headers": {"content-type": "application/x-www-form-urlencoded"}},
    {"json": {"disposition": "patient-contacted"}},           # not a form submit
], ids=["unknown-value", "blank", "other-field", "malformed", "json"])
def test_only_a_recognised_answer_is_recorded_and_the_ack_lands_anyway(monkeypatch, post_kwargs):
    """Nothing a client typed reaches the ledger or the page, and none of it costs the ack."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task())
    r = client.post(_url(), **post_kwargs)
    assert r.status_code == 200
    assert ledger.completed == [("task-7", "Dr Referrer (uuid-ref)")]
    assert ledger.calls[0]["disposition"] is None
    body = html_mod.unescape(r.text)
    assert "Status recorded" not in body and "<script>" not in body


def test_the_query_string_cannot_supply_the_answer(monkeypatch):
    """Only a button press answers, so no link can be crafted to pre-fill "patient contacted"."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task())
    client.post(_url() + "&disposition=patient-contacted")
    assert ledger.calls[0]["disposition"] is None


def test_a_get_carrying_an_answer_still_attests_nothing(monkeypatch):
    """The prefetch-safety property holds for the new field too."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task())
    r = client.get(_url() + "&disposition=patient-contacted")
    assert r.status_code == 200
    assert ledger.completed == []


def test_the_answer_travels_with_a_delegated_late_escalated_ack(monkeypatch):
    """All three facts belong on the one record, and answering must not soften the page's claim
    that on-call stays responsible."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(
        _addressed_task(owner="prov-someone-else", deadline=_PAST, status=TaskStatus.FAILED,
                        escalation=ESCALATION_PAGED))
    r = _press(client, "patient-contacted")
    call = ledger.calls[0]
    assert call["disposition"] == "patient-contacted"
    assert call["on_behalf_of"] == "Dr Addressee"
    assert call["late_deadline_iso"] is not None
    body = html_mod.unescape(r.text)
    assert "Status recorded: Patient contacted." in body
    assert "does not stand them down" in body
    assert _CLOCK_CLOSED not in body


@pytest.mark.parametrize("task_kwargs", [{}, {"deadline": _PAST}], ids=["in-time", "late"])
def test_pending_says_not_to_count_on_a_reminder(monkeypatch, task_kwargs):
    """Whether a reminder follows depends on a deployment switch and on the chart (#139 step 2), not
    on the button, and it goes to the ordering physician, who may not be the one tapping. A
    physician who assumes the system will chase a pending action is the failure #139 exists to
    prevent."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ident = _rig_for(_addressed_task(**task_kwargs))
    body = html_mod.unescape(_press(client, "seen-action-pending").text)
    assert "Do not count on a reminder: record the follow-up in the chart." in body


@pytest.mark.parametrize("code", [code for code, _ in _ANSWERS if code != "seen-action-pending"])
def test_only_pending_talks_about_reminders(monkeypatch, code):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ident = _rig_for(_addressed_task())
    assert "reminder" not in html_mod.unescape(_press(client, code).text).lower()


def test_pending_after_an_escalation_leaves_responsibility_with_on_call(monkeypatch):
    """The reminder line would contradict the line above it: on-call was paged and remains
    responsible."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ident = _rig_for(_addressed_task(deadline=_PAST, status=TaskStatus.FAILED,
                                                 escalation=ESCALATION_PAGED))
    body = html_mod.unescape(_press(client, "seen-action-pending").text)
    assert "remains responsible" in body
    assert "Do not count on a reminder" not in body


# --- #204: on-call is named only when the escalation recorded that it paged someone ---------------
# The escalation marks the Task FAILED before it looks for on-call, and with nobody on call it pages
# nobody. FAILED alone does not say which.

def test_a_late_ack_after_an_escalation_that_paged_nobody_says_nobody_else_was_paged(monkeypatch):
    """Telling this physician that on-call has the result would leave it with nobody."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ = _rig_for(_addressed_task(deadline=_PAST, status=TaskStatus.FAILED,
                                            escalation=ESCALATION_NOBODY_PAGED))
    page = html_mod.unescape(client.get(_url()).text)
    assert "late" in page and "Nobody else has been paged about this result." in page
    assert "on-call" not in page.lower()
    body = html_mod.unescape(_press(client, "seen-action-pending").text)
    assert "LATE" in body and "Nobody else has been paged about this result." in body
    assert "on-call" not in body.lower()
    # Nobody else holds the result, so the line that leaves it with on-call is not there either.
    assert "Do not count on a reminder: record the follow-up in the chart." in body


def test_a_late_ack_on_a_task_without_the_record_says_nothing_about_who_was_paged(monkeypatch):
    """Every Task an escalation failed before #204 carries no record, so whether anyone was paged is
    not known. The page says neither."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ = _rig_for(_addressed_task(deadline=_PAST, status=TaskStatus.FAILED))
    page = html_mod.unescape(client.get(_url()).text)
    assert "late" in page
    assert "on-call" not in page.lower() and "paged" not in page
    body = html_mod.unescape(_press(client, "patient-contacted").text)
    assert "LATE" in body
    assert "on-call" not in body.lower() and "paged" not in body


def test_a_second_tap_cannot_change_the_recorded_answer(monkeypatch):
    """Already acknowledged means never re-written, whichever button the second tap names. The
    page must also not say nothing more is needed: the earlier answer may have been "pending"."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task(status=TaskStatus.COMPLETED))
    r = client.post(_url(), data={"disposition": "patient-contacted"})
    assert r.status_code == 200
    assert ledger.calls == []
    body = html_mod.unescape(r.text).lower()
    assert "already acknowledged" in body
    assert "nothing further is needed" not in body


# --- #147: re-tapping an escalated Task ----------------------------------------------------------
# A late ack on a FAILED Task keeps FAILED (#128), so the status cannot say it was acknowledged.
# The note can.

def test_a_second_tap_on_an_escalated_task_writes_nothing(monkeypatch):
    """The live #147 shape: tap, tap again. One note, and the second tap sees the done page."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task(deadline=_PAST, status=TaskStatus.FAILED))
    first = _press(client, "seen-action-pending")
    assert "already acknowledged" not in html_mod.unescape(first.text).lower()
    second = client.post(_url(), data={"disposition": "patient-contacted"})
    assert second.status_code == 200
    assert "already acknowledged" in html_mod.unescape(second.text).lower()
    assert len(ledger.calls) == 1
    assert len(ledger.task.note) == 1
    assert ledger.task.status == TaskStatus.FAILED  # the miss still stands


def test_get_on_an_acknowledged_escalated_task_offers_no_button(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    task = _addressed_task(deadline=_PAST, status=TaskStatus.FAILED)
    task.note = [{"text": "late acknowledgement by Dr Referrer (uuid-ref); deadline was "
                          + _PAST, "time": _PAST}]
    client, ledger, _ = _rig_for(task)
    r = client.get(_url())
    assert "already acknowledged" in html_mod.unescape(r.text).lower()
    assert _buttons(r.text) == []
    assert ledger.calls == []


def test_an_escalated_task_nobody_acknowledged_still_offers_the_buttons(monkeypatch):
    """FAILED alone is not "acknowledged": a physician who never tapped must still be able to."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ = _rig_for(_addressed_task(deadline=_PAST, status=TaskStatus.FAILED))
    assert _buttons(client.get(_url()).text)


# --- a second tap, and how much of a tap is read (#139) -------------------------------------------

_NOTHING_RECORDED = "This tap recorded nothing: the earlier acknowledgement stands."
_FORM = {"content-type": "application/x-www-form-urlencoded"}


@pytest.mark.parametrize("task_kwargs", [{}, {"deadline": _PAST, "status": TaskStatus.FAILED}],
                         ids=["acknowledged", "escalated-then-acknowledged-late"])
def test_a_second_tap_is_told_its_answer_was_not_recorded(monkeypatch, task_kwargs):
    """A page left open, then pressed again with a different answer. The first answer stands, and
    the second tap is told so, rather than the answer being dropped in silence."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task(**task_kwargs))
    assert _NOTHING_RECORDED not in html_mod.unescape(_press(client, "seen-action-pending").text)
    second = client.post(_url(), data={"disposition": "patient-contacted"})
    assert [call["disposition"] for call in ledger.calls] == ["seen-action-pending"]
    body = html_mod.unescape(second.text)
    assert "already acknowledged" in body.lower() and _NOTHING_RECORDED in body
    assert "Status recorded" not in body
    # Opening the link again is not a tap, so that page does not talk about one.
    again = html_mod.unescape(client.get(_url()).text)
    assert "already acknowledged" in again.lower() and _NOTHING_RECORDED not in again


def _padded(total: int) -> bytes:
    """A body of exactly `total` bytes whose FIRST field is a valid answer."""
    head = b"disposition=patient-contacted&pad="
    return head + b"x" * (total - len(head))


def test_a_body_no_larger_than_our_form_could_be_is_read(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task())
    r = client.post(_url(), content=_padded(ack_module._MAX_FORM_BYTES), headers=_FORM)
    assert r.status_code == 200
    assert ledger.calls[0]["disposition"] == "patient-contacted"


def test_a_larger_body_is_not_our_form_and_the_ack_lands_without_an_answer(monkeypatch):
    """The answer is right there in the first field, and it is still not taken: a body this size
    did not come from the page, so none of it is read."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task())
    r = client.post(_url(), content=_padded(ack_module._MAX_FORM_BYTES + 1), headers=_FORM)
    assert r.status_code == 200
    assert ledger.completed == [("task-7", "Dr Referrer (uuid-ref)")]
    assert ledger.calls[0]["disposition"] is None


def _request(chunks: list[bytes], headers: dict | None = None, disconnect: bool = False):
    """A bare ASGI request whose body arrives in `chunks`, counting how many were asked for."""
    asked = {"n": 0}
    messages = [{"type": "http.request", "body": chunk,
                 "more_body": i < len(chunks) - 1 or disconnect} for i, chunk in enumerate(chunks)]
    if disconnect:
        messages.append({"type": "http.disconnect"})

    async def receive():
        asked["n"] += 1
        return messages.pop(0)

    scope = {"type": "http", "method": "POST", "path": "/ack/task-7", "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
    return Request(scope, receive), asked


def test_a_declared_oversize_body_is_never_read():
    request, asked = _request([_padded(5000)], headers={"content-length": "5000"})
    assert asyncio.run(ack_module._submitted_disposition(request)) is None
    assert asked["n"] == 0


def test_a_streamed_body_stops_being_read_once_it_is_too_large():
    """No Content-Length to go by, so the bound has to hold while the body arrives."""
    chunk = b"x" * 600
    request, asked = _request([b"disposition=patient-contacted&pad=", chunk, chunk, chunk, chunk])
    assert asyncio.run(ack_module._submitted_disposition(request)) is None
    assert asked["n"] == 3, "stopped at the chunk that crossed the bound"


def test_a_small_streamed_body_is_read_whole():
    request, _ = _request([b"disposition=patient", b"-contacted"])
    assert asyncio.run(ack_module._submitted_disposition(request)) == "patient-contacted"


def test_a_tap_whose_body_never_arrived_records_nothing(monkeypatch):
    """The client went away mid-request. That is not a completed tap, so nothing is attested, and
    the physician's retry lands as a first tap, answer included."""
    request, _ = _request([b"disposition=pat"], disconnect=True)
    with pytest.raises(ClientDisconnect):
        asyncio.run(ack_module._submitted_disposition(request))

    async def _gone(request):
        raise ClientDisconnect()

    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    real = ack_module._submitted_disposition
    monkeypatch.setattr(ack_module, "_submitted_disposition", _gone)
    client, ledger, _ = _rig_for(_addressed_task())
    r = client.post(_url(), data={"disposition": "patient-contacted"})
    assert r.status_code == 400 and ledger.calls == []
    monkeypatch.setattr(ack_module, "_submitted_disposition", real)
    retry = client.post(_url(), data={"disposition": "patient-contacted"})
    assert retry.status_code == 200 and ledger.calls[0]["disposition"] == "patient-contacted"


@pytest.mark.parametrize("url, session, headers, task_kwargs, expected", [
    ("http://testserver/ack/task-7?sig=forged", "sess-live", {}, {}, 403),
    (None, None, {}, {}, 401),
    (None, "sess-expired", {}, {}, 401),
    (None, "sess-live", {"Sec-Fetch-Site": "cross-site"}, {}, 403),
    (None, "sess-live", {}, {"status": TaskStatus.COMPLETED}, 200),
], ids=["forged-link", "no-session", "expired-session", "from-another-site", "already-acknowledged"])
def test_the_body_is_only_read_for_a_tap_that_will_be_recorded(monkeypatch, url, session, headers,
                                                               task_kwargs, expected):
    """Nobody who cannot acknowledge gets this endpoint to read what they sent."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    read = []

    async def _spy(request):
        read.append(1)
        return None

    monkeypatch.setattr(ack_module, "_submitted_disposition", _spy)
    client, ledger, _ = _rig_for(_addressed_task(**task_kwargs))
    client.cookies.clear()
    if session:
        client.cookies.set("JSESSIONID", session)
    r = client.post(url or _url(), content=_padded(4000), headers={**_FORM, **headers})
    assert r.status_code == expected
    assert read == [] and ledger.calls == []


# --- #166: the POST must come from the ack page ---------------------------------------------------
# The link is in the chart and the notification, and the session cookie rides along on any POST,
# so neither stops another page (or a script) from submitting the acknowledgement.

def _bare_rig(monkeypatch, **headers):
    """A signed-in client that sends ONLY the given provenance headers, nothing defaulted."""
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, ident = _rig_for(_addressed_task())
    del client.headers["Sec-Fetch-Site"]
    client.headers.update(headers)
    return client, ledger, ident


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
    {"Sec-Fetch-Site": "none"},
    {"Origin": "https://evil.example"},
    {"Origin": "null"},
    {"Referer": "https://evil.example/page"},
    {},  # curl, a scanner: no provenance at all
])
def test_a_post_not_from_the_ack_page_records_nothing(monkeypatch, headers):
    client, ledger, ident = _bare_rig(monkeypatch, **headers)
    r = client.post(_url(), data={"disposition": "patient-contacted"})
    assert r.status_code == 403
    assert ledger.calls == []
    assert ident.session_attempts == []  # refused before the session is used
    body = html_mod.unescape(r.text)
    assert "not recorded" in body
    assert "Open the acknowledgement page" in body


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "same-origin"},
    {"Origin": "http://testserver"},
    {"Referer": "http://testserver/ack/task-7?sig=x"},
    # Behind a proxy that drops the port and changes the scheme: still the same host.
    {"Origin": "https://testserver:3000"},
])
def test_a_post_from_the_ack_page_is_recorded(monkeypatch, headers):
    client, ledger, _ = _bare_rig(monkeypatch, **headers)
    r = client.post(_url(), data={"disposition": "patient-contacted"})
    assert r.status_code == 200
    assert len(ledger.calls) == 1


def test_sec_fetch_site_wins_over_a_matching_origin(monkeypatch):
    client, ledger, _ = _bare_rig(monkeypatch, **{"Sec-Fetch-Site": "cross-site",
                                                  "Origin": "http://testserver"})
    assert client.post(_url()).status_code == 403
    assert ledger.calls == []


def test_a_forged_link_is_still_refused_by_its_signature_first(monkeypatch):
    client, ledger, _ = _bare_rig(monkeypatch, **{"Origin": "https://evil.example"})
    r = client.post("/ack/task-7?sig=forged")
    assert r.status_code == 403
    assert "invalid acknowledgement link" in r.text


def test_the_get_page_needs_no_provenance(monkeypatch):
    """Opening the link from a mail client or the chart is cross-site by nature. Only the POST is
    held to the page."""
    client, _, _ = _bare_rig(monkeypatch, **{"Sec-Fetch-Site": "cross-site"})
    r = client.get(_url())
    assert r.status_code == 200 and _buttons(r.text)


# --- #191: every HTML page from the ack routes carries the page headers ---------------------------
# The ack page shows a critical result's context and carries the acknowledge action. Without these
# it could be framed by another site, kept in a shared browser's cache, and send its URL (with the
# signed token) as a referrer when the reader follows a link away.

from pathlib import Path  # noqa: E402

from page_headers import PAGE_HEADERS  # noqa: E402

_PAGE = {
    "cache-control": "no-store",
    "x-frame-options": "DENY",
    "content-security-policy": "frame-ancestors 'none'",
    "referrer-policy": "no-referrer",
}


def _has_page_headers(r) -> None:
    assert "text/html" in r.headers["content-type"]
    for name, value in _PAGE.items():
        assert r.headers.get(name) == value, (name, r.headers.get(name))


def test_the_shared_set_is_the_one_the_issue_names():
    assert {k.lower(): v for k, v in PAGE_HEADERS.items()} == _PAGE


def test_the_confirm_page_carries_the_page_headers(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ = _rig_for(_addressed_task())
    r = client.get(_url())
    assert _buttons(r.text)  # it is the confirm page
    _has_page_headers(r)


def test_the_result_page_carries_the_page_headers(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, ledger, _ = _rig_for(_addressed_task())
    r = _press(client, "patient-contacted")
    assert r.status_code == 200 and len(ledger.calls) == 1
    _has_page_headers(r)


def test_the_already_acknowledged_page_carries_the_page_headers(monkeypatch):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    client, _, _ = _rig_for(_addressed_task(status=TaskStatus.COMPLETED))
    r = client.get(_url())
    assert "already acknowledged" in html_mod.unescape(r.text).lower()
    _has_page_headers(r)


def test_the_error_pages_carry_the_page_headers(monkeypatch):
    # 403: a POST that did not come from the page (#166).
    client, _, _ = _bare_rig(monkeypatch, **{"Origin": "https://evil.example"})
    r = client.post(_url(), data={"disposition": "patient-contacted"})
    assert r.status_code == 403
    _has_page_headers(r)
    # 401: a POST with no OpenMRS session.
    client, _, _ = _rig_for(_addressed_task())
    client.cookies.clear()
    r = client.post(_url(), data={"disposition": "patient-contacted"})
    assert r.status_code == 401
    _has_page_headers(r)


def test_the_sign_in_redirect_is_not_stored(rig):
    client, _, _ = rig
    r = client.get("/ack/task-7", params={"sig": _sig()}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["cache-control"] == "no-store"


def test_both_public_ack_routes_reach_this_handler_with_its_headers_untouched():
    """/openmrs/ack/ (Caddy) and the legacy /reading-api/ack/ (the viewer's nginx) both strip their
    prefix and proxy here, so the headers above are the ones the browser gets on either route.
    This pins that neither proxy hides, overrides or adds a header on the way."""
    root = Path(__file__).resolve().parents[3]
    caddy = (root / "docker" / "caddy" / "Caddyfile").read_text()
    block = caddy[caddy.index("/openmrs/ack"):]
    block = block[:block.index("}")]
    assert "strip_prefix /openmrs" in block and "reverse_proxy worklist-api:8107" in block
    assert "header" not in block
    nginx = (root / "docker" / "ohif" / "default.conf").read_text()
    block = nginx[nginx.index("location /reading-api/ack/"):]
    block = block[:block.index("\n    }")]
    assert "proxy_pass $worklist_api_upstream" in block
    for directive in ("proxy_hide_header", "add_header", "proxy_ignore_headers", "more_set_headers"):
        assert directive not in block, directive


def test_the_forged_link_and_unknown_task_errors_carry_the_page_headers_too(rig):
    """Not HTML pages (FastAPI answers these in JSON), but the same routes and the same risks: a
    shared cache, a framing site, a referrer carrying the token. So the same headers."""
    client, ledger, _ = rig
    forged = client.get("/ack/task-7", params={"sig": "not-a-real-signature"})
    ledger.task = None  # as in test_unknown_task_is_404
    client.cookies.set("JSESSIONID", "sess-live")
    unknown = client.get("/ack/task-404", params={"sig": _sig("task-404")})
    for r in (forged, unknown):
        assert r.status_code in (403, 404)
        for name, value in _PAGE.items():
            assert r.headers.get(name) == value, (r.status_code, name)


# --- #182: after the ledger has the ack, the workflow is told ------------------------------------

class _RecordingRelay:
    def __init__(self, ledger: FakeLedger, *, raises: bool = False):
        self.ledger, self.raises, self.told = ledger, raises, []

    async def __call__(self, task_id: str) -> bool:
        # Told only once the ledger write has happened: the workflow reads the ledger next.
        assert self.ledger.completed, "the workflow was told before the ledger had the ack"
        self.told.append(task_id)
        return True


def _rig_with_relay(monkeypatch, task: Task):
    monkeypatch.setenv("CRITCOM_ACK_HMAC_SECRET", _SECRET)
    ledger = FakeLedger(task=task)
    relay = _RecordingRelay(ledger)
    client = TestClient(create_app(
        orthanc=object(), assignment=object(), store=_NullStore(), ledger=ledger,
        identity=FakeIdentity(), ack_relay=relay))
    _as_the_ack_page(client)
    client.cookies.set("JSESSIONID", "sess-live")
    return client, ledger, relay


def test_an_ack_tells_the_workflow_after_the_ledger_write(monkeypatch):
    client, ledger, relay = _rig_with_relay(monkeypatch, _open_task())
    assert client.post("/ack/task-7", params={"sig": _sig()}).status_code == 200
    assert relay.told == ["task-7"]


def test_neither_the_confirm_page_nor_a_re_tap_tells_the_workflow(monkeypatch):
    client, ledger, relay = _rig_with_relay(monkeypatch, _open_task())
    client.get("/ack/task-7", params={"sig": _sig()})          # the page asks, changes nothing
    ledger.task.status = TaskStatus.COMPLETED
    client.post("/ack/task-7", params={"sig": _sig()})         # already acknowledged
    assert relay.told == []


# --- #241: the Finding line names the finding, not the notification written around it ------

# A sample in the format agents/communications/composer.py asks the model for. With the composer
# on, this is what payload[0] holds. Every test above gives the page a plain label there, which
# is why none of them saw the page print a notification as the finding.
_COMPOSED = (
    "**Critical Results Communication Protocol**\n\n"
    "**Finding:** A pneumothorax is present and needs urgent clinical review.\n"
    "**ACR Category:** Cat1 \u2014 an immediately life-threatening finding.\n\n"
    "**Action plan:**\n"
    "- The ordering physician has been notified via pager and EHR inbox.\n"
    "- Acknowledge within 60 minutes; an unacknowledged result escalates to the on-call\n"
    "  provider on a shorter window.")


def _notification(message: str, label: str | None = "pneumothorax") -> Communication:
    return Communication(
        status="in-progress",
        payload=[CommunicationPayload(contentString=message)],
        extension=[Extension(url=FINDING_LABEL_URL, valueString=label)] if label else [])


def test_a_composed_notification_shows_as_its_label_on_all_three_pages(rig):
    """Seen on the demo host on 2026-12-27: the page read "Finding: **Critical Results
    Communication Protocol** **Finding:** ..." and went on through the action plan."""
    client, ledger, identity = rig
    ledger.comm = _notification(_COMPOSED)
    client.cookies.set("JSESSIONID", "sess-live")

    confirm = client.get("/ack/task-7", params={"sig": _sig()})
    receipt = client.post("/ack/task-7", params={"sig": _sig()},
                          data={"disposition": "seen-action-pending"})
    already = client.get("/ack/task-7", params={"sig": _sig()})

    assert "<h1 style=\"font-size:1.2em\">Acknowledge critical result</h1>" in confirm.text
    assert "Critical result acknowledged" in receipt.text
    assert "Already acknowledged" in already.text
    for page in (confirm, receipt, already):
        assert page.status_code == 200
        assert "<p>Finding: pneumothorax</p>" in page.text
        assert "**" not in page.text
        assert "Critical Results Communication Protocol" not in page.text
        assert "Action plan" not in page.text
    assert ledger.completed == [("task-7", "Dr Referrer (uuid-ref)")]


def test_an_escalated_result_keeps_its_mark_on_the_page(rig):
    """On-call reads "[ESCALATED] pneumothorax" today, and the label alone would drop the mark."""
    client, ledger, identity = rig
    ledger.comm = _notification("[ESCALATED] pneumothorax")
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.get("/ack/task-7", params={"sig": _sig()})
    assert "<p>Finding: [ESCALATED] pneumothorax</p>" in r.text


def test_a_notification_with_no_label_shows_its_message_as_before(rig):
    """One recorded before #199 has no label. Its message is all there is, and it is escaped."""
    client, ledger, identity = rig
    ledger.comm = _notification("Tension <b>pneumothorax</b>", label=None)
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.get("/ack/task-7", params={"sig": _sig()})
    assert "<p>Finding: Tension &lt;b&gt;pneumothorax&lt;/b&gt;</p>" in r.text


def test_the_label_is_escaped_like_any_other_text(rig):
    client, ledger, identity = rig
    ledger.comm = _notification(_COMPOSED, label="<script>alert(1)</script>")
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.get("/ack/task-7", params={"sig": _sig()})
    assert "<script>alert(1)" not in r.text and "&lt;script&gt;alert(1)" in r.text
