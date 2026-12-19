"""#182: POST /critical-results/{workflowId}/acknowledged relays the ack page's report to the
workflow as the critical_result_acknowledged signal. Called by worklist-api on the compose network.
"""
from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("temporalio", reason="temporalio not installed")
ingress = pytest.importorskip("orchestrator.ingress", reason="orchestrator deps not installed")

from fastapi import HTTPException  # noqa: E402

from orchestrator.workflow import StudyWorkflow  # noqa: E402


class _Handle:
    def __init__(self, client, wf_id):
        self._client, self._wf = client, wf_id

    async def signal(self, signal, arg):
        if self._client.gone:
            raise RuntimeError("workflow not found")
        self._client.signals.append((self._wf, signal, arg))


class _Client:
    def __init__(self, gone: bool = False):
        self.signals: list = []
        self.gone = gone

    def get_workflow_handle(self, wf_id):
        return _Handle(self, wf_id)


@pytest.fixture()
def client():
    c = _Client()
    ingress._client = c
    yield c
    ingress._client = None


def test_an_ack_is_relayed_as_the_signal_with_the_task_id_only(client):
    out = asyncio.run(ingress.critical_result_acknowledged(
        "wf_1", {"taskId": "task-7", "note": "acknowledged by Dr X"}))
    assert out == {"relayed": "task-7"}
    assert client.signals == [("wf_1", StudyWorkflow.critical_result_acknowledged,
                               {"taskId": "task-7"})]


@pytest.mark.parametrize("body", [{}, {"taskId": ""}, {"taskId": 7}, {"taskId": "a b"},
                                  {"taskId": "x" * 65}])
def test_a_body_without_a_task_id_is_refused(client, body):
    with pytest.raises(HTTPException) as e:
        asyncio.run(ingress.critical_result_acknowledged("wf_1", body))
    assert e.value.status_code == 422
    assert client.signals == []


def test_an_archived_or_unknown_workflow_is_a_404():
    ingress._client = _Client(gone=True)
    try:
        with pytest.raises(HTTPException) as e:
            asyncio.run(ingress.critical_result_acknowledged("wf_gone", {"taskId": "task-7"}))
        assert e.value.status_code == 404
    finally:
        ingress._client = None


def test_temporal_down_is_a_503(monkeypatch):
    async def down():
        raise RuntimeError("connection refused")

    monkeypatch.setattr(ingress, "_temporal", down)
    with pytest.raises(HTTPException) as e:
        asyncio.run(ingress.critical_result_acknowledged("wf_1", {"taskId": "task-7"}))
    assert e.value.status_code == 503
