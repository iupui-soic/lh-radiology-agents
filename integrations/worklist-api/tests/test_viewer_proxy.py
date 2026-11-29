"""The viewer's nginx passes only READS through to this API (#158).

docker/ohif/default.conf proxies /reading-api/* to worklist-api so the browser can fetch the worklist
same-origin. The browser only ever reads there (GET /worklist, GET /findings/<uid>); the publish
endpoints (POST /priority, /state and /findings, DELETE /state) are the orchestrator's, and it calls
worklist-api directly on the compose network. Before #158 every method was forwarded, so anyone
holding the shared viewer login could mark a study read, which hides it from the list, from outside.

The behaviour was checked against the viewer image's real nginx (1.27.5) in front of an echo
backend: the publish calls got a 403 at nginx, reads and the legacy ack POST reached the backend,
and the same POST and DELETE reached the backend under main's config. These tests pin the config
that produces that, the same way test_ack.py pins the Caddy routing.
"""
from __future__ import annotations

import pathlib
import re

_CONF = pathlib.Path(__file__).resolve().parents[3] / "docker" / "ohif" / "default.conf"


def _location(prefix: str) -> str:
    """The code inside `location <prefix> { ... }`, braces balanced, comments dropped."""
    conf = _CONF.read_text()
    match = re.search(r"location\s+" + re.escape(prefix) + r"\s*\{", conf)
    assert match, f"no `location {prefix}` block in {_CONF.name}"
    depth, i = 1, match.end()
    while depth:
        depth += {"{": 1, "}": -1}.get(conf[i], 0)
        i += 1
    return "\n".join(line.split("#", 1)[0] for line in conf[match.end():i - 1].splitlines())


def test_the_reading_api_route_lets_only_reads_through():
    block = _location("/reading-api/")
    assert re.search(r"limit_except\s+GET\s*\{\s*deny\s+all;\s*\}", block), (
        "/reading-api/ must refuse every method but GET/HEAD: the publish endpoints behind it "
        "are the orchestrator's, reached directly, never through the viewer")
    assert "proxy_pass $worklist_api_upstream;" in block


def test_the_legacy_ack_route_still_takes_its_post():
    """Old chart links (#79, #126) POST their one-tap dispositions through /reading-api/ack/."""
    block = _location("/reading-api/ack/")
    assert "limit_except" not in block
    assert "proxy_pass $worklist_api_upstream;" in block


def test_the_browser_still_only_reads_from_the_reading_api():
    """The rule above is safe only while the viewer never writes here. If a write is ever added,
    this fails first, before nginx starts answering it with a 403 in production."""
    src = _CONF.parents[2] / "integrations" / "ohif-extension" / "src"
    for path in [*src.rglob("*.ts"), *src.rglob("*.tsx")]:
        if "__tests__" in path.parts:
            continue
        text = path.read_text()
        if "/reading-api/" in text and re.search(r"method:\s*['\"](POST|PUT|PATCH|DELETE)", text):
            assert False, f"{path.name} writes to /reading-api/; widen the nginx rule deliberately"
