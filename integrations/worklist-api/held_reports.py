"""Signed reports on hold, for the radiologist who signed them (#227).

When verification holds a signed report, the sign-off ladder has no channel to page anybody on, so
the radiologist who signed it heard nothing. The inbox (#161, see inbox.py) now tells them: its
summary carries a count, and its page lists the reports, each row opening the study page (#160)
that names the rules holding it.

Which studies are on hold is the step the orchestrator publishes (#158). Who signed is only in the
RIS, because fhir2 drops a report's interpreter. So the study's accession number leads to the RIS
order and its signed report, read with the caller's own session like every label of the inbox.

Three rules, each pinned by tests/test_held_reports.py:

1. A held report is shown to the radiologist who signed it and to nobody else.
2. "Could not look" is not "none". Without an answer the count is null, never 0.
3. The critical results wait two seconds for this at most, and are shown whatever happens here.
   What was found by then is kept for the next request.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import NamedTuple, Optional
from urllib.parse import quote

import httpx

from ack import Proof

_log = logging.getLogger("worklist-api.held-reports")

CHECK_SECONDS = 2.0
# How long "the RIS has no signed report here that you may read" stands before it is asked again:
# the inbox summary runs on every page of the RIS.
NOTHING_SECONDS = 600.0
_READ_CONCURRENCY = 6

_Hold = tuple[str, str]     # (workflow id, on hold since)


class HeldReport(NamedTuple):
    workflow_id: str
    since: str
    order_uuid: str


class HeldReports:
    def __init__(self, store, orthanc, records, check_seconds: float = CHECK_SECONDS):
        self._store = store
        self._orthanc = orthanc
        self._records = records
        self._check_seconds = check_seconds
        # Both are facts about the hold, the same whoever asks, so one caller's answer serves the
        # next. A caller still learns only of the holds that carry their own provider (rule 1).
        self._accessions: dict[_Hold, str] = {}
        self._signers: dict[_Hold, tuple[str, str]] = {}    # -> (signer's provider, order uuid)
        # "Nothing here" also depends on what the caller may read, so it is kept per caller.
        self._nothing_until: dict[tuple[_Hold, str], float] = {}

    async def signed_by(self, provider_uuid: str, proof: Proof) -> Optional[list[HeldReport]]:
        """The reports on hold that this provider signed, longest on hold first. None when none was
        found and at least one hold could not be checked (rule 2)."""
        try:
            holds = self._holds()
            checked = await self._check(holds, provider_uuid, proof)
        except Exception:  # noqa: BLE001 - rule 3: the caller's critical results are still shown
            _log.warning("could not check the reports on hold", exc_info=True)
            return None
        mine = [HeldReport(hold[0], hold[1], self._signers[hold][1]) for hold in holds
                if self._signers.get(hold, ("", ""))[0] == provider_uuid]
        return sorted(mine, key=lambda held: held.since) if mine or checked else None

    def _holds(self) -> set[_Hold]:
        holds = {(s["workflowId"], s["stepChangedAt"])
                 for s in self._store.all_step_states().values() if s["step"] == "HELD"}
        # A hold that ended takes what was remembered about it along; one that starts again has a
        # new time, and its report may have another signer.
        for memory in (self._accessions, self._signers):
            for hold in [h for h in memory if h not in holds]:
                del memory[hold]
        for key in [k for k in self._nothing_until if k[0] not in holds]:
            del self._nothing_until[key]
        return holds

    async def _check(self, holds: set[_Hold], provider_uuid: str, proof: Proof) -> bool:
        """Look up who signed each hold that is not known yet. False when one gave no answer."""
        now = time.monotonic()
        unknown = [h for h in holds if h not in self._signers
                   and self._nothing_until.get((h, provider_uuid), 0.0) <= now]
        if not unknown:
            return True
        limit = asyncio.Semaphore(_READ_CONCURRENCY)

        async def look_up(hold: _Hold) -> None:
            async with limit:
                accession = await self._accession(hold)
                # Never a blank number: the RIS order search then answers with every order it has.
                found = await self._records.signer(accession, proof) if accession else None
            if found:
                self._signers[hold] = found
            else:
                self._nothing_until[(hold, provider_uuid)] = time.monotonic() + NOTHING_SECONDS

        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(look_up(h) for h in unknown), return_exceptions=True),
                self._check_seconds)
        except asyncio.TimeoutError:
            _log.warning("checking %d report(s) on hold took longer than %.0f s",
                         len(unknown), self._check_seconds)
            return False
        failed = [r for r in results if isinstance(r, BaseException)]
        if failed:
            _log.warning("%d of %d report(s) on hold could not be checked, first: %s",
                         len(failed), len(unknown), type(failed[0]).__name__)
        return not failed

    async def _accession(self, hold: _Hold) -> str:
        """The study's accession number from Orthanc, "" when it has none."""
        if hold not in self._accessions:
            try:
                study = await self._orthanc.get_study(quote(hold[0].removeprefix("wf_"), safe=""))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                study = None    # an answer: Orthanc no longer has this study
            tags = (study or {}).get("MainDicomTags") or {}
            self._accessions[hold] = (tags.get("AccessionNumber") or "").strip()
        return self._accessions[hold]
