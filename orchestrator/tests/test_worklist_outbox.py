"""What the worklist misses while it cannot be reached is sent again (worklist_outbox.py).

The real activities, client and store, against a Worklist API that a test can stop. How the client
decides what goes to the outbox is tested with the client (radagent-common, test_worklist_client.py).
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

pytest.importorskip("temporalio", reason="orchestrator deps not installed")

from radagent_common import worklist_client  # noqa: E402

from orchestrator import activities, worker, worklist_outbox  # noqa: E402

_REAL_ASYNC_CLIENT = httpx.AsyncClient
_AT = "2026-12-26T10:00:00+00:00"


class _Worklist:
    """Answers each POST with `status`, or not at all while it is None. `requests` holds every body it
    was sent, `got` the ones it took."""

    def __init__(self) -> None:
        self.status, self.requests, self.got = 204, [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = (request.url.path, json.loads(request.content))
        self.requests.append(body)
        status = self.status(*body) if callable(self.status) else self.status
        if status is None:
            raise httpx.ConnectError("connection refused", request=request)
        if status < 300:
            self.got.append(body)
        return httpx.Response(status)


@pytest.fixture
def api(monkeypatch, tmp_path) -> _Worklist:
    api = _Worklist()
    monkeypatch.setenv("INGRESS_STORE_PATH", str(tmp_path / "ingress.db"))
    monkeypatch.setattr(worklist_client.httpx, "AsyncClient",
                        lambda **kw: _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(api), **kw))

    async def no_wait(attempt):
        return None

    monkeypatch.setattr(worklist_client, "_sleep_backoff", no_wait)
    return api


def _run(*steps) -> None:
    async def all_of_them():
        for step in steps:
            await step

    asyncio.run(all_of_them())


def _priority(tier: str, study: str = "1.2.3"):
    return activities.publish_priority_activity("wf_1", study, {"priorityTier": tier, "priorityScore": 9})


def _step(step: str, study: str = "1.2.3"):
    return activities.publish_state_activity("wf_1", study, None, _AT, step)


def _archived(study: str = "1.2.3"):
    return activities.publish_state_activity("wf_1", study, "ARCHIVED", _AT)


def _findings():
    return activities.publish_findings_activity(
        "wf_1", "1.2.3", {"findings": [], "overallStatus": "COMPLETE", "ranAt": _AT})


def test_what_was_published_during_an_outage_arrives_after_it(api, caplog):
    api.status = None
    _run(_priority("STAT"), _findings(), _step("SIGNED"), worklist_outbox.resend())
    assert api.got == []

    api.status = 204
    with caplog.at_level("INFO"):
        _run(worklist_outbox.resend())
    assert [(path, body.get("priorityTier") or body.get("overallStatus") or body.get("state"))
            for path, body in api.got] == [("/priority", "STAT"), ("/findings", "COMPLETE"),
                                           ("/state", "SIGNED")]
    assert "sent 3 publish(es) that the worklist had missed" in caplog.text

    _run(worklist_outbox.resend())
    assert len(api.got) == 3, "sent twice"


def test_only_the_newest_state_of_a_study_is_sent(api):
    api.status = None
    _run(_step("SIGNED"), _step("SIGNED", study="4.5.6"), _archived())
    api.status = 204
    _run(worklist_outbox.resend())
    assert [(b["studyInstanceUID"], b.get("state"), b.get("readState")) for _, b in api.got] == [
        ("1.2.3", None, "ARCHIVED"), ("4.5.6", "SIGNED", None)]


def test_a_new_publish_cannot_overtake_one_that_still_waits(api):
    """The worklist is back and the next round has not run yet. Sent directly, STAT would arrive first
    and the ROUTINE that waits would then overwrite it."""
    api.status = None
    _run(_priority("ROUTINE"))
    api.status = 204
    _run(_priority("STAT"))
    assert api.got == []
    _run(worklist_outbox.resend())
    assert [body["priorityTier"] for _, body in api.got] == ["STAT"]

    _run(_priority("URGENT"))  # nothing waits any more, so it goes out directly
    assert [body["priorityTier"] for _, body in api.got] == ["STAT", "URGENT"]


def test_a_publish_made_while_the_older_one_is_on_its_way_is_not_lost(api):
    api.status = None
    _run(_priority("ROUTINE"))

    def newer_one_meanwhile(path, body):
        if body["priorityTier"] == "ROUTINE":
            assert worklist_outbox.replace(path, "1.2.3", {**body, "priorityTier": "STAT"})
        return 204

    api.status = newer_one_meanwhile
    _run(worklist_outbox.resend(), worklist_outbox.resend(), worklist_outbox.resend())
    assert [body["priorityTier"] for _, body in api.got] == ["ROUTINE", "STAT"]


def test_no_answer_ends_the_round_and_a_server_error_does_not(api):
    api.status = None
    _run(_priority("STAT"), _priority("URGENT", study="4.5.6"))
    api.requests.clear()
    _run(worklist_outbox.resend())
    assert len(api.requests) == 1, "asked again although the first got no answer"

    api.status = lambda path, body: 500 if body["studyInstanceUID"] == "1.2.3" else 204
    _run(worklist_outbox.resend())
    assert [body["studyInstanceUID"] for _, body in api.got] == ["4.5.6"]
    api.status = 204
    _run(worklist_outbox.resend())
    assert [body["studyInstanceUID"] for _, body in api.got] == ["4.5.6", "1.2.3"]


@pytest.mark.parametrize("status, why", [
    (500, "HTTP 500 to /state for study 1.2.3"), (None, "no answer (ConnectError)")])
def test_a_publish_that_keeps_waiting_is_in_the_log_every_few_rounds(
        api, monkeypatch, caplog, status, why):
    api.status = None
    _run(_step("HELD"))
    api.requests.clear()
    api.status = lambda path, body: status if len(api.requests) <= 7 else 204

    async def until_it_was_sent():
        rounds = asyncio.create_task(worklist_outbox.resend_forever())
        while not api.got:
            await asyncio.sleep(0.001)
        rounds.cancel()

    monkeypatch.setattr(worklist_outbox, "RESEND_EVERY_S", 0.001)
    monkeypatch.setattr(worklist_outbox, "WARN_EVERY", 3)
    caplog.clear()
    asyncio.run(asyncio.wait_for(until_it_was_sent(), timeout=10))
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        f"after {n} rounds the worklist has still not taken everything: {why}" for n in (3, 6)]


def test_a_round_that_leaves_nothing_starts_the_count_again(monkeypatch, caplog):
    outcomes = ["HTTP 500"] * 2 + [None] + ["HTTP 500"] * 2

    async def resend():
        if not outcomes:
            raise asyncio.CancelledError
        return outcomes.pop(0)

    monkeypatch.setattr(worklist_outbox, "RESEND_EVERY_S", 0)
    monkeypatch.setattr(worklist_outbox, "WARN_EVERY", 3)
    monkeypatch.setattr(worklist_outbox, "resend", resend)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(asyncio.wait_for(worklist_outbox.resend_forever(), timeout=10))
    assert not outcomes and "still not taken everything" not in caplog.text


@pytest.mark.parametrize("status, kept", [(422, False), (307, True)])
def test_a_refused_publish_is_dropped_and_a_redirected_one_is_not(api, caplog, status, kept):
    api.status = None
    _run(_step("HELD"))
    api.status = status
    _run(worklist_outbox.resend())
    assert ("the worklist refused /state for study 1.2.3: HTTP 422" in caplog.text) is not kept
    api.status = 204
    _run(worklist_outbox.resend())
    assert len(api.got) == int(kept)


def test_a_store_that_cannot_be_opened_costs_the_resend_and_not_the_publish(
        api, monkeypatch, tmp_path, caplog):
    """The activity runs with unlimited retries before the read, so an error here would hold up the
    study."""
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("INGRESS_STORE_PATH", str(tmp_path / "file" / "ingress.db"))
    _run(_priority("STAT"))
    assert [body["priorityTier"] for _, body in api.got] == ["STAT"]
    api.status = None
    _run(_priority("URGENT"))
    assert "/priority for study 1.2.3 could not be kept and is lost" in caplog.text


def test_the_worker_keeps_sending_while_it_runs_also_after_a_round_that_failed(api, monkeypatch, caplog):
    api.status = None
    _run(_archived())
    api.status = 204
    rounds, real = [], worklist_outbox.resend

    async def first_one_fails():
        rounds.append(1)
        if len(rounds) == 1:
            raise RuntimeError("database is locked")
        await real()

    async def connected(*args, **kwargs):
        return None

    async def until_it_was_sent(running, stop):
        while not api.got:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(worklist_outbox, "RESEND_EVERY_S", 0.01)
    monkeypatch.setattr(worklist_outbox, "resend", first_one_fails)
    monkeypatch.setattr(worker, "_connect_with_retry", connected)
    monkeypatch.setattr(worker, "build_worker", lambda client: None)
    monkeypatch.setattr(worker, "run_until_stopped", until_it_was_sent)
    asyncio.run(asyncio.wait_for(worker.main(), timeout=10))
    assert [body["readState"] for _, body in api.got] == ["ARCHIVED"]
    assert "a round of worklist resends failed" in caplog.text
