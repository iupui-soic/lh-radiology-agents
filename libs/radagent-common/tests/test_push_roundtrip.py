"""#24 acceptance: a push-notification skill call round-trips against a LIVE agent.

Serves a stub triage handler over a loopback A2A server (uvicorn) plus a loopback callback
receiver, then drives the REAL push path end to end: start_agent_skill attaches the push config
-> the agent runs the Task lifecycle -> the SDK's push sender POSTs task events to the callback
URL with the token header -> parse_push_callback extracts the terminal result. Also proves the
unary path is untouched: the same live agent still answers call_agent_skill exactly as before.

The push sender's own HTTP client comes last (#196): it is closed with the agent, and its callbacks
are traced.

Skipped unless the a2a extra is installed (same lane split as the comms roundtrip test). The tracing
test also needs the otel extra.
"""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

pytest.importorskip("a2a", reason="a2a extra (a2a-sdk) not installed")
import uvicorn  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402

from radagent_common import a2a as factory  # noqa: E402
from radagent_common.a2a import build_agent_app  # noqa: E402
from radagent_common.client import (  # noqa: E402
    PUSH_TOKEN_HEADER,
    call_agent_skill,
    parse_push_callback,
    start_agent_skill,
)

TRIAGE_OUTPUT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_push_24", "priorityScore": 88,
    "priorityTier": "URGENT", "agentVersion": "0.1.0", "computedAt": "2026-07-09T00:00:00Z",
}


async def _stub_handle(skill_id: str, payload: dict) -> dict:
    return dict(TRIAGE_OUTPUT)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _serve(app, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    return server, thread


def _stop(server: uvicorn.Server, thread: threading.Thread) -> None:
    """Stop a server from `_serve` and wait for its thread (#210). A server thread still shutting down,
    and writing to stderr, when the interpreter finalizes aborts the process after every test passed."""
    server.should_exit = True
    thread.join(timeout=10)
    assert not thread.is_alive(), "the server thread did not stop"


@pytest.fixture()
def agent_url():
    """A live agent (stub triage handler behind the real factory) on a loopback port."""
    port = _free_port()
    server, thread = _serve(build_agent_app("worklist-triage", _stub_handle).build(), port)
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base}/.well-known/agent-card.json", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        _stop(server, thread)
        raise RuntimeError("agent did not become ready in time")
    yield base
    _stop(server, thread)


@pytest.fixture()
def callback_sink():
    """A loopback receiver capturing every push-notification POST (body + token header)."""
    received: list[tuple[dict, str]] = []

    async def receive(request):
        received.append((await request.json(), request.headers.get(PUSH_TOKEN_HEADER, "")))
        return JSONResponse({"ok": True}, status_code=202)

    port = _free_port()
    server, thread = _serve(Starlette(routes=[Route("/cb", receive, methods=["POST"])]), port)
    time.sleep(0.3)  # tiny startup grace; the poll below is the real wait
    yield f"http://127.0.0.1:{port}/cb", received
    _stop(server, thread)


async def test_push_skill_round_trips_to_the_callback(agent_url, callback_sink):
    callback_url, received = callback_sink

    task_id = await start_agent_skill(
        agent_url, "triage.score",
        {"studyContext": {"workflowId": "wf_push_24"}},
        callback_url=callback_url, callback_token="s3cret",
    )
    assert task_id  # the agent ACKed with a real A2A task id

    # The sender POSTs the lifecycle as separate events: the result rides an artifact event,
    # the terminal state a later status event. Accumulate exactly as the ingress receiver does.
    deadline = time.monotonic() + 10
    artifact_parts: list[dict] = []
    terminal = None
    while time.monotonic() < deadline and terminal is None:
        for body, token in list(received):
            assert token == "s3cret"  # every callback carries our token header
            parsed = parse_push_callback(body)
            if parsed is None:
                continue
            if parsed["kind"] == "artifact" and parsed["taskId"] == task_id:
                artifact_parts = parsed["parts"]
            elif parsed["kind"] == "terminal" and parsed["taskId"] == task_id:
                terminal = parsed
        await asyncio.sleep(0.05)
    assert terminal is not None, "no terminal push notification arrived"

    assert terminal["state"] == "TASK_STATE_COMPLETED"
    assert artifact_parts, "the artifact event carrying the result never arrived"
    assert artifact_parts[0]["workflowId"] == "wf_push_24"
    assert artifact_parts[0]["priorityTier"] == "URGENT"
    assert artifact_parts[0]["priorityScore"] == 88.0  # protobuf Struct coerces ints to float


async def test_unary_path_is_unchanged_on_a_push_capable_agent(agent_url):
    """The same live agent (now built WITH push support) still answers plain unary calls
    exactly as before — no push config on the send means no Task, no callback, same reply."""
    out = await call_agent_skill(agent_url, "triage.score",
                                 {"studyContext": {"workflowId": "wf_push_24"}})
    assert out["priorityTier"] == "URGENT"
    assert out["workflowId"] == "wf_push_24"


def test_stopping_the_agent_closes_the_push_senders_client(monkeypatch):
    clients: list[httpx.AsyncClient] = []

    class Sender(factory.BasePushNotificationSender):
        def __init__(self, client, store):
            clients.append(client)
            super().__init__(client, store)

    monkeypatch.setattr(factory, "BasePushNotificationSender", Sender)
    app = build_agent_app("worklist-triage", _stub_handle).build()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=_free_port(), log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "agent did not become ready in time"
        time.sleep(0.05)
    assert not clients[0].is_closed
    server.should_exit = True
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert clients[0].is_closed


# Run in a subprocess: tracing installs a global provider and patches httpx for the whole process.
_TRACED_PUSH = """
import asyncio, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from opentelemetry import trace
from radagent_common.a2a import build_agent_app
from radagent_common.client import start_agent_skill
from test_push_roundtrip import _free_port, _serve, _stop, _stub_handle

seen = []
class Sink(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        seen.append(self.headers.get("traceparent", "none"))
        self.send_response(202)
        self.end_headers()
    def log_message(self, *args):
        pass

port = _free_port()
server, thread = _serve(build_agent_app("worklist-triage", _stub_handle).build(), port)
sink = HTTPServer(("127.0.0.1", 0), Sink)
sink_thread = threading.Thread(target=sink.serve_forever, daemon=True)
sink_thread.start()

async def push():
    while not server.started:
        await asyncio.sleep(0.05)
    with trace.get_tracer("test").start_as_current_span("activity") as span:
        await start_agent_skill(f"http://127.0.0.1:{port}", "triage.score",
                                {"studyContext": {"workflowId": "wf_push_24"}},
                                callback_url=f"http://127.0.0.1:{sink.server_port}/cb")
    for _ in range(200):
        if len(seen) == 4:  # the task, WORKING, the artifact, COMPLETED
            break
        await asyncio.sleep(0.05)
    trace_id = trace.format_trace_id(span.get_span_context().trace_id)
    print(f"CALLBACKS {len(seen)} IN THE CALLER'S TRACE {sum(trace_id in s for s in seen)}")

asyncio.run(push())
_stop(server, thread)  # both servers stop before the interpreter does (#210)
sink.shutdown()
sink.server_close()
sink_thread.join(timeout=10)
assert not sink_thread.is_alive(), "the callback sink thread did not stop"
"""


def test_with_tracing_on_the_push_callbacks_are_in_the_callers_trace():
    """Each callback carries the traceparent of its own span, so the ingress continues the trace."""
    pytest.importorskip("opentelemetry.sdk", reason="[otel] extra not installed")
    here = Path(__file__).resolve().parent
    env = {**os.environ, "OTEL_TRACES_EXPORTER": "console",
           "PYTHONPATH": os.pathsep.join([str(here), str(here.parent), os.environ.get("PYTHONPATH", "")])}
    for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_SDK_DISABLED"):
        env.pop(name, None)
    out = subprocess.run([sys.executable, "-c", _TRACED_PUSH], capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    assert "CALLBACKS 4 IN THE CALLER'S TRACE 4" in out.stdout, out.stdout[-2000:]
