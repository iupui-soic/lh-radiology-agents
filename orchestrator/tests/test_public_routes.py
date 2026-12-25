"""What the two public front doors route to the orchestrator.

Two proxies stand between a browser and the orchestrator's ingress:
- Caddy (docker/caddy/Caddyfile), the hosted stack's front door. It has no login on /ingress/,
  because a paged clinician has to open the sign-off override page from a phone (#57, #75).
- The viewer's nginx (docker/ohif/default.conf), behind the shared viewer login.

Each routes only what its public caller uses: the override page (GET and POST
/ingress/signoff/{workflowId}/override) and the viewer's StudyOpenedEvent (POST
/orchestrator-api/events/ohif-opened). The rest of the ingress is called by services on the compose
network, which reach the orchestrator directly. The behaviour was checked against the real proxies
(caddy 2.8, the viewer image's nginx 1.27.5) in front of an echo backend; these tests pin the config
that produces it, the way worklist-api's test_ack.py pins the ack routing.
"""
from __future__ import annotations

import pathlib
import re

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_CADDYFILE = _ROOT / "docker" / "caddy" / "Caddyfile"
_NGINX = _ROOT / "docker" / "ohif" / "default.conf"
_TLS_COMPOSE = _ROOT / "docker-compose.tls.yml"
_VIEWER_SRC = _ROOT / "integrations" / "ohif-extension" / "src"
_INGRESS = _ROOT / "orchestrator" / "ingress.py"


def _code(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _blocks(text: str, opener: str) -> list[tuple[str, str]]:
    """(header, body) for every `<opener> <matcher> { ... }` block, braces balanced (Caddy's
    {$VAR} placeholders are balanced too, so they count out)."""
    found = []
    for match in re.finditer(rf"(?m)^\s*((?:{opener})\b[^{{\n]*)\{{", text):
        depth, i = 1, match.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        found.append((match.group(1).strip(), text[match.end():i - 1]))
    return found


def _body(blocks: list[tuple[str, str]], header: str) -> str:
    bodies = [body for head, body in blocks if head == header]
    assert len(bodies) == 1, f"expected exactly one `{header}` block, found {len(bodies)}"
    return bodies[0]


def test_the_front_door_routes_only_the_override_page_to_the_ingress():
    blocks = _blocks(_code(_CADDYFILE.read_text()), "handle|handle_path")
    to_orchestrator = [head for head, body in blocks if "orchestrator:8090" in body]
    assert to_orchestrator == ["handle /ingress/signoff/*"], to_orchestrator
    # The orchestrator serves /signoff/... in-cluster, so the public prefix comes off.
    assert "uri strip_prefix /ingress" in _body(blocks, "handle /ingress/signoff/*")
    rest = _body(blocks, "handle /ingress/*")
    assert "respond 404" in rest and "reverse_proxy" not in rest


def test_the_published_override_link_lands_on_that_route():
    """SIGNOFF_OVERRIDE_URL is the link inside the escalation page a clinician taps."""
    match = re.search(r"SIGNOFF_OVERRIDE_URL:\s*https://[^/\s]+(/\S+)", _TLS_COMPOSE.read_text())
    assert match, "no SIGNOFF_OVERRIDE_URL in the hosted overlay"
    assert match.group(1).startswith("/ingress/signoff/"), match.group(1)


def test_the_front_door_caps_an_override_request_above_the_orchestrators_own_limit():
    """The orchestrator refuses more than _OVERRIDE_BODY_MAX_BYTES of an override request, read
    here from its source so this file needs no Temporal. The front door passes on no more than its
    own limit (Caddy 2.8 cuts the request off there and answers 413), and must not refuse what the
    orchestrator would take. Caddy reads KB as 1000 bytes."""
    route = _body(_blocks(_code(_CADDYFILE.read_text()), "handle|handle_path"),
                  "handle /ingress/signoff/*")
    door = re.search(r"request_body\s*\{\s*max_size\s+(\d+)KB\s*\}", route)
    assert door, "no request_body max_size on the override route"
    app = re.search(r"(?m)^_OVERRIDE_BODY_MAX_BYTES = (\d+) \* 1024$", _INGRESS.read_text())
    assert app, "no _OVERRIDE_BODY_MAX_BYTES in orchestrator/ingress.py"
    assert int(door.group(1)) * 1000 >= int(app.group(1)) * 1024


def test_the_viewer_origin_forwards_only_the_study_opened_event():
    blocks = _blocks(_code(_NGINX.read_text()), "location")
    to_orchestrator = [head for head, body in blocks
                       if "proxy_pass $orchestrator_upstream;" in body]
    assert to_orchestrator == ["location = /orchestrator-api/events/ohif-opened"], to_orchestrator
    event = _body(blocks, "location = /orchestrator-api/events/ohif-opened")
    assert re.search(r"limit_except\s+POST\s*\{\s*deny\s+all;\s*\}", event)
    rest = _body(blocks, "location /orchestrator-api/")
    assert "return 404;" in rest and "proxy_pass" not in rest


def test_the_viewer_calls_the_orchestrator_for_that_event_only():
    """The nginx rule is safe only while this holds. A new viewer call to the orchestrator fails
    here first, rather than as a 404 in production."""
    paths: set[str] = set()
    for source in [*_VIEWER_SRC.rglob("*.ts"), *_VIEWER_SRC.rglob("*.tsx")]:
        if "__tests__" in source.parts:
            continue
        paths |= set(re.findall(r"['\"`](/orchestrator-api/[^'\"`]*)['\"`]", source.read_text()))
    assert paths == {"/orchestrator-api/events/ohif-opened"}, paths


def test_a_path_with_an_encoded_slash_backslash_or_dot_is_refused_before_any_route():
    """The guard must be the first handle in the routes: Caddy keeps it ahead of the path routes
    only when it is written first."""
    code = _code(_CADDYFILE.read_text())
    routes = code[code.index("(showcase_routes) {"):]
    matcher = re.search(r"(?m)^\s*@encoded_path_separator\s+(.+)$", routes)
    assert matcher, "no @encoded_path_separator matcher in the routes"
    assert matcher.group(1).strip() == '`{http.request.orig_uri}.matches("^[^?]*%(?i:2f|2e|5c)")`'
    head, body = _blocks(routes, "handle|handle_path")[0]
    assert head == "handle @encoded_path_separator" and body.split() == ["respond", "400"]


def test_caddy_routes_study_page_to_worklist_api_before_openmrs_fallback():
    code = _code(_CADDYFILE.read_text())
    blocks = _blocks(code, "handle|handle_path")
    headers = [head for head, _ in blocks]
    assert "handle /openmrs/study/*" in headers
    assert "handle /openmrs/*" in headers
    assert headers.index("handle /openmrs/study/*") < headers.index("handle /openmrs/*")
    study_body = _body(blocks, "handle /openmrs/study/*")
    assert "uri strip_prefix /openmrs" in study_body
    assert "reverse_proxy worklist-api:8107" in study_body
    assert not any("/internal" in head for head in headers)
