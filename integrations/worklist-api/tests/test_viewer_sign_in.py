"""The viewer sign-in (#163): the OpenMRS session as the one sign-in for the worklist and viewer.

TestClient + an injected identity and clock. The client talks https because the pass is a
Secure cookie, which a client never sends back over plain http.
"""
from __future__ import annotations

import pathlib
import re

import pytest
from fastapi.testclient import TestClient

from ack import Caller
from main import create_app
from viewer_sign_in import (
    DEFAULT_NEXT,
    OPENMRS_LOGIN,
    PASS_COOKIE,
    PASS_SECONDS,
    PassSigner,
    safe_next,
    sign_in_url,
)

SECRET = "a-test-secret-that-is-long-enough-0123456789"
T0 = 1_800_000_000


class FakeIdentity:
    def __init__(self):
        self.session_attempts: list[str] = []

    async def whoami_session(self, jsessionid: str):
        self.session_attempts.append(jsessionid)
        if jsessionid == "sess-live":
            return Caller("Dr Reader (11111111-2222-3333-4444-555555555555)", "prov-1",
                          "11111111-2222-3333-4444-555555555555")
        return None


class _NullStore:
    def size(self) -> int:
        return 0

    def all(self) -> dict:
        return {}


class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _rig(clock: Clock | None = None):
    clock = clock or Clock()
    signer = PassSigner(SECRET, now=clock)
    identity = FakeIdentity()
    client = TestClient(create_app(
        orthanc=object(), assignment=object(), store=_NullStore(), ledger=object(),
        identity=identity, viewer_signer=signer), base_url="https://testserver")
    return client, identity, signer, clock


def _pass_cookie(response) -> str:
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(PASS_COOKIE + "="):
            return header
    return ""


def _check(client, pass_value: str | None, *, accept: str = "text/html", method: str = "GET",
           uri: str = "/viewer?StudyInstanceUIDs=1.2.3"):
    client.cookies.clear()
    if pass_value is not None:
        client.cookies.set(PASS_COOKIE, pass_value)
    return client.get("/viewer-session/check", follow_redirects=False, headers={
        "Accept": accept, "X-Forwarded-Method": method, "X-Forwarded-Uri": uri})


# --- the bridge ---------------------------------------------------------------------------------

def test_signed_in_to_openmrs_gets_a_pass_and_goes_where_it_was_going():
    client, identity, signer, _ = _rig()
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.get("/viewer-session", params={"next": "/viewer?StudyInstanceUIDs=1.2.3"},
                   follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/viewer?StudyInstanceUIDs=1.2.3"
    cookie = _pass_cookie(r)
    attributes = {part.strip().lower() for part in cookie.split(";")[1:]}
    assert {"path=/", f"max-age={PASS_SECONDS}", "httponly", "secure", "samesite=lax"} <= attributes
    value = cookie.split(";")[0].split("=", 1)[1]
    assert signer.verify(value).provider_uuid == "prov-1"
    assert identity.session_attempts == ["sess-live"]


@pytest.mark.parametrize("jsessionid", [None, "sess-expired"])
def test_without_a_live_session_the_page_shows_the_openmrs_login_and_issues_nothing(jsessionid):
    client, _, _, _ = _rig()
    if jsessionid:
        client.cookies.set("JSESSIONID", jsessionid)
    r = client.get("/viewer-session", params={"next": "/viewer?StudyInstanceUIDs=1.2.3"})
    assert r.status_code == 200
    assert f'<iframe id="openmrs-sign-in" src="{OPENMRS_LOGIN}"' in r.text
    # The watcher continues through the bridge to the same place once the session exists.
    assert sign_in_url("/viewer?StudyInstanceUIDs=1.2.3") in r.text
    assert _pass_cookie(r) == ""
    assert "www-authenticate" not in r.headers
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "frame-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"


def test_the_sign_in_page_runs_only_its_own_script():
    client, _, _, _ = _rig()
    r = client.get("/viewer-session", params={"next": "/x\"</script><script>alert(1)</script>"})
    csp = r.headers["content-security-policy"]
    nonce = csp.split("'nonce-")[1].split("'")[0]
    assert r.text.count("<script") == 1 and f'<script nonce="{nonce}">' in r.text
    assert "alert(1)" not in r.text  # the target reaches the page percent-encoded only


def test_signed_in_to_openmrs_me_says_who_and_renews_the_pass():
    client, _, signer, _ = _rig()
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.get("/viewer-session/me")
    assert r.status_code == 200
    assert r.json() == {"userUuid": "11111111-2222-3333-4444-555555555555",
                        "providerUuid": "prov-1", "display": "Dr Reader", "mode": "shared"}
    assert signer.verify(_pass_cookie(r).split(";")[0].split("=", 1)[1]) is not None
    assert r.headers["cache-control"] == "no-store"


def test_without_a_session_me_is_401_with_no_login_box_and_no_pass():
    client, _, _, _ = _rig()
    r = client.get("/viewer-session/me")
    assert r.status_code == 401
    assert "www-authenticate" not in r.headers
    assert _pass_cookie(r) == ""


# --- where the browser may be sent: never off this site -----------------------------------------

@pytest.mark.parametrize("target", [
    "/reading", "/viewer?StudyInstanceUIDs=1.2.3", "/openmrs/ack/task-7?sig=abc123",
    "/openmrs/inbox", "/dicom-web/studies?limit=1", "/"])
def test_a_path_on_this_site_is_kept(target):
    assert safe_next(target) == target


@pytest.mark.parametrize("target", [
    None, "", "https://evil.example/x", "http://evil.example", "//evil.example/x",
    "/\\evil.example", "/\\/evil.example", "javascript:alert(1)", "relative/path",
    "/reading\r\nSet-Cookie: x=y", "/reading x", "/openmrs/viewer-session",
    "/openmrs/viewer-session?next=/reading", "/openmrs/viewer-session/me", "/" + "a" * 3000])
def test_anything_else_falls_back_to_the_reading_worklist(target):
    assert safe_next(target) == DEFAULT_NEXT


def test_the_bridge_redirect_never_leaves_the_site():
    client, _, _, _ = _rig()
    client.cookies.set("JSESSIONID", "sess-live")
    r = client.get("/viewer-session", params={"next": "//evil.example/x"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == DEFAULT_NEXT


# --- the front door's check --------------------------------------------------------------------

def test_a_valid_pass_lets_the_request_through():
    client, _, signer, _ = _rig()
    assert _check(client, signer.issue("user-1", "prov-1")).status_code == 204


def test_a_page_load_without_a_pass_is_sent_to_the_sign_in_and_back():
    client, _, _, _ = _rig()
    r = _check(client, None)
    assert r.status_code == 302
    assert r.headers["location"] == sign_in_url("/viewer?StudyInstanceUIDs=1.2.3")


@pytest.mark.parametrize("accept, method", [("application/json", "GET"), ("*/*", "GET"),
                                            ("text/html", "POST")])
def test_any_other_request_without_a_pass_is_a_plain_401(accept, method):
    client, _, _, _ = _rig()
    r = _check(client, None, accept=accept, method=method)
    assert r.status_code == 401
    assert "www-authenticate" not in r.headers


def test_a_pass_lasts_ten_minutes_and_no_longer():
    clock = Clock()
    client, _, signer, _ = _rig(clock)
    value = signer.issue("user-1", "prov-1")
    clock.t = T0 + PASS_SECONDS - 1
    assert _check(client, value).status_code == 204
    clock.t = T0 + PASS_SECONDS
    assert _check(client, value).status_code == 302


def test_a_forged_altered_or_malformed_pass_is_refused():
    client, _, signer, _ = _rig()
    good = signer.issue("user-1", "prov-1")
    version, payload, mac = good.split(".")
    other_key = PassSigner("another-secret-that-is-long-enough-0123456789", now=Clock())
    altered_payload = payload[:-2] + ("AA" if payload[-2:] != "AA" else "BB")
    for value in ("", "v1", "garbage", f"v2.{payload}.{mac}", f"{version}.{altered_payload}.{mac}",
                  f"{version}.{payload}.{mac[:-2]}xx", f"{version}.{payload}", good + ".extra",
                  other_key.issue("user-1", "prov-1")):
        assert _check(client, value).status_code == 302, value


def test_a_pass_claiming_a_longer_life_than_any_pass_gets_is_refused():
    clock = Clock()
    _, _, signer, _ = _rig(clock)
    from_the_future = PassSigner(SECRET, now=Clock(T0 + 3600)).issue("user-1", "prov-1")
    assert signer.verify(from_the_future) is None


# --- the signing key ---------------------------------------------------------------------------

def test_a_short_configured_secret_is_refused():
    with pytest.raises(ValueError):
        PassSigner("too-short")


def test_a_configured_secret_is_shared_and_a_generated_one_is_not(monkeypatch):
    monkeypatch.setenv("VIEWER_SIGN_IN_SECRET", SECRET)
    one, two = PassSigner(now=Clock()), PassSigner(now=Clock())
    assert two.verify(one.issue("user-1", "")) is not None
    monkeypatch.delenv("VIEWER_SIGN_IN_SECRET")
    one, two = PassSigner(now=Clock()), PassSigner(now=Clock())
    assert two.verify(one.issue("user-1", "")) is None


# --- the front door (docker/caddy/Caddyfile) ---------------------------------------------------

_CADDYFILE = pathlib.Path(__file__).resolve().parents[3] / "docker" / "caddy" / "Caddyfile"


def _caddy() -> str:
    return "\n".join(line.split("#", 1)[0] for line in _CADDYFILE.read_text().splitlines())


def _block(caddy: str, opener: str) -> str:
    start = caddy.index(opener)
    depth, i = 0, caddy.index("{", start)
    for j in range(i, len(caddy)):
        depth += {"{": 1, "}": -1}.get(caddy[j], 0)
        if depth == 0:
            return caddy[i + 1:j]
    raise AssertionError(f"unclosed block {opener}")


def test_the_bridge_is_routed_under_openmrs_ahead_of_openmrs_itself():
    caddy = _caddy()
    assert re.search(r"^\s*@viewer_sign_in path /openmrs/viewer-session /openmrs/viewer-session/me\s*$",
                     caddy, re.M)
    block = _block(caddy, "handle @viewer_sign_in")
    assert "uri strip_prefix /openmrs" in block and "reverse_proxy worklist-api:8107" in block
    assert caddy.index("handle @viewer_sign_in") < caddy.index("handle /openmrs/* {")


def test_the_viewer_origin_is_guarded_by_the_chosen_sign_in_shared_until_a_host_opts_in():
    # A git pull plus a caddy recreate must not switch a host to a pass check its worklist-api
    # image may not answer yet: the overlay's env and the Caddyfile both default to shared.
    overlay = (_CADDYFILE.parents[2] / "docker-compose.tls.yml").read_text()
    assert "VIEWER_SIGN_IN: ${VIEWER_SIGN_IN:-shared}" in overlay
    caddy = _caddy()
    catch_all = _block(caddy, "\thandle {")
    assert "import viewer_sign_in_{$VIEWER_SIGN_IN:shared}" in catch_all
    assert "basic_auth" not in catch_all
    assert catch_all.index("import viewer_sign_in_") < catch_all.index("reverse_proxy ohif:80")
    openmrs = _block(caddy, "(viewer_sign_in_openmrs)")
    assert "forward_auth worklist-api:8107" in openmrs and "uri /viewer-session/check" in openmrs
    shared = _block(caddy, "(viewer_sign_in_shared)")
    assert "basic_auth" in shared and "{$DEMO_PROXY_USER} {$DEMO_PROXY_PASS_HASH}" in shared


def test_the_pass_check_is_never_a_public_route():
    caddy = _caddy()
    public = [line for line in caddy.splitlines()
              if re.match(r"\s*(handle|handle_path|@\w+ path)\b", line)]
    assert not any("viewer-session/check" in line for line in public)


def test_a_mac_with_junk_inside_is_refused():
    """urlsafe_b64decode drops characters outside its alphabet, so a decoded compare accepts a MAC
    with junk inserted into it whenever the padding still works out: four characters at a time.
    The encoded MAC is compared as text instead."""
    signer = PassSigner(SECRET, now=Clock())
    good = signer.issue("user-1", "prov-1")
    version, payload, mac = good.split(".")
    for junk in ("!!!!", "****", "~~~~", "    ", "!*~ ", "!!!!!!!!"):
        assert signer.verify(f"{version}.{payload}.{mac[:5]}{junk}{mac[5:]}") is None, junk
    assert signer.verify(good) is not None


# --- #167: /me says which sign-in the host runs ---------------------------------------------------
# The viewer acts on a 401 from /me only under "openmrs"; under "shared" the images never needed
# the pass, and the 401 just means this reader has no OpenMRS session.

@pytest.mark.parametrize("configured, reported", [
    (None, "shared"), ("", "shared"), ("shared", "shared"),
    ("openmrs", "openmrs"), (" OpenMRS ", "openmrs"), ("something-else", "shared"),
])
def test_me_reports_the_hosts_sign_in_mode_signed_in_or_not(monkeypatch, configured, reported):
    if configured is None:
        monkeypatch.delenv("VIEWER_SIGN_IN", raising=False)
    else:
        monkeypatch.setenv("VIEWER_SIGN_IN", configured)
    client, _, _, _ = _rig()
    assert client.get("/viewer-session/me").json()["mode"] == reported  # 401, no session
    client.cookies.set("JSESSIONID", "sess-live")
    assert client.get("/viewer-session/me").json()["mode"] == reported  # 200, signed in


def test_worklist_api_gets_the_same_sign_in_setting_as_caddy():
    """/me can only report the mode if the overlay passes it to worklist-api, with caddy's default."""
    overlay = (_CADDYFILE.parents[2] / "docker-compose.tls.yml").read_text()
    worklist_api = overlay[overlay.index("\n  worklist-api:\n"):]
    worklist_api = worklist_api[:worklist_api.index("\n  jaeger:")]
    assert "VIEWER_SIGN_IN: ${VIEWER_SIGN_IN:-shared}" in worklist_api
