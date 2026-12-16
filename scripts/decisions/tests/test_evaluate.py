"""The harness command (#142 step 3): the data rules it enforces, and one real run over a local socket."""
from __future__ import annotations

import csv
import http.server
import json
import logging
import stat
import sys
import threading
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import evaluate  # noqa: E402
import harness  # noqa: E402
import tool_selection  # noqa: E402

SAMPLE = HERE.parent / "sample_exam_names.csv"
URL, MODEL = "INTERPRETATION_DECISION_URL", "INTERPRETATION_DECISION_MODEL"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (URL, MODEL, "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("NO_PROXY", "no_proxy"):    # the command sets these; monkeypatch puts them back
        monkeypatch.setenv(name, "")


@pytest.fixture
def server():
    """Starts stand-in HTTP servers on this machine: (url, the JSON bodies it was sent)."""
    started = []

    def start(reply):
        bodies: list[dict] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                status, body = reply(bodies[-1])
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        started.append((srv, thread))
        return f"http://127.0.0.1:{srv.server_port}/v1/systemone", bodies

    yield start
    for srv, thread in started:  # each thread is gone before the interpreter stops (#210)
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=10)
        assert not thread.is_alive(), "a stand-in server did not stop"


def first_option_wins(body):
    """A stand-in model: 0.7 to the first option it is offered, the rest shared."""
    ids = list(body["questions"]["decision"]["criteria"])
    rest = 0.3 / (len(ids) - 1)
    return 200, {"answers": {"decision": {"probabilities": {i: 0.7 if n == 0 else rest for n, i in enumerate(ids)}}}}


def run(*args) -> int:
    """The exit status, argparse's own included."""
    try:
        return evaluate.main([str(a) for a in args])
    except SystemExit as e:
        return e.code


def names(tmp_path: Path, rows=(("CT", "CT HEAD WO CONTRAST", "head"), ("DX", "XR CHEST 2 VIEWS", "chest"))) -> Path:
    path = tmp_path / "names.csv"
    path.write_text("modality,exam_name,expected_region\n" + "".join(",".join(r) + "\n" for r in rows))
    return path


# --- a whole run -------------------------------------------------------------------------------------

def test_a_run_against_a_live_endpoint(server, tmp_path, monkeypatch, capsys):
    url, bodies = server(first_option_wins)
    monkeypatch.setenv(URL, url)
    monkeypatch.setenv(MODEL, "vendor/model 1")
    out = tmp_path / "results"
    assert run("tool_selection", names(tmp_path), "--out", out) == 0

    assert [b["state"] for b in bodies] == ["Modality: CT\nStudy description: CT HEAD WO CONTRAST",
                                            "Modality: DX\nStudy description: XR CHEST 2 VIEWS"]
    assert all(b["model"] == "vendor/model 1" for b in bodies)
    printed = capsys.readouterr().out
    # CT's first option is a chest tool, which is wrong for a head CT; DX's is a chest X-ray tool.
    assert "2 cases: 2 answered, 0 failed" in printed and "| 0.50 | 2 | 0 | 1 of 2 (50%) |" in printed
    assert "CT HEAD" not in printed and "XR CHEST" not in printed

    results, = out.glob("*.json")
    differences, = out.glob("*-differences.csv")
    assert results.name.startswith("tool-selection-vendor-model-1-")
    saved = json.loads(results.read_text())
    assert saved["run"]["host"] == "127.0.0.1" and saved["summary"]["model"]["answered"] == 2
    assert [c["id"] for c in saved["cases"]] == ["CT | CT HEAD WO CONTRAST", "DX | XR CHEST 2 VIEWS"]
    assert "Study description" not in results.read_text() + differences.read_text()
    assert [r["id"] for r in csv.DictReader(differences.open(newline=""))] == ["CT | CT HEAD WO CONTRAST"]
    for path in (results, differences):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600   # case ids: for the person who ran it


def test_with_no_model_it_scores_the_baseline_alone(tmp_path, capsys):
    out = tmp_path / "results"
    assert run("tool_selection", SAMPLE, "--out", out) == 0
    assert "No model configured: baseline only." in capsys.readouterr().out
    assert next(out.glob("*.json")).name.startswith("tool-selection-baseline-")


# --- where the data may go (run-book 3a) -------------------------------------------------------------

@pytest.fixture
def no_calls(monkeypatch):
    async def choose(*args, **kwargs):
        raise AssertionError("the model was asked")
    monkeypatch.setattr(harness, "choose", choose)


@pytest.mark.parametrize("url", ["https://inference.baseten.co/v1/systemone", "https://127.0.0.1.example.org/x",
                                 "https://10.0.0.5/v1/systemone"])
def test_cohort_cases_only_go_to_a_model_on_this_machine(url, no_calls, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(URL, url)
    monkeypatch.setenv(MODEL, "m")
    assert run("tool_selection", names(tmp_path)) == 2
    assert "is not this machine" in capsys.readouterr().err


def test_public_cases_may_go_to_a_hosted_model(monkeypatch, tmp_path):
    asked = []

    async def choose(prefix, *, state, **kwargs):
        asked.append(state)
        return None
    monkeypatch.setattr(harness, "choose", choose)
    monkeypatch.setenv(URL, "https://inference.baseten.co/v1/systemone")
    monkeypatch.setenv(MODEL, "m")
    assert run("tool_selection", names(tmp_path), "--public") == 1   # asked, and nothing came back
    assert len(asked) == 2


@pytest.mark.parametrize("folder, name", [("mimic-secure", "CT HEAD"), ("x", "00000001"), ("x", "s00000001")])
def test_public_is_refused_for_what_looks_like_the_cohort(folder, name, no_calls, monkeypatch, tmp_path, capsys):
    source = tmp_path / folder / "cases.csv"
    source.parent.mkdir()
    source.write_text("x")
    case = harness.Case(name, "s", frozenset({"a"}), options={"a": "a", "b": "b"})
    monkeypatch.setattr(tool_selection, "cases", lambda _: [case])
    assert run("tool_selection", source, "--public") == 2
    assert "look like the cohort's" in capsys.readouterr().err


def test_a_cohort_run_never_goes_through_a_proxy(server, monkeypatch, tmp_path):
    """httpx sends http://127.0.0.1 through HTTP_PROXY too, so a loopback address alone proves nothing."""
    url, model_bodies = server(first_option_wins)
    proxy_url, proxy_bodies = server(first_option_wins)
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, proxy_url)
    monkeypatch.setenv(URL, url)
    monkeypatch.setenv(MODEL, "m")
    assert run("tool_selection", names(tmp_path)) == 0
    assert len(model_bodies) == 2 and proxy_bodies == []


def test_results_stay_out_of_a_git_checkout(tmp_path, capsys):
    checkout = tmp_path / "repo"
    (checkout / ".git").mkdir(parents=True)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: elsewhere")   # a worktree's .git is a file
    for out in (checkout / "results", worktree / "deep" / "results"):
        assert run("tool_selection", SAMPLE, "--out", out) == 2
        assert "inside a git checkout" in capsys.readouterr().err and not out.exists()


# --- a setup mistake must not read as a result ---------------------------------------------------------

@pytest.mark.parametrize("env", [{URL: "https://decide.example/v1"}, {MODEL: "m"}, {URL: "ftp://x", MODEL: "m"}])
def test_a_half_set_endpoint_is_an_error_not_a_baseline_run(env, monkeypatch, capsys):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert run("tool_selection", SAMPLE, "--public") == 2
    captured = capsys.readouterr()
    assert "not a usable setting" in captured.err and captured.out == ""


def test_a_model_that_never_answers_prints_no_report(server, monkeypatch, tmp_path, capsys, caplog):
    url, bodies = server(lambda body: (200, {"unexpected": "shape"}))
    monkeypatch.setenv(URL, url)
    monkeypatch.setenv(MODEL, "m")
    out = tmp_path / "results"
    with caplog.at_level(logging.WARNING):
        assert run("tool_selection", names(tmp_path), "--out", out) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "no comparison" in captured.err and not out.exists() and len(bodies) == 2


@pytest.mark.parametrize("content", ["modality,exam_name,expected_region\nCT,CT HEAD,haed\n", "nothing,here\n1,2\n",
                                     "modality,exam_name,expected_region\nMG,MAMMO,none\n"])
def test_a_source_that_cannot_be_read_is_refused(content, tmp_path, capsys):
    path = tmp_path / "names.csv"
    path.write_text(content)
    assert run("tool_selection", path) == 2
    assert capsys.readouterr().out == ""


def test_the_command_lists_the_decisions_beside_it():
    assert evaluate.available() == [
        "negation",
        "negation_verification",
        "tool_selection",
    ]
