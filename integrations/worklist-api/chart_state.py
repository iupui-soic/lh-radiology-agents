"""The acknowledgement state of the critical results in one patient's chart (#156).

The radiology module's "AI critical result notifications" box on the patient dashboard lists the
notifications the agents write into the chart, each naming its ledger ack Task. On its own it
cannot tell an open result from one already acknowledged, because that state lives in the comms
ledger. This route answers it for the Tasks the box shows, so each entry can say who acknowledged
and when, drop its Acknowledge link once the loop is closed, and the dashboard can show a banner on
every tab while anything is still waiting.

Served under /openmrs/ (the front door strips the prefix, as for the ack page and the inbox) so the
OpenMRS session cookie arrives. Four rules, each pinned by tests/test_chart_state.py:

1. Who asks comes from the session, never from the request. Without a live OpenMRS session the
   answer is 401, with no Basic challenge, so a browser never shows a login box for it.
2. Only what the box itself shows the caller. The patient is read from OpenMRS AS the caller
   first; when that fails the answer is 404 and no Task is read. Then the patient's notification
   entries are read AS the caller, with the box's own query, and only the Task ids they name are
   looked up: ledger ids are sequential numbers, and without this a caller who may open the
   patient but not read its observations could try ids and learn about results the box would not
   show them. When the entries cannot be read, nothing is answered. Only ack Tasks for that patient
   are answered: an id that names another patient's Task, or a Task that is not an ack Task, is
   left out.
3. States, words and times only. The words are the inbox's (`inbox.assess`), so a referring
   physician reads the same status in the chart and in "My critical results". No finding text and
   no other part of the Task.
4. It changes nothing: one GET.

GET /critical-results/state?patient=<patient uuid>&task=<ack Task id>[&task=...]
  200 {"tasks": {"<id>": {"state": "open" | "escalated" | "acknowledged", "status": str,
                          "deadline": iso8601 | null, "acknowledgedAt": iso8601 | null}},
       "unacknowledged": int}
  A Task that cannot be read, or that rule 2 leaves out, is absent from "tasks" and from the count,
  so with one of two waiting Tasks unreadable the count is 1. The box then shows that entry as it
  did before #156, its Acknowledge link included.

When an escalation pages on-call, the communications agent rewrites the chart entry to name
on-call's new ack Task (#123), so the box follows the live loop rather than the Task that was
missed. With nobody on call the entry keeps the missed Task, which reads "Not acknowledged in
time".
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ack import OpenmrsIdentity, Proof
from inbox import _HEADERS, RecordReader, _deadline, _is_ack_task, _ref_id, assess

_log = logging.getLogger("worklist-api.chart-state")

# What may go into an OpenMRS or ledger URL: a patient uuid and Task ids. Letters, digits and
# hyphens only, so no id can step out of its path with "/" or "..".
_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
MAX_TASKS = 100
_READ_CONCURRENCY = 6


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _json(body: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status_code, headers=_HEADERS)


def create_chart_state_router(ledger, identity: OpenmrsIdentity, records: RecordReader) -> APIRouter:
    router = APIRouter()

    @router.get("/critical-results/state")
    async def chart_state(request: Request) -> JSONResponse:
        # Rule 1: the existing OpenMRS session or nothing, and never a Basic challenge.
        jsessionid = request.cookies.get("JSESSIONID", "")
        caller = await identity.whoami_session(jsessionid) if jsessionid else None
        if caller is None:
            return _json({"error": "not signed in"}, 401)

        patient = request.query_params.get("patient", "")
        task_ids = list(dict.fromkeys(request.query_params.getlist("task")))
        if (not _ID.fullmatch(patient) or not task_ids or len(task_ids) > MAX_TASKS
                or not all(_ID.fullmatch(t) for t in task_ids)):
            return _json({"error": f"expected a patient and 1 to {MAX_TASKS} task ids"}, 400)

        # Rule 2: the caller must be able to open this chart, asked with their own session.
        proof = Proof(cookies={"JSESSIONID": jsessionid})
        if not await records.can_read_patient(patient, proof):
            return _json({"error": "patient not available"}, 404)
        # Then only the Tasks the patient's notifications name, read as the caller with the box's
        # own query: what the box itself would show them.
        named = await records.notification_task_ids(patient, proof)
        if named is None:
            _log.warning("chart state: the patient's notifications could not be read; "
                         "none answered")
            return _json({"tasks": {}, "unacknowledged": 0})
        if any(t not in named for t in task_ids):
            _log.warning("chart state: %d task id(s) named by no notification of this patient; "
                         "left out", sum(t not in named for t in task_ids))
        task_ids = [t for t in task_ids if t in named]

        now = datetime.now(timezone.utc)
        semaphore = asyncio.Semaphore(_READ_CONCURRENCY)

        async def one(task_id: str) -> Optional[tuple[str, dict]]:
            async with semaphore:
                try:
                    task = await ledger.get_task(task_id)
                except Exception:  # noqa: BLE001 - that entry keeps its pre-#156 look
                    _log.warning("chart state: ack task %s could not be read", task_id)
                    return None
            if not _is_ack_task(task) or _ref_id(task.for_).lower() != patient.lower():
                _log.warning("chart state: task %s is not an ack Task for the patient asked "
                             "about; left out", task_id)
                return None
            state, words, acknowledged_at = assess(task, now)
            return task_id, {"state": state, "status": words, "deadline": _iso(_deadline(task)),
                             "acknowledgedAt": _iso(acknowledged_at)}

        tasks = dict(r for r in await asyncio.gather(*(one(t) for t in task_ids)) if r)
        unacknowledged = sum(t["state"] != "acknowledged" for t in tasks.values())
        _log.info("chart state served: %d of %d task(s) answered, %d unacknowledged",
                  len(tasks), len(task_ids), unacknowledged)
        return _json({"tasks": tasks, "unacknowledged": unacknowledged})

    return router
