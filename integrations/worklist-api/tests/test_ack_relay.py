"""#182: after an acknowledgement, the worklist-api tells the orchestrator which workflow to wake.

The relay is best-effort and never raises: a failure leaves the row as it was before #182, and
the workflow still finds the ack in the ledger at the deadline.
"""
from __future__ import annotations

import asyncio

import httpx

from ack_relay import AckRelay
from store import PriorityStore


def _store_with(task_id: str = "task-7", workflow_id: str = "wf_1") -> PriorityStore:
    store = PriorityStore(":memory:")
    store.put_ack_task("1.2.3", workflow_id, task_id)
    return store


def _transport(status: int = 202, seen: list | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((str(request.url), request.read().decode()))
        return httpx.Response(status, json={})
    return httpx.MockTransport(handler)


def test_it_posts_the_task_to_the_workflows_ingress_route():
    seen: list = []
    relay = AckRelay(_store_with(), base_url="http://orchestrator:8090/",
                     transport=_transport(202, seen))
    assert asyncio.run(relay("task-7")) is True
    assert seen == [("http://orchestrator:8090/critical-results/wf_1/acknowledged",
                     '{"taskId":"task-7"}')]


def test_a_task_no_workflow_is_waiting_on_sends_nothing():
    """Archived, never published, or an escalation moved the clock on to on-call's Task."""
    seen: list = []
    relay = AckRelay(_store_with(), base_url="http://orchestrator:8090",
                     transport=_transport(202, seen))
    assert asyncio.run(relay("task-other")) is False
    assert seen == []


def test_it_is_off_without_an_ingress_url(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_INGRESS_URL", raising=False)
    seen: list = []
    relay = AckRelay(_store_with(), transport=_transport(202, seen))
    assert asyncio.run(relay("task-7")) is False
    assert seen == []


def test_an_error_answer_or_an_unreachable_ingress_is_swallowed():
    assert asyncio.run(AckRelay(_store_with(), base_url="http://o:8090",
                                transport=_transport(404))("task-7")) is False

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    assert asyncio.run(AckRelay(_store_with(), base_url="http://o:8090",
                                transport=httpx.MockTransport(refuse))("task-7")) is False


def test_a_store_fault_is_swallowed():
    class Broken:
        def workflow_for_ack_task(self, task_id):
            raise RuntimeError("disk")

    assert asyncio.run(AckRelay(Broken(), base_url="http://o:8090")("task-7")) is False
