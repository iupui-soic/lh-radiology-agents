"""The check before Complete (#164), for the report form of the radiology module.

GET /presign-check?report=<uuid of a saved draft>
  200 {"draftRead": bool, "issues": [{"ruleId": str, "severity": "INFO" | "WARN" | "FAIL"}]}

The rules that would hold the report after the sign (WARN and FAIL do), from the rule library that
runs then. With `draftRead` false nothing was checked, which is not the same as nothing found: fhir2
does not have the draft, or has it as it was before its last save. Save Draft puts that right.

Served under /openmrs/ (the front door strips the prefix, as for the inbox) so the OpenMRS session
cookie arrives. Three rules, each pinned by tests/test_presign_check.py:

1. Only for a draft the caller may open. The report is read from the RIS with the caller's own
   session first, and the RIS gives a draft only to a user who may edit reports. Anyone else gets a
   404 and nothing is checked, because a rule id can say that a critical finding is in the draft.
2. A failed check is a 503, never a clean result. The form then says that it could not check.
3. It changes nothing: one GET, and what comes back is rule ids and severities, never report text.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ack import Proof
from inbox import _HEADERS, RecordReader, _parse_time

_log = logging.getLogger("worklist-api.presign-check")

# Goes into a RIS and an orchestrator URL: letters, digits and hyphens only, so it stays in its path.
_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
# The orchestrator reads the draft and asks two agents, one of which may ask a language model.
_TIMEOUT_SECONDS = 60.0


class DraftReader(RecordReader):
    """Reads a draft from the RIS AS THE CALLER."""

    async def saved_at(self, report_uuid: str, proof: Proof) -> Optional[datetime]:
        """When the RIS last saved this draft. None for a report the caller may not open, a completed
        one, and one that cannot be read."""
        body = await self._get(f"radiologyreport/{report_uuid}",
                               "custom:(status,auditInfo:(dateCreated,dateChanged))", proof)
        if not isinstance(body, dict) or body.get("status") != "DRAFT":
            return None
        audit = body.get("auditInfo") or {}
        return _parse_time(audit.get("dateChanged") or audit.get("dateCreated"))


class PresignCheckClient:
    """Asks the orchestrator, which has what the rules need besides the draft."""

    def __init__(self, base_url: Optional[str] = None, token: Optional[str] = None,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.base_url = (base_url or os.environ.get(
            "ORCHESTRATOR_URL", "http://orchestrator:8090")).rstrip("/")
        self._token = os.environ.get("INTERNAL_API_TOKEN", "") if token is None else token
        self._transport = transport

    async def check(self, report_uuid: str) -> Optional[dict]:
        """The orchestrator's answer, or None when there is none."""
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, transport=self._transport) as c:
                r = await c.get(f"{self.base_url}/internal/reports/{report_uuid}/presign-check",
                                headers={"X-Internal-Token": self._token})
            if r.status_code == 200:
                return r.json()
            _log.warning("pre-sign check of report %s: the orchestrator answered %d",
                         report_uuid, r.status_code)
        except Exception as e:  # noqa: BLE001 - rule 2: no answer is a 503, never a clean result
            _log.warning("pre-sign check of report %s: no answer from the orchestrator (%s)",
                         report_uuid, type(e).__name__)
        return None


def _json(body: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status_code, headers=_HEADERS)


def create_presign_check_router(drafts: DraftReader, checker: PresignCheckClient) -> APIRouter:
    router = APIRouter()

    @router.get("/presign-check")
    async def presign_check(request: Request) -> JSONResponse:
        jsessionid = request.cookies.get("JSESSIONID", "")
        if not jsessionid:
            return _json({"error": "not signed in"}, 401)
        report = request.query_params.get("report", "")
        if not _ID.fullmatch(report):
            return _json({"error": "expected a report"}, 400)

        # Rule 1.
        saved_at = await drafts.saved_at(report, Proof(cookies={"JSESSIONID": jsessionid}))
        if saved_at is None:
            return _json({"error": "draft not available"}, 404)

        answer = await checker.check(report)
        if answer is None:
            return _json({"error": "the check could not run"}, 503)
        checked_at = _parse_time(answer.get("draftSavedAt"))
        if not answer.get("draftRead") or checked_at is None or checked_at < saved_at:
            return _json({"draftRead": False, "issues": []})
        return _json({"draftRead": True, "issues": [
            {"ruleId": issue["ruleId"], "severity": issue["severity"]} for issue in answer["issues"]]})

    return router
