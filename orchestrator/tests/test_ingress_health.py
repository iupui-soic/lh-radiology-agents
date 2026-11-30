"""/healthz follows the RIS poller (issue #48), and a dead poller stops the ingress (#169).

The poller runs as a task in the ingress lifespan. If it dies, sign-off detection stops, so
/healthz must turn unhealthy, the death must be logged with its traceback, and the ingress must
stop so the container restarts. The real poller is swapped for a stand-in so the lifespan runs
without a store, fhir2 or Temporal, and the stop is swapped for a recorder so it never sends
SIGTERM to pytest.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import time

import pytest

ingress = pytest.importorskip("orchestrator.ingress", reason="orchestrator deps not installed")
from fastapi.testclient import TestClient  # noqa: E402

_REAL_STOP_INGRESS = ingress._stop_ingress


@pytest.fixture(autouse=True)
def stops(monkeypatch):
    """Every call _poller_done makes to stop the ingress. Autouse: a test that lets a poller end
    without this would kill the test run."""
    calls = []
    monkeypatch.setattr(ingress, "_stop_ingress", lambda: calls.append(True))
    return calls


def _finished_task(coro_fn, *, cancel=False):
    """A done asyncio.Task running coro_fn, cancelled first if asked, for _poller_done to read."""
    async def run():
        task = asyncio.create_task(coro_fn())
        if cancel:
            await asyncio.sleep(0)
            task.cancel()
        try:
            await task
        except BaseException:  # noqa: BLE001 - the task keeps the outcome
            pass
        return task
    return asyncio.run(run())


def _health_when(client, want, timeout=5.0):
    """GET /healthz until the poller reaches `want` (the stand-in runs in the client's loop)."""
    deadline = time.monotonic() + timeout
    while True:
        r = client.get("/healthz")
        if r.json().get("poller") == want or time.monotonic() > deadline:
            return r
        time.sleep(0.02)


def test_healthz_is_ok_while_the_poller_runs(monkeypatch):
    async def runs_forever():
        await asyncio.Event().wait()

    monkeypatch.setattr(ingress, "_ris_poller", runs_forever)
    with TestClient(ingress.app) as client:
        r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "poller": "running"}


def test_a_crashed_poller_turns_healthz_503_and_is_logged_with_its_traceback(monkeypatch, caplog):
    async def crashes():
        raise RuntimeError("ingress store unavailable")

    monkeypatch.setattr(ingress, "_ris_poller", crashes)
    with caplog.at_level(logging.ERROR, logger="orchestrator.ingress"):
        with TestClient(ingress.app) as client:
            r = _health_when(client, "crashed")
    assert r.status_code == 503
    assert r.json() == {"ok": False, "poller": "crashed"}
    logged = caplog.text
    assert "RIS poller crashed" in logged
    assert "Traceback (most recent call last)" in logged
    assert "RuntimeError: ingress store unavailable" in logged


def test_a_poller_that_returns_reports_stopped_not_crashed(monkeypatch, caplog):
    async def returns():
        return None

    monkeypatch.setattr(ingress, "_ris_poller", returns)
    with caplog.at_level(logging.ERROR, logger="orchestrator.ingress"):
        with TestClient(ingress.app) as client:
            r = _health_when(client, "stopped")
    assert r.status_code == 503
    assert r.json() == {"ok": False, "poller": "stopped"}
    assert "RIS poller exited" in caplog.text


def test_the_logged_traceback_masks_credentials_in_a_url(monkeypatch, caplog):
    async def crashes():
        raise RuntimeError("401 for url 'http://admin:s3cret@fhir2:8080/openmrs/ws/fhir2/R4'")

    monkeypatch.setattr(ingress, "_ris_poller", crashes)
    with caplog.at_level(logging.ERROR, logger="orchestrator.ingress"):
        with TestClient(ingress.app) as client:
            _health_when(client, "crashed")
    assert "http://***@fhir2:8080" in caplog.text
    assert "s3cret" not in caplog.text


def test_shutting_down_cancels_the_poller_without_logging_a_crash(monkeypatch, caplog, stops):
    async def runs_forever():
        await asyncio.Event().wait()

    monkeypatch.setattr(ingress, "_ris_poller", runs_forever)
    with caplog.at_level(logging.ERROR, logger="orchestrator.ingress"):
        with TestClient(ingress.app) as client:
            assert client.get("/healthz").status_code == 200
            poller = ingress.app.state.poller
        assert ingress.app.state.poller is None
        deadline = time.monotonic() + 5
        while not poller.done() and time.monotonic() < deadline:
            time.sleep(0.02)
    assert poller.cancelled()
    assert "RIS poller" not in caplog.text
    # Nothing at ERROR either: without the task.cancelled() guard asyncio itself logs
    # "Exception in callback _poller_done(...)" on every shutdown (review on !214).
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    # A deploy or `docker compose stop` must not look like a dead poller (#169).
    assert stops == []


# --- the ingress stops when the poller ends (#169) -------------------------------------------

def test_a_poller_that_raised_stops_the_ingress_once():
    async def crashes():
        raise RuntimeError("ingress store unavailable")

    calls = []
    ingress._poller_done(_finished_task(crashes), stop=lambda: calls.append(True))
    assert calls == [True]


def test_a_poller_that_returned_stops_the_ingress_once():
    async def returns():
        return None

    calls = []
    ingress._poller_done(_finished_task(returns), stop=lambda: calls.append(True))
    assert calls == [True]


def test_a_cancelled_poller_does_not_stop_the_ingress():
    async def runs_forever():
        await asyncio.Event().wait()

    calls = []
    task = _finished_task(runs_forever, cancel=True)
    assert task.cancelled()
    ingress._poller_done(task, stop=lambda: calls.append(True))
    assert calls == []


def test_the_log_line_says_the_ingress_is_stopping_before_it_stops(caplog):
    async def crashes():
        raise RuntimeError("ingress store unavailable")

    def stop():
        # The run-book greps the log for "RIS poller" to find out why the container restarted,
        # so the line has to be written before the process starts to go down.
        assert "RIS poller crashed; stopping the ingress so the container restarts" in caplog.text

    with caplog.at_level(logging.ERROR, logger="orchestrator.ingress"):
        ingress._poller_done(_finished_task(crashes), stop=stop)


@pytest.mark.parametrize("poller_end, want", [("raise", "crashed"), ("return", "stopped")])
def test_a_poller_ending_under_the_lifespan_stops_the_ingress(monkeypatch, stops, poller_end, want):
    async def ends():
        if poller_end == "raise":
            raise RuntimeError("ingress store unavailable")

    monkeypatch.setattr(ingress, "_ris_poller", ends)
    with TestClient(ingress.app) as client:
        _health_when(client, want)
    # The default stop is looked up when the poller ends, so the swapped one was called.
    assert stops == [True]


def test_stopping_the_ingress_sends_sigterm_to_its_own_process(monkeypatch):
    # SIGTERM, not SIGKILL or sys.exit: uvicorn handles it as `docker stop`, finishing in-flight
    # requests and running the lifespan exit, then re-raises it so `wait -n` returns.
    sent = []
    monkeypatch.setattr(ingress.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    _REAL_STOP_INGRESS()
    assert sent == [(os.getpid(), signal.SIGTERM)]
