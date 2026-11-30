"""The orchestrator's compose healthcheck follows the ingress /healthz (issue #148), and the
container restarts itself when the RIS poller dies (#169).

/healthz answers 503 once the RIS poller has crashed or stopped (#48). The ingress then stops
itself, the container's `wait -n` returns, and `restart: unless-stopped` starts it again; the
healthcheck turns a 503 that outlasts that into an `unhealthy` container. These tests take the
check exactly as docker-compose.yml writes it and run it against a stand-in /healthz, so a check
that stops failing on a 503 (or that drifts to another port or path) fails here instead of on
the demo host, and they pin the command and restart policy the self-restart depends on.

Parsed with a regex rather than YAML, like test_presign_concept_drift.py: no new CI dep. If the
service block is reformatted, the regex fails loudly and points here.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

COMPOSE_PATH = Path(__file__).resolve().parents[2] / "docker-compose.yml"
HEALTHZ_URL = "http://localhost:8090/healthz"


def _orchestrator_block() -> str:
    text = COMPOSE_PATH.read_text(encoding="utf-8")
    match = re.search(r"^  orchestrator:\n(.*?)(?=^  [a-z][a-z0-9-]*:\n)", text, re.MULTILINE | re.DOTALL)
    assert match, "orchestrator service not found in docker-compose.yml; update the regex here"
    return match.group(1)


def _healthcheck_argv() -> list[str]:
    match = re.search(r"^    healthcheck:\n      test: (\[.*\])$", _orchestrator_block(), re.MULTILINE)
    assert match, "orchestrator has no exec-form healthcheck `test: [...]` in docker-compose.yml"
    return json.loads(match.group(1))


def _python_snippet() -> str:
    argv = _healthcheck_argv()
    # Exec form with the image's own python: python:3.11-slim ships no curl or wget.
    assert argv[:3] == ["CMD", "python", "-c"], argv
    return argv[3]


def test_the_healthcheck_probes_the_port_the_ingress_listens_on():
    block = _orchestrator_block()
    assert HEALTHZ_URL in _python_snippet()
    assert "uvicorn orchestrator.ingress:app --host 0.0.0.0 --port 8090" in block
    # A cold boot must not count against it (temporal and openmrs are still starting).
    assert re.search(r"^      start_period: \d+s$", block, re.MULTILINE)


def test_the_container_restarts_when_the_ingress_stops():
    # A dead poller stops the ingress (#169). That only recovers anything if the container ends
    # with it (`wait -n`) and is started again whatever the exit code (`unless-stopped`; uvicorn
    # exits 143 after the SIGTERM).
    # How the command handles signals is tested in test_container_signals.py (#170).
    block = _orchestrator_block()
    assert re.search(r"^    restart: unless-stopped$", block, re.MULTILINE)
    assert re.search(r'^    command: \["bash", "-c", ".*; wait -n; .*"\]$', block, re.MULTILINE)


class _Healthz(BaseHTTPRequestHandler):
    status = 200

    def do_GET(self):  # noqa: N802 - http.server's name
        body = json.dumps({"ok": self.status == 200}).encode()
        self.send_response(self.status if self.path == "/healthz" else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep pytest output quiet
        pass


@pytest.mark.parametrize("status, healthy", [(200, True), (503, False)])
def test_the_healthcheck_passes_on_200_and_fails_on_503(status, healthy):
    handler = type("Handler", (_Healthz,), {"status": status})
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        snippet = _python_snippet().replace(
            "http://localhost:8090", f"http://127.0.0.1:{server.server_port}"
        )
        result = subprocess.run([sys.executable, "-c", snippet], capture_output=True, timeout=30)
    finally:
        server.shutdown()
        server.server_close()
    assert (result.returncode == 0) is healthy, result.stderr.decode()
