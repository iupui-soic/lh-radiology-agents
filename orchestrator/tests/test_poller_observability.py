"""Unit tests for the RIS poller's failure observability (issue #53).

The poller deliberately swallows fhir2 errors to keep the loop alive, but a persistent outage
(fhir2 down, credentials rejected) must be VISIBLE: before #53 a failing poll left zero log
evidence while sign-offs went undetected. Covers: warn on first failure, throttle to every Nth
after that, and a recovery line when polling resumes. Also #149: a sign-off found while Temporal is
unreachable is held at the cursor, not allowed to end the poller. Skipped when the orchestrator's
deps (temporalio/fastapi) aren't installed.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

ingress = pytest.importorskip("orchestrator.ingress", reason="orchestrator deps not installed")


@pytest.fixture(autouse=True)
def _fresh_store():
    """Each test gets an isolated in-memory durable store (#6 replaced the in-process dict)."""
    ingress._STORE = ingress.IngressStore(":memory:")
    yield
    ingress._STORE.close()
    ingress._STORE = None


@pytest.fixture(autouse=True)
def _no_temporal(monkeypatch):
    """The loop's reconciliation path must not reach for a live Temporal server."""
    async def fake_temporal():
        return None

    async def fake_reconcile(client):
        return 0

    monkeypatch.setattr(ingress, "_temporal", fake_temporal)
    monkeypatch.setattr(ingress, "_reconcile_index", fake_reconcile)


def _run_poller_for(iterations, monkeypatch):
    """Run _ris_poller with a no-op wait that cancels the loop after `iterations` polls.

    The loop's per-iteration wait is `_sleep_or_nudge` (the RIS event nudge, #25), not a bare
    `asyncio.sleep`, so the drive hook patches that — patching `asyncio.sleep` would no longer
    intercept the loop and the poller would block on the real 30s wait forever."""
    calls = 0

    async def counting_wait(_seconds):
        nonlocal calls
        calls += 1
        if calls > iterations:
            raise asyncio.CancelledError

    monkeypatch.setattr(ingress, "_sleep_or_nudge", counting_wait)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ingress._ris_poller())


def test_failing_polls_warn_first_then_throttled(monkeypatch, caplog):
    async def failing_poll(cursor):
        # URL-carrying exception text, like the real HTTPStatusError of the 401/#53 case: the
        # warning must surface the reason WITHOUT the userinfo credentials (no exc_info -- the
        # formatted traceback would end with the raw URL).
        raise RuntimeError(
            "401 for url 'http://admin:Admin123@openmrs:8080/openmrs/ws/fhir2/R4/DiagnosticReport'")

    monkeypatch.setattr(ingress.activities, "poll_finalized_reports", failing_poll)
    with caplog.at_level(logging.WARNING, logger="orchestrator.ingress"):
        _run_poller_for(25, monkeypatch)

    stalled = [r for r in caplog.records if "sign-off detection is stalled" in r.getMessage()]
    # 25 consecutive failures, FAILED_POLLS_PER_WARNING=10 -> warned at #1, #10, #20 only:
    # visible immediately, throttled thereafter, never silent.
    reason = ("RuntimeError: 401 for url "
              "'http://***@openmrs:8080/openmrs/ws/fhir2/R4/DiagnosticReport'")
    assert [r.getMessage() for r in stalled] == [
        f"fhir2 poll failed (1 consecutive; {reason}); sign-off detection is stalled",
        f"fhir2 poll failed (10 consecutive; {reason}); sign-off detection is stalled",
        f"fhir2 poll failed (20 consecutive; {reason}); sign-off detection is stalled",
    ]
    assert all("Admin123" not in r.getMessage() for r in caplog.records)
    assert not any(r.exc_info for r in stalled)   # no traceback tail to re-leak the raw URL


def test_recovery_is_logged_and_counter_resets(monkeypatch, caplog):
    outcomes = iter([Exception, Exception, None, None])

    async def flaky_poll(cursor):
        outcome = next(outcomes)
        if outcome is Exception:
            raise RuntimeError("simulated fhir2 outage")
        return [], None

    monkeypatch.setattr(ingress.activities, "poll_finalized_reports", flaky_poll)
    with caplog.at_level(logging.WARNING, logger="orchestrator.ingress"):
        _run_poller_for(4, monkeypatch)

    messages = [r.getMessage() for r in caplog.records]
    assert "fhir2 poll recovered after 2 consecutive failure(s)" in messages
    # The recovery line appears exactly once: the counter reset, so the second healthy poll
    # must not re-announce it.
    assert messages.count("fhir2 poll recovered after 2 consecutive failure(s)") == 1


def test_temporal_unreachable_holds_the_signoff_and_keeps_polling(monkeypatch, caplog):
    """#149: a poll that returns a sign-off while Temporal is unreachable (a cold boot, or an
    outage) must not end the poller. The cursor stays put, so the inclusive window re-returns the
    report, and it is signalled on the first poll after Temporal answers."""
    start = "2026-11-27T09:00:00.000+00:00"
    stamp = "2026-11-27T10:00:00.000+00:00"
    report = {"id": "dr-1", "lastUpdatedCursor": stamp}
    ingress._store().save_cursor(start, set())
    polls, delivered = [], []
    up_from_poll = 12                               # Temporal fails polls 1-11, answers from 12

    async def poll(cursor):
        polls.append(cursor)
        return [report], stamp

    async def temporal():
        if len(polls) < up_from_poll:
            raise RuntimeError("Failed client connect: connection refused")
        return "client"

    async def process_batch(client, reports, skip_ids):
        delivered.append((client, [r["id"] for r in reports]))
        return {ingress._dedup_key(r) for r in reports}, []

    monkeypatch.setattr(ingress.activities, "poll_finalized_reports", poll)
    monkeypatch.setattr(ingress, "_temporal", temporal)
    monkeypatch.setattr(ingress, "_process_batch", process_batch)
    with caplog.at_level(logging.WARNING, logger="orchestrator.ingress"):
        _run_poller_for(13, monkeypatch)           # ends on our cancel: the poller did not crash

    assert polls[:12] == [start] * 12               # the cursor never moved while Temporal was down
    assert delivered[0] == ("client", ["dr-1"])     # signalled on the first poll Temporal answered
    assert polls[12] == stamp                       # and only then did the cursor advance
    assert ingress._store().load_cursor()[0] == stamp
    messages = [r.getMessage() for r in caplog.records]
    reason = "RuntimeError: Failed client connect: connection refused"
    held = [m for m in messages if m.startswith("Temporal unreachable")]
    # 11 failed attempts, FAILED_POLLS_PER_WARNING=10: warned at #1 and #10 only, never silent.
    assert held == [
        f"Temporal unreachable (1 consecutive; {reason}); holding 1 finalized report(s) for the next poll",
        f"Temporal unreachable (10 consecutive; {reason}); holding 1 finalized report(s) for the next poll",
    ]
    assert messages.count("Temporal reachable again after 11 failed attempt(s)") == 1
