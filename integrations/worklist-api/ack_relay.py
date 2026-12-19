"""Tell the orchestrator a critical result was acknowledged (#182).

The ack page writes the acknowledgement to the comms ledger, and the ledger is what the workflow
reads. But the workflow only read it at the deadline, so for the rest of the window (up to a day
under Cat2) the worklist row kept saying "Critical result sent, ack due in ..." and then turned red.
After the ledger write, this asks the orchestrator's ingress to wake the workflow's ack wait, which
then reads the ledger and archives, and the row moves with it.

The page knows only the Task, so the workflow comes from the store: the orchestrator publishes the
Task its clock is on with the AWAITING_ACK step (`study_ack_task`). No row means nothing is waiting
on that Task: the study archived, or an escalation moved the clock to on-call's Task. Then there is
nobody to tell, and nothing is sent.

Best-effort, and never raises. A failed call leaves the row as it was before #182, and the workflow
still finds the ack at the deadline. Off until ORCHESTRATOR_INGRESS_URL is set. The worklist-api
still does not mark the row acknowledged itself: orchestrator state stays the worklist's source of
truth.
"""
from __future__ import annotations

import logging
import os
from typing import Optional
from urllib.parse import quote

import httpx

_log = logging.getLogger("worklist-api.ack-relay")


class AckRelay:
    def __init__(self, store, base_url: Optional[str] = None, timeout: float = 5.0,
                 transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        if base_url is None:
            base_url = os.environ.get("ORCHESTRATOR_INGRESS_URL", "")
        self._store = store
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport

    async def __call__(self, task_id: str) -> bool:
        """True when the orchestrator took it. Never raises."""
        if not self._base:
            return False
        try:
            workflow_id = self._store.workflow_for_ack_task(task_id)
        except Exception:  # noqa: BLE001 - a store fault must not fail the ack page
            _log.warning("ack task %s: could not read the store", task_id, exc_info=True)
            return False
        if not workflow_id:
            _log.info("ack task %s: no workflow is waiting on it", task_id)
            return False
        url = f"{self._base}/critical-results/{quote(workflow_id, safe='')}/acknowledged"
        try:
            async with httpx.AsyncClient(timeout=self._timeout,
                                         transport=self._transport) as client:
                r = await client.post(url, json={"taskId": task_id})
        except httpx.HTTPError as e:
            _log.warning("ack task %s: orchestrator not told (%s)", task_id, type(e).__name__)
            return False
        if r.status_code >= 400:
            _log.warning("ack task %s: orchestrator answered %s for %s",
                         task_id, r.status_code, workflow_id)
            return False
        _log.info("ack task %s: told %s", task_id, workflow_id)
        return True
