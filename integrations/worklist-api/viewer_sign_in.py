"""The OpenMRS session as the one sign-in for the reading worklist and the viewer (#163).

Before this, the viewer origin (worklist, viewer, images) sat behind ONE shared proxy login that
named no person: the worklist never knew who was reading, and reading then reporting took two
logins in the right order. OpenMRS scopes its `JSESSIONID` cookie to `Path=/openmrs`, so
requests for /reading, /viewer or /dicom-web never carry it. Hence a small bridge, served under
/openmrs/ where the cookie does arrive:

GET /viewer-session?next=<path>   public, at /openmrs/viewer-session
    With a live OpenMRS session: sets the viewer PASS (a short-lived, HMAC-signed cookie for
    Path=/ naming the user and provider) and sends the browser on to `next`. Without one: shows
    OpenMRS's own login page inside this page and continues once the session exists, so the
    password only ever goes to OpenMRS's own form. OpenMRS cannot bring the browser back by
    itself: its login page ignores a `?redirect=`, and its fallback to the referring page fails
    behind the TLS proxy, because Tomcat sees http while the browser reports https.
GET /viewer-session/me            public, at /openmrs/viewer-session/me
    Who is signed in, as JSON, plus a renewed pass. The worklist calls it on load (for
    StudyOpenedEvent.radiologistId) and the viewer every few minutes while someone is reading, so
    the pass outlives a long read, and a viewer left open still lets the OpenMRS session time out.
    401 without a session, never a Basic challenge.
GET /viewer-session/check         internal: the front door's forward_auth calls it directly
    204 for a valid pass. Otherwise a page load is sent to /openmrs/viewer-session, and anything
    else (an image or API fetch) gets a 401 JSON answer.

The pass lasts PASS_SECONDS. Viewer requests never carry the OpenMRS cookie, so a pass cannot be
re-checked against OpenMRS on every image fetch; instead it is short and renewed through /me
while the OpenMRS session lives. After an OpenMRS logout the viewer keeps working for at most
that long: the trade-off agreed for #163.

Signing key: VIEWER_SIGN_IN_SECRET when set (32 characters or more), else 32 random bytes per
process, so a restart only costs each reader one silent trip through the bridge.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Callable, NamedTuple, Optional
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from ack import Caller, OpenmrsIdentity
from page_headers import NO_STORE, PAGE_HEADERS

PASS_COOKIE = "lhrad_viewer"
PASS_SECONDS = 600
DEFAULT_NEXT = "/reading"
SIGN_IN_PATH = "/openmrs/viewer-session"
OPENMRS_LOGIN = "/openmrs/login.htm"
_VERSION = "v1"
SIGN_IN_MODES = ("shared", "openmrs")


def viewer_sign_in_mode() -> str:
    """The host's VIEWER_SIGN_IN, as the front door reads it: "openmrs" only when set so, else
    "shared" (Caddy's default). `/me` reports it (#167) because the bridge is routed in both modes
    and answers 401 to anyone without an OpenMRS session: only under "openmrs" does that 401 mean
    the viewer is about to lose its images."""
    mode = os.environ.get("VIEWER_SIGN_IN", "").strip().lower()
    return mode if mode in SIGN_IN_MODES else "shared"
_MAX_NEXT = 2048
# A path on this site: one leading slash, never `//host` or `/\host` (both of which a browser
# reads as another host), and no whitespace, backslash or control character anywhere.
_SAFE_PATH = re.compile(r"/(?![/\\])[^\s\\\x00-\x1f\x7f]*")
_TRAILING_UUID = re.compile(r"\s*\([0-9a-fA-F-]{36}\)$")
_NO_STORE = NO_STORE  # shared (#191), see page_headers.py


class ViewerPass(NamedTuple):
    user: str
    provider_uuid: str
    expires: int


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class PassSigner:
    """Issues and verifies the viewer pass: `v1.<payload>.<HMAC-SHA256 of v1.<payload>>`."""

    def __init__(self, secret: Optional[str] = None, now: Callable[[], float] = time.time):
        configured = os.environ.get("VIEWER_SIGN_IN_SECRET", "") if secret is None else secret
        if configured and len(configured) < 32:
            raise ValueError("VIEWER_SIGN_IN_SECRET must be at least 32 characters")
        self._key = configured.encode() if configured else secrets.token_bytes(32)
        self._now = now

    def issue(self, user: str, provider_uuid: Optional[str]) -> str:
        payload = json.dumps(
            {"u": user, "p": provider_uuid or "", "exp": int(self._now()) + PASS_SECONDS},
            separators=(",", ":"), sort_keys=True).encode()
        body = f"{_VERSION}.{_b64(payload)}"
        return f"{body}.{_b64(self._mac(body))}"

    def verify(self, value: str) -> Optional[ViewerPass]:
        """The pass's contents, or None for anything forged, altered, expired or malformed."""
        try:
            version, payload, mac = value.split(".")
            # Compared as encoded text: decoding first would accept a MAC with characters outside
            # the base64 alphabet inserted into it, because urlsafe_b64decode drops them.
            if version != _VERSION or not hmac.compare_digest(
                    mac.encode(), _b64(self._mac(f"{version}.{payload}")).encode()):
                return None
            data = json.loads(_unb64(payload))
            user, provider, expires = str(data["u"]), str(data.get("p") or ""), int(data["exp"])
        except (ValueError, KeyError, TypeError, binascii.Error):
            return None
        now = self._now()
        # Expired, or claiming a longer life than any pass is issued with.
        if not user or expires <= now or expires > now + PASS_SECONDS:
            return None
        return ViewerPass(user, provider, expires)

    def _mac(self, body: str) -> bytes:
        return hmac.new(self._key, body.encode(), hashlib.sha256).digest()


def safe_next(raw: Optional[str]) -> str:
    """Where the browser goes after signing in: a path on this site and nowhere else (no
    scheme, no host, no `//` or `/\\`), and never the bridge itself. Anything else, including
    nothing, means the reading worklist."""
    if not raw or len(raw) > _MAX_NEXT or not _SAFE_PATH.fullmatch(raw):
        return DEFAULT_NEXT
    if raw == SIGN_IN_PATH or raw.startswith((SIGN_IN_PATH + "/", SIGN_IN_PATH + "?")):
        return DEFAULT_NEXT
    return raw


def sign_in_url(target: str) -> str:
    """The bridge URL that signs the browser in and then opens `target`."""
    return f"{SIGN_IN_PATH}?next={quote(safe_next(target), safe='')}"


def _display(caller: Caller) -> str:
    return _TRAILING_UUID.sub("", caller.who)


def _sign_in_page(target: str) -> HTMLResponse:
    """OpenMRS's own login, shown inside this page, and a watcher that continues to `target`
    once the session exists. Nothing here reads or relays a password."""
    nonce = secrets.token_urlsafe(16)
    # quote(..., safe="") leaves no quote, angle bracket or backslash for the script to trip on.
    continue_to = json.dumps(sign_in_url(target))
    page = (
        "<!doctype html><html><head><meta charset=\"utf-8\"><meta name=\"viewport\" "
        "content=\"width=device-width, initial-scale=1\"><title>Sign in to OpenMRS</title></head>"
        "<body style=\"font-family: sans-serif; max-width: 48em; margin: 1.5em auto; padding: 0 1em;\">"
        "<h1 style=\"font-size: 1.3em\">Sign in to OpenMRS</h1>"
        "<p>The reading worklist and the viewer use your OpenMRS sign-in. Sign in below and this "
        "page continues on its own.</p>"
        f"<iframe id=\"openmrs-sign-in\" src=\"{OPENMRS_LOGIN}\" title=\"OpenMRS sign-in\" "
        "style=\"width: 100%; height: 460px; border: 1px solid #ccc;\"></iframe>"
        f"<p>If no sign-in form appears, <a href=\"{OPENMRS_LOGIN}\" target=\"_blank\" "
        "rel=\"noopener\">open the OpenMRS sign-in page</a>, sign in there, and come back to "
        "this tab.</p>"
        f"<script nonce=\"{nonce}\">(function () {{"
        f"var next = {continue_to};"
        "function check() {"
        "fetch('/openmrs/viewer-session/me', {credentials: 'same-origin',"
        " headers: {'Accept': 'application/json'}})"
        ".then(function (r) { if (r.ok) { window.location.replace(next); } })"
        ".catch(function () {});"
        "}"
        "document.getElementById('openmrs-sign-in').addEventListener('load', check);"
        "setInterval(check, 2000);"
        "})();</script></body></html>")
    # The shared page set (#191), with this page's own referrer policy and its fuller CSP (a nonce
    # script and a same-origin frame), both as they were before the set was shared.
    return HTMLResponse(page, headers={
        **PAGE_HEADERS,
        "Referrer-Policy": "same-origin",
        "Content-Security-Policy": (
            f"default-src 'self'; script-src 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
            "frame-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"),
    })


def create_viewer_sign_in_router(identity: OpenmrsIdentity, signer: PassSigner) -> APIRouter:
    router = APIRouter()

    async def _caller(request: Request) -> Optional[Caller]:
        jsessionid = request.cookies.get("JSESSIONID", "")
        return await identity.whoami_session(jsessionid) if jsessionid else None

    def _with_pass(response: Response, caller: Caller) -> Response:
        response.set_cookie(
            PASS_COOKIE, signer.issue(caller.user_uuid or _display(caller), caller.provider_uuid),
            max_age=PASS_SECONDS, path="/", secure=True, httponly=True, samesite="lax")
        return response

    @router.get("/viewer-session")
    async def sign_in(request: Request, next: str = "") -> Response:
        target = safe_next(next)
        caller = await _caller(request)
        if caller is None:
            return _sign_in_page(target)
        return _with_pass(RedirectResponse(target, status_code=302, headers=_NO_STORE), caller)

    @router.get("/viewer-session/me")
    async def me(request: Request) -> Response:
        caller = await _caller(request)
        if caller is None:
            # No WWW-Authenticate: a browser must never answer this with its own login box.
            return JSONResponse({"error": "not signed in to OpenMRS",
                                 "mode": viewer_sign_in_mode()},
                                status_code=401, headers=_NO_STORE)
        return _with_pass(JSONResponse({
            "userUuid": caller.user_uuid,
            "providerUuid": caller.provider_uuid,
            "display": _display(caller),
            "mode": viewer_sign_in_mode(),
        }, headers=_NO_STORE), caller)

    @router.get("/viewer-session/check")
    async def check(request: Request) -> Response:
        if signer.verify(request.cookies.get(PASS_COOKIE, "")) is not None:
            return Response(status_code=204)
        method = request.headers.get("x-forwarded-method", "GET").upper()
        if method == "GET" and "text/html" in request.headers.get("accept", ""):
            return RedirectResponse(sign_in_url(request.headers.get("x-forwarded-uri", "")),
                                    status_code=302, headers=_NO_STORE)
        return JSONResponse({"error": "viewer sign-in required", "signIn": SIGN_IN_PATH},
                            status_code=401, headers=_NO_STORE)

    return router
