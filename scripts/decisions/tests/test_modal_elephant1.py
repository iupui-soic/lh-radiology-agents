"""The Modal app file for Elephant-1 keeps its four rules (#221).

The file is read, not imported, so these tests need no Modal client and no account. What they
cannot show is that it deploys: that takes a real Modal account, and nobody has done it yet.

The last test runs the real serving process (`LAUNCHER`) on this machine, with a stand-in for the
model runtime that writes every request to stdout and stderr in every way it can.
"""
from __future__ import annotations

import ast
import json
import os
import re
import socket
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

APP_FILE = Path(__file__).resolve().parents[1] / "modal_apps" / "elephant1.py"


@pytest.fixture(scope="module")
def tree() -> ast.Module:
    return ast.parse(APP_FILE.read_text())


def _constants(tree: ast.Module) -> dict:
    """Module-level names bound to plain literals."""
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                out[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass
    return out


def _identifiers(tree: ast.Module) -> set[str]:
    """Every name the code uses. Comments and docstrings are not code, so they do not count."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.keyword) and node.arg:
            names.add(node.arg)
    return names


def _server_decorators(tree: ast.Module) -> list[ast.Call]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr == "server"):
                    found.append(dec)
    return found


def _keywords(call: ast.Call) -> dict[str, ast.expr]:
    return {kw.arg: kw.value for kw in call.keywords}


def test_it_is_one_modal_server_and_not_a_web_function(tree):
    assert len(_server_decorators(tree)) == 1
    web_function_forms = {"asgi_app", "wsgi_app", "web_server", "fastapi_endpoint", "web_endpoint",
                          "function", "cls", "method"}
    assert not web_function_forms & _identifiers(tree)


def test_auth_is_never_turned_off(tree):
    assert "unauthenticated" not in _identifiers(tree)


def test_it_has_no_volume_and_no_other_store(tree):
    stores = {"Volume", "volumes", "NetworkFileSystem", "CloudBucketMount", "Dict", "Queue",
              "Secret", "secrets"}
    assert not stores & _identifiers(tree)
    restrict = _keywords(_server_decorators(tree)[0]).get("restrict_modal_access")
    assert isinstance(restrict, ast.Constant) and restrict.value is True


def test_the_weights_and_the_setup_script_are_pinned_to_one_commit(tree):
    constants = _constants(tree)
    assert constants["MODEL_REPO"] == "baselabs/elephant-1"
    assert re.fullmatch(r"[0-9a-f]{40}", constants["MODEL_REVISION"])
    source = APP_FILE.read_text()
    assert "revision={MODEL_REVISION!r}" in source


def test_the_server_listens_where_modal_looks(tree):
    constants = _constants(tree)
    decorator = _keywords(_server_decorators(tree)[0])
    assert isinstance(decorator["port"], ast.Name) and decorator["port"].id == "PORT"
    assert constants["PORT"] == 8000
    # Modal's default of 30 seconds is far too short to load the weights.
    assert constants["STARTUP_TIMEOUT_SECONDS"] >= 600
    assert decorator["startup_timeout"].id == "STARTUP_TIMEOUT_SECONDS"
    popen = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "Popen"]
    assert len(popen) == 1
    args = ast.unparse(popen[0].args[0])
    assert "'0.0.0.0'" in args and "str(PORT)" in args and "LAUNCHER" in args


def test_the_launcher_serves_the_documented_app_with_its_logs_closed(tree):
    launcher = _constants(tree)["LAUNCHER"]
    compile(launcher, "LAUNCHER", "exec")
    assert "create_app(engine" in launcher and "DecisionEngine(" in launcher
    # `qev serve` starts the wrong engine for this model (docs/decision-models.md).
    assert "serve(" not in launcher and "qev serve" not in launcher
    assert "access_log=False" in launcher
    serving = launcher.index("uvicorn.run(")
    assert launcher.index("os.dup2(devnull, 1)") < serving
    assert launcher.index("os.dup2(devnull, 2)") < serving


# A stand-in for the model runtime. Its app writes the request to stdout and stderr through
# print, sys.stderr, the raw file descriptors, the logging module and a child process, and one
# path raises an error that quotes the request.
_FAKE_ENGINE = """
class DecisionEngine:
    def __init__(self, path, device):
        self.path, self.device = path, device
        print("fake-engine-loaded", path, device, flush=True)
"""

_FAKE_SERVER = """
import json, logging, os, subprocess, sys

logging.basicConfig(level=logging.DEBUG)


def create_app(engine, model_name):
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                await send({"type": message["type"] + ".complete"})
                if message["type"] == "lifespan.shutdown":
                    return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        text = body.decode()
        print("PRINT " + text, flush=True)
        sys.stderr.write("STDERR " + text + "\\n")
        sys.stderr.flush()
        os.write(1, body)
        os.write(2, body)
        logging.getLogger("qev").error("LOGGED %s", text)
        subprocess.run([sys.executable, "-c",
                        "import sys; print(sys.argv[1]); print(sys.argv[1], file=sys.stderr)", text])
        if scope["path"] == "/boom":
            raise RuntimeError("failed on " + text)
        answer = json.dumps({"seen": text, "model": model_name, "engine": [engine.path, engine.device]})
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": answer.encode()})
    return app
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _post(port: int, path: str, text: str) -> tuple[int, str]:
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=text.encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def test_nothing_from_a_request_reaches_stdout_or_stderr(tree, tmp_path):
    pytest.importorskip("uvicorn")
    launcher = _constants(tree)["LAUNCHER"]
    package = tmp_path / "qev"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "engine.py").write_text(textwrap.dedent(_FAKE_ENGINE))
    (package / "server.py").write_text(textwrap.dedent(_FAKE_SERVER))
    port = _free_port()
    env = dict(os.environ, PYTHONPATH=str(tmp_path), PYTHONUNBUFFERED="1")
    process = subprocess.Popen(
        [sys.executable, "-c", launcher, "/opt/elephant-1", "baselabs/elephant-1", "127.0.0.1", str(port)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                break
            except OSError:
                assert process.poll() is None, process.stderr.read()
                assert time.monotonic() < deadline, "the launcher never listened"
                time.sleep(0.1)
        status, body = _post(port, "/v1/systemone", '{"state": "MARKER-ONE-7f3a"}')
        # The request did reach the app, and the app did get the engine the launcher built.
        assert status == 200
        answer = json.loads(body)
        assert "MARKER-ONE-7f3a" in answer["seen"]
        assert answer["model"] == "baselabs/elephant-1"
        assert answer["engine"] == ["/opt/elephant-1", "cuda:0"]
        failed, _ = _post(port, "/boom", '{"state": "MARKER-TWO-91c4"}')
        assert failed == 500
    finally:
        process.terminate()
        out, err = process.communicate(timeout=15)
    # What was written while loading is kept, so a failed start can be read in the logs.
    assert "fake-engine-loaded /opt/elephant-1 cuda:0" in out
    assert "model loaded" in out
    for stream in (out, err):
        assert "MARKER" not in stream
        assert "PRINT" not in stream and "STDERR" not in stream and "LOGGED" not in stream
        assert "Traceback" not in stream
