"""Worklist API — serves OHIF a sorted *reading* worklist (distinct from DICOM MWL).

Join sources:
  * Orthanc (source of truth for what studies exist and their DICOM metadata) via
    `radagent_common.orthanc_client.OrthancClient.list_completed_studies`;
  * orchestrator triage priority (source of truth for reading order) via a local
    durable SQLite store — orchestrator's `publish_priority_activity` POSTs to
    `/priority` when each study's triage completes;
  * LH-Radiology radiologist assignment — read-only per CLAUDE.md locked decision;
    `NullAssignmentReader` returns None for every study until the RIS integration
    is wired (M3).

Sort key: priorityTier bucket (STAT > URGENT > ROUTINE), then priorityScore
descending, then studyDate ascending (older stat cases float above newer ones).
Studies Orthanc knows about but the orchestrator has not yet triaged appear as
ROUTINE / 50 so they land at the bottom rather than being invisible.

Response shape (documented, not schema-locked — the OHIF extension is issue #21):
  {
    "items": [
      {
        "orthancStudyId":    str,
        "studyInstanceUID":  str,
        "accessionNumber":   str,
        "modality":          str,
        "studyDescription":  str,
        "studyDate":         str,   // "YYYYMMDD" from DICOM
        "priorityTier":      "STAT" | "URGENT" | "ROUTINE",
        "priorityScore":     int,   // 0..100
        // #107: CAD findings joined per-study so the row can render a margin badge
        // (raw-to-op ratio) instead of a bare "AI positive" signal. Null until the
        // workflow publishes; otherwise the shape from /findings minus the study
        // key. The row-side UI filters to COMPLETE for the badge and falls back to
        // silence when rawScore/opThreshold are null (referral rules, stubs, no-torch).
        "aiFindings":        null | { "findings": Finding[], "overallStatus": string },
        "workflowId":        str | null,   // null when un-triaged
        "assignment":        {"radiologistId": str, "assignedAt": iso8601} | null,
        "readState":         str | null,   // #108: null = still to read; "ARCHIVED" = read
        "readAt":            iso8601 | null,
        // #158: the step before ARCHIVED, null when none was published (or once archived).
        // #159: SIGN_REFUSED while ris-sign-bridge refuses the study's RIS sign; it wins over
        // the orchestrator's step and over readState until the bridge or a restage clears it.
        "step":              "AI_DRAFT_READY" | "SIGNED" | "HELD" | "AWAITING_ACK"
                             | "SIGN_REFUSED" | null,
        "stepRuleIds":       str[],          // HELD: the rule ids holding it; ids, never text
        "stepDeadline":      iso8601 | null, // AWAITING_ACK: when the acknowledgement is due
        "stepReason":        str | null,     // SIGN_REFUSED: impression_missing | stale_final
        "stepAt":            iso8601 | null  // when the step was reached
      },
      ...
    ],
    "generatedAt": iso8601
  }

Owner: Parvati. No DICOM tag mutation.
"""
from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from radagent_common.comms_ledger import CommsLedgerClient
from radagent_common.orthanc_client import OrthancClient
from radagent_common.tracing import now_iso

from ack import OpenmrsIdentity, create_ack_router
from ack_relay import AckRelay
from chart_state import create_chart_state_router
from inbox import RecordReader, create_inbox_router
from presign_check import DraftReader, PresignCheckClient, create_presign_check_router
from study import OrchestratorTimelineClient, StudyContextReader, create_study_router
from viewer_sign_in import PassSigner, create_viewer_sign_in_router
from findings import create_findings_router
from held_reports import HeldReports
from findings_store import FindingsStore
from assignment import AssignmentReader, NullAssignmentReader
from store import PriorityStore

# --- Sort logic --------------------------------------------------------------
# priorityTier is the primary bucket; priorityScore ties (higher = read first);
# studyDate breaks further ties (older = read first, so a stat case queued
# yesterday floats above a stat case queued this morning).
_TIER_RANK = {"STAT": 0, "URGENT": 1, "ROUTINE": 2}
_DEFAULT_TIER = "ROUTINE"
_DEFAULT_SCORE = 50
# #158: once signed, a study has no reading left to do, so it sinks below unread work like a
# finished read does (#108). AI_DRAFT_READY comes before the sign: that study is still to read.
_POST_SIGN_STEPS = frozenset({"SIGNED", "HELD", "AWAITING_ACK"})
_RULE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
# #159: a RIS sign the bridge refused. The radiologist has signed, but the sign never reached the
# chart, so the study still needs them: it stays in the to-read block even when a rehearsal's
# workflow already archived it (the stale-final case).
SIGN_REFUSED = "SIGN_REFUSED"


class PriorityPush(BaseModel):
    """Body of `POST /priority` — the orchestrator's triage-published event.

    Kept flat (no nested StudyContext) because the orchestrator is the caller
    and already has all fields resolved; this endpoint is not part of the
    externally-consumed /worklist contract."""
    studyInstanceUID: str = Field(..., min_length=1)
    workflowId:       str = Field(..., min_length=1)
    priorityTier:     str = Field(..., pattern=r"^(STAT|URGENT|ROUTINE)$")
    priorityScore:    int = Field(..., ge=0, le=100)


class StatePush(BaseModel):
    """Body of `POST /state` — the orchestrator's terminal-state event (#108), or a step (#158).

    Same shape and same posture as PriorityPush: flat, orchestrator-only, not part of the
    externally-consumed /worklist contract. `readState` is left as a free string rather than an
    enum of today's State values, because the worklist only needs to know THAT the read finished;
    pinning the orchestrator's state vocabulary here would make every future state rename a
    two-service change.

    #158 adds the steps before that, in `state`. Those ARE an enum: the worklist renders and
    sorts by them, so an unknown step is rejected rather than shown raw or sorted by guesswork.
    A push carries exactly one of the two. `ruleIds` (HELD) must look like rule ids, which keeps
    report text out of the worklist even if a caller got it wrong; `deadline` (AWAITING_ACK) must
    parse as ISO 8601.

    #159: SIGN_REFUSED comes from ris-sign-bridge, not the orchestrator, and carries a `reason`
    code (impression_missing, stale_final), the only state that does. A code, not text, for the
    same reason ruleIds are ids."""
    studyInstanceUID: str = Field(..., min_length=1)
    workflowId:       str = Field(..., min_length=1)
    readState:        Optional[str] = Field(None, min_length=1)
    changedAt:        str = Field(..., min_length=1)
    state:            Optional[str] = Field(
        None, pattern=r"^(AI_DRAFT_READY|SIGNED|HELD|AWAITING_ACK|SIGN_REFUSED)$")
    ruleIds:          list[str] = Field(default_factory=list, max_length=32)
    deadline:         Optional[str] = None
    reason:           Optional[str] = Field(None, pattern=r"^[a-z0-9][a-z0-9_]{0,63}$")
    # The ledger Task the clock is on (AWAITING_ACK, #182): an id, so the ack page can find the
    # workflow to wake.
    ackTaskId:        Optional[str] = Field(None, pattern=r"^[A-Za-z0-9\-.]{1,64}$")

    @field_validator("ruleIds")
    @classmethod
    def _ids_only(cls, rule_ids: list[str]) -> list[str]:
        if not all(_RULE_ID.match(r) for r in rule_ids):
            raise ValueError("ruleIds must be rule ids (lowercase letters, digits and hyphens)")
        return rule_ids

    @field_validator("deadline")
    @classmethod
    def _iso_deadline(cls, deadline: Optional[str]) -> Optional[str]:
        if deadline is not None:
            datetime.fromisoformat(deadline)  # ValueError -> 422
        return deadline

    @model_validator(mode="after")
    def _exactly_one_kind(self) -> "StatePush":
        if (self.readState is None) == (self.state is None):
            raise ValueError("send exactly one of readState (the read finished) or state (a step)")
        if (self.state == SIGN_REFUSED) != (self.reason is not None):
            raise ValueError("a reason goes with SIGN_REFUSED, and SIGN_REFUSED needs one")
        return self


# --- App factory -------------------------------------------------------------
# Split so tests can inject fakes without touching env vars.

def create_app(
    orthanc: Optional[OrthancClient] = None,
    store: Optional[PriorityStore] = None,
    assignment: Optional[AssignmentReader] = None,
    ledger: Optional[CommsLedgerClient] = None,
    identity: Optional[OpenmrsIdentity] = None,
    findings_store: Optional[FindingsStore] = None,
    records: Optional[RecordReader] = None,
    viewer_signer: Optional[PassSigner] = None,
    ack_relay: Optional[AckRelay] = None,
    orchestrator_client: Optional[OrchestratorTimelineClient] = None,
    study_context_reader: Optional[StudyContextReader] = None,
    drafts: Optional[DraftReader] = None,
    presign_checker: Optional[PresignCheckClient] = None,
) -> FastAPI:
    app = FastAPI(title="LH-Radiology Worklist API")

    app.state.orthanc = orthanc or OrthancClient()
    app.state.store = store or PriorityStore(
        os.environ.get("WORKLIST_STORE_PATH", "/var/lib/lhrad/worklist.sqlite"))
    app.state.assignment = assignment or NullAssignmentReader()

    # The #79 ack surface (see ack.py). Inert until CRITCOM_ACK_HMAC_SECRET is configured:
    # unsigned links are never minted producer-side and the verifier here fails closed.
    ledger = ledger or CommsLedgerClient()
    identity = identity or OpenmrsIdentity()
    # #182: after an acknowledgement, wake the workflow's ack wait so the row moves now, not at
    # the deadline. Off until ORCHESTRATOR_INGRESS_URL is set.
    ack_relay = ack_relay or AckRelay(app.state.store)
    app.include_router(create_ack_router(ledger, identity, ack_relay))

    # The referring physician's "My critical results" (#161, see inbox.py): the same ledger and the
    # same session identity as the ack page, and the physician's own session for the labels. It
    # also lists the reports on hold that the caller signed (#227, see held_reports.py).
    records = records or RecordReader()
    app.include_router(create_inbox_router(
        ledger, identity, records, HeldReports(app.state.store, app.state.orthanc, records)))

    # The state of the critical results in one patient's chart (#156, see chart_state.py), for the
    # radiology module's Overview box: the same ledger, identity and reader, and the caller's own
    # session to prove they can open the chart before any Task is read.
    app.include_router(create_chart_state_router(ledger, identity, records))

    # The check before Complete (#164, see presign_check.py), for the radiology module's report form:
    # the caller's own session to prove they may open the draft, then the orchestrator's answer.
    app.include_router(create_presign_check_router(
        drafts or DraftReader(), presign_checker or PresignCheckClient()))

    # The #163 viewer sign-in (see viewer_sign_in.py): the OpenMRS session as the one sign-in for
    # the reading worklist and the viewer, checked by the front door's forward_auth.
    app.include_router(create_viewer_sign_in_router(identity, viewer_signer or PassSigner()))

    # The #160 centralized read-only study page (see study.py): served under /openmrs/study/...
    app.include_router(create_study_router(
        app.state.store,
        identity,
        orchestrator_client=orchestrator_client,
        context_reader=study_context_reader,
        orthanc=app.state.orthanc,
    ))

    # The #89 findings surface (see findings.py). Orchestrator publishes interpretation.runTools
    # output here after the pre-read fan-out; the OHIF extension reads back for client-side
    # AI-evidence rendering. Separate DB file from PriorityStore so the two lifecycles are
    # independent (e.g., wiping findings during dev doesn't drop worklist priority).
    # Injectable for tests (#107: /worklist joins findings, wanted a fake store); env-driven
    # default preserved so the deployed binary is untouched by the parameter.
    app.state.findings_store = findings_store or FindingsStore(
        os.environ.get("WORKLIST_FINDINGS_STORE_PATH", "/var/lib/lhrad/findings.sqlite"))
    app.include_router(create_findings_router(app.state.findings_store))

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "priorityStoreSize": app.state.store.size()}

    @app.post("/priority", status_code=204)
    async def push_priority(body: PriorityPush) -> None:
        """Orchestrator publishes triage output here. Idempotent per
        studyInstanceUID: a re-fired triage upserts the current score.

        TODO(M3): authenticate this endpoint. Currently open — internal on the
        docker-compose network only. When the API moves off the internal network
        add a shared-secret header check here."""
        app.state.store.put(
            body.studyInstanceUID, body.workflowId,
            body.priorityTier, body.priorityScore, now_iso(),
        )

    @app.post("/state", status_code=204)
    async def push_state(body: StatePush) -> None:
        """Orchestrator publishes the study's terminal workflow state here (#108).

        Idempotent per studyInstanceUID, and re-readable: a restaged study's second read
        overwrites the first record rather than colliding.

        #158: or a step before that. Archiving clears the step, so a finished study reports
        readState alone and never a stale "awaiting acknowledgement".

        TODO(M3): authenticate this endpoint, together with /priority and /findings. Currently
        open on the internal compose network only."""
        if body.readState is not None:
            app.state.store.put_read_state(
                body.studyInstanceUID, body.workflowId, body.readState, body.changedAt, now_iso(),
            )
            app.state.store.clear_step_state(body.studyInstanceUID)
            return
        if body.state == SIGN_REFUSED:
            app.state.store.put_refusal(
                body.studyInstanceUID, body.workflowId, body.reason, body.changedAt, now_iso(),
            )
            return
        stored = app.state.store.put_step_state(
            body.studyInstanceUID, body.workflowId, body.state, body.ruleIds, body.deadline,
            body.changedAt, now_iso(),
        )
        if stored and body.state == "AWAITING_ACK" and body.ackTaskId:
            app.state.store.put_ack_task(body.studyInstanceUID, body.workflowId, body.ackTaskId)

    @app.delete("/state/{study_instance_uid}", status_code=204)
    async def clear_state(study_instance_uid: str) -> None:
        """Return a study to the unread worklist.

        The run-book reset path (`report_seeder.py restage` plus an event re-fire) puts a study
        back for a fresh read. The re-fired workflow only republishes its read-state when it
        archives AGAIN, so without this the row would stay marked read for the whole of the next
        rehearsal. Its step goes too (#158): a restaged study is back to unread, not "held". So
        does a refused sign (#159): the restage voids the report the bridge refused."""
        app.state.store.clear_read_state(study_instance_uid)
        app.state.store.clear_step_state(study_instance_uid)
        app.state.store.clear_refusal(study_instance_uid)

    @app.delete("/state/{study_instance_uid}/refusal", status_code=204)
    async def clear_refusal(study_instance_uid: str) -> None:
        """Take a refused sign off the row (#159): ris-sign-bridge calls this once the sign lands,
        or once the refused report is voided. Only the refusal goes; the orchestrator's step and
        readState stay as they were."""
        app.state.store.clear_refusal(study_instance_uid)

    @app.get("/worklist")
    async def worklist() -> dict:
        """Return studies sorted by orchestrator priority, annotated with
        assignment. See the module docstring for the response shape."""
        try:
            studies = await app.state.orthanc.list_completed_studies()
        except Exception as e:  # noqa: BLE001 — Orthanc down: fail loud, not silent
            raise HTTPException(status_code=503,
                                detail=f"Orthanc unreachable: {e}") from e

        priorities = app.state.store.all()   # single query, no N+1
        read_states = app.state.store.all_read_states()   # ditto (#108)
        steps = app.state.store.all_step_states()          # ditto (#158)
        refusals = app.state.store.all_refusals()          # ditto (#159)
        # #107: same join shape, so the reading worklist's AI indicator can render the CAD
        # margin (rawScore vs opThreshold) rather than a bare "positive exists" signal. The
        # cohort's positives cluster at calibrated p=0.50-0.53, which reads as a coin flip
        # on any surface that shows only p; the raw-to-op ratio distinguishes a 3.1x call
        # from a 1.01x one. Pass through everything the store has; the row-side UI decides
        # what to render.
        findings_by_uid = app.state.findings_store.all()
        items = []
        for study in studies:
            uid = study.get("studyInstanceUID", "")
            prio = priorities.get(uid)
            read = read_states.get(uid)
            step = steps.get(uid)
            refusal = refusals.get(uid)
            if refusal:
                # #159: a refused sign is the step to show, over whatever the orchestrator last
                # published; that step comes back once the bridge clears the refusal.
                step = {"step": SIGN_REFUSED, "reason": refusal["reason"],
                        "stepChangedAt": refusal["changedAt"]}
            assignment = await app.state.assignment.get(uid)
            found = findings_by_uid.get(uid)
            items.append({
                **study,
                "priorityTier":  (prio or {}).get("priorityTier", _DEFAULT_TIER),
                "priorityScore": (prio or {}).get("priorityScore", _DEFAULT_SCORE),
                "workflowId":    (prio or {}).get("workflowId"),
                "assignment":    assignment,
                # None until the orchestrator publishes a terminal state (#108). Null means
                # "not read yet", never "we don't know", because the publish is the only writer.
                "readState":     (read or {}).get("readState"),
                "readAt":        (read or {}).get("readStateChangedAt"),
                # #158: where the study is before ARCHIVED; null when nothing was published.
                "step":          (step or {}).get("step"),
                "stepRuleIds":   (step or {}).get("ruleIds") or [],
                "stepDeadline":  (step or {}).get("deadline"),
                "stepReason":    (step or {}).get("reason"),
                "stepAt":        (step or {}).get("stepChangedAt"),
                # #107: findings are None when the workflow has not yet published for this study
                # (interpretation still running, worker down, or the study pre-dates the findings
                # store). Never [] as a "published nothing" signal is distinct from "publish
                # hasn't run": the UI's fallback for null is silence; for an empty published set
                # it is also silence, but for a set with a COMPLETE the UI renders the badge.
                "aiFindings":    None if found is None else {
                    "findings":      found["findings"],
                    "overallStatus": found["overallStatus"],
                },
            })

        items.sort(key=lambda it: (
            # Read studies sink below every unread one, whatever their tier (#108). A signed STAT
            # study outranking an unread STAT study is precisely the failure this fixes: the
            # reading list is a queue of work left to do, and finished work does not belong at
            # the top of it. Since #158 that starts at the sign, not at ARCHIVED, which can be a
            # day later behind the ack window. A refused sign (#159) is not finished work, even on
            # an archived row: the sign never reached the chart. Keep in step with sortByPriority
            # in the viewer.
            0 if it["step"] == SIGN_REFUSED
            else 1 if it["readState"] or it["step"] in _POST_SIGN_STEPS else 0,
            _TIER_RANK.get(it["priorityTier"], 99),
            -int(it["priorityScore"]),
            # A missing/empty studyDate must sort LAST within its tier, not first.
            # Ascending "" would otherwise rank an undated study as the oldest case
            # and float it above genuinely old stat studies.
            it.get("studyDate") or "99999999",
        ))

        return {"items": items, "generatedAt": now_iso()}

    return app


# Uvicorn entrypoint (`uvicorn main:app` per the other agents' Dockerfiles).
app = create_app()
