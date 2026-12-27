"""StudyWorkflow — one instance per study. The durable state machine from ARCHITECTURE.md

Determinism rules (Temporal): no I/O, no wall-clock, no randomness in this file.
- All I/O is in activities (orchestrator/activities.py), called by name.
- Use workflow.now() for time, workflow.wait_condition() for human-gated waits.

Signals drive the two human gates:
- report_finalized      -> leaves AWAITING_RADIOLOGIST (RIS poller sends this)
- signoff_acknowledged  -> leaves AWAITING_SIGNOFF by WAIVING an unchanged report (#57 override)
- report_addended       -> leaves AWAITING_SIGNOFF by REPLACING the report with a corrected one,
                           so the VERIFY loop re-verifies and can PASS (#56 (a) / #66). One that
                           lands during IMPRESSION or a verify that passes is re-verified before the
                           dispatch (#211); one that lands after the dispatch is dead-lettered for
                           a human (#183)
- critical_result_acknowledged -> wakes the critical-result ack wait, which then asks the ledger
                           instead of sleeping to the deadline (#182; the ack page sends it)
"""
from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, WorkflowAlreadyStartedError

from .state import (
    State,
    ACT_CALL_AGENT,
    ACT_START_AGENT,
    ACT_PUBLISH_FINDINGS,
    ACT_PUBLISH_STATE,
    ACT_PUBLISH_PRIORITY,
    ACT_ESCALATE,
    ACT_LOAD_ESCALATION_POLICY,
    ACT_WRITE_PRESIGN_IMPRESSION,
    ACT_RECORD_POLICY_FAILURE,
    ACT_RECORD_SIGNOFF_ABANDONED,
    ACT_RECORD_UNVERIFIED_ADDENDUM,
    ACT_LOAD_FOLLOWUP_POLICY,
    ACT_CHECK_FOLLOWUP,
    ACT_FIND_ORDER,
    STEP_AI_DRAFT_READY,
    STEP_SIGNED,
    STEP_HELD,
    STEP_AWAITING_ACK,
    UNRESOLVED_PATIENT,
    NO_ACTION_NEEDED,
    PRESIGN_WRITE_ATTEMPTS,
)

# Tunables (could be moved to a config activity later).
PRE_READ_TIMEOUT = timedelta(minutes=5)
SKILL_TIMEOUT = timedelta(minutes=10)
# LEGACY sign-off gate timeouts, tier-dependent (#23): STAT reads escalate fastest, ROUTINE
# slowest. Since #29 the gate normally climbs the escalation ladder from
# orchestrator/config/escalation-policy.yaml (whose rung 1 mirrors these values); this map is the
# fallback when that policy cannot be loaded -- a config disaster must not silence escalation.
SIGNOFF_GATE_TIMEOUTS = {
    "STAT": timedelta(hours=1),
    "URGENT": timedelta(hours=2),
    "ROUTINE": timedelta(hours=4),
}
SIGNOFF_GATE_TIMEOUT_DEFAULT = timedelta(hours=4)  # unknown/missing tier -> most lenient
# Backstop on a repeating final rung (#29): stop re-paging after this many fires of that rung so
# an abandoned study cannot grow workflow history without bound. A history-size guard, NOT policy
# (cadence/audience live in escalation-policy.yaml). Since #57 it also ENDS the gate: the ladder
# running out is a terminal, recorded outcome (GATE_ABANDONED), not a silent hold.
ESCALATION_REPEAT_CAP = 50
# Push-mode skill re-runs (#24): the SDK's push sender POSTs each callback exactly once (no
# retry), so a lost callback times out the wait and we re-run the whole skill — bounded, because
# each re-run starts a fresh (non-idempotent) agent task. Mirrors the unary path, where Temporal
# re-runs the activity; there the default policy is unbounded, here duplicates have a cost.
PUSH_SKILL_ATTEMPTS = 3
# Backstop bound on buffered push results (duplicate/orphaned taskIds an activity retry can
# strand): dicts iterate in insertion order, so evicting the oldest entry is replay-deterministic.
PUSH_RESULT_CAP = 32
# Temporal patch marker for the pre-sign impression block (#26). A workflow's code must replay its
# own history deterministically, so inserting activity calls mid-path is a breaking change for
# every study already past that point. See the call site in run().
PATCH_PRESIGN_IMPRESSION = "presign-impression-v1"
PATCH_PUBLISH_FINDINGS = "publish-findings-v1"
# Temporal patch marker for the terminal read-state publish (#108). Same hazard class as the two
# above, and the worst possible place to hit it: this command sits at the very end of run(), so an
# unguarded insert would fail replay for every study currently parked at the sign-off gate, right
# as it tried to finish. Retire it (-> workflow.deprecate_patch) only once no pre-#108 workflow is
# open.
PATCH_PUBLISH_READ_STATE = "publish-read-state-v1"
# Temporal patch marker for the two best-effort publishes (#202): the findings publish and the
# read-state publish after ARCHIVED now catch an ActivityError and go on, where they used to fail
# the workflow. A history recorded before that, in which one of them failed, ends in a failed
# workflow, so its replay must fail the same way: both catches re-raise unless the history carries
# this marker. One marker for both; patched() answers the same within a run.
PATCH_BEST_EFFORT_PUBLISH = "best-effort-publish-v1"
# Temporal patch marker for the escalation-policy dead-letter write (#54). Same hazard as the
# presign marker: this inserts a new activity command into the sign-off-gate fallback branch, a
# path that studies parked at the gate have ALREADY walked. Without the guard, replaying such a
# study's history against this code finds a command that was not there when it ran and fails with
# NondeterminismError -- wedged mid-gate. Worse, the fallback fires precisely when the policy is
# broken, so deploying this fix could wedge many parked studies at once. patched() makes an OLD
# history skip the write (it never happened for that study) while every NEW study records it.
# Retire the marker (-> workflow.deprecate_patch) only once no pre-#54 workflow is open.
PATCH_POLICY_DEAD_LETTER = "policy-dead-letter-v1"
# The critical-results ack loop (#52). CritCom OPENS the ack clock and reports its deadline; it has
# no self-firing timer, so if the orchestrator does not watch the clock, nobody does -- a Cat1
# finding gets a 60-minute deadline that no one is waiting on. The orchestrator owns the durable
# wait (Temporal timers survive restarts), re-checks the Task at the deadline, and escalates an
# unacknowledged critical result to on-call.
#
# Bounded, deliberately. Each escalation opens a FRESH loop on a new person, so an uncapped chase
# would page forever and grow history without bound; after the cap the study archives with
# ackStatus recorded rather than hanging. #57 made the sign-off gate follow this same shape --
# bounded chase, honest recorded terminal state -- so it is now the house pattern, not the
# exception. ACK_GRACE absorbs clock skew between us and the ledger: without it, waking exactly ON
# the deadline can find the Task not-yet-overdue and spin.
#
# Guarded by a patch marker like the other two. The loop appends its commands at the very end of the
# path, so an OPEN study replays fine without it -- but a CLOSED one does not, and closed histories
# ARE replayed: a query against a finished study (and Temporal's own reset) replays its history, and
# there the recorded next event after comms.dispatch is WorkflowExecutionCompleted while this code
# now schedules comms.checkAck. That is a command/event mismatch on every study we have already
# archived. Retire the marker (-> workflow.deprecate_patch) once no pre-#52 history is queried.
PATCH_ACK_LOOP = "critcom-ack-loop-v1"
# The sign-off override (#57, implementing #56's decision (b)). Marks BOTH halves of the change:
# the gate becomes bounded (it used to end in an unbounded wait for a signal nothing sent), and the
# verify loop stops re-verifying after the gate. Both alter commands on a path that studies parked
# at the gate have already walked, so an in-flight study must keep replaying the OLD shape.
PATCH_SIGNOFF_OVERRIDE = "signoff-override-v1"
# The SAME change, guarded a SECOND time -- because one marker cannot answer both questions.
#
# `workflow.patched()` memoizes per execution, not per call site: whatever the FIRST read of a given
# id returns is what every later read of that id returns, for the life of the execution. The gate and
# the caller need OPPOSITE answers for one population, so they cannot share an id:
#
#   * INSIDE the gate, the marker must read False while replaying a parked study. The pre-#57 gate
#     ended in an UNBOUNDED wait, which records no timer; the bounded #57 wait records one. Replaying
#     an old history down the bounded branch would issue a timer command its history does not have.
#     So a still-replaying study MUST take the old branch. That read is correct as it stands.
#
#   * In the CALLER, the same study needs the NEW answer. By the time its gate unblocks it is live,
#     and nothing past that edge was ever recorded, so breaking out is a safe continuation.
#
# A study parked in the gate's TERMINAL unbounded wait reads the marker on the line just above that
# wait -- a line the resume REPLAYS -- so it memoizes False, and the caller's read then returned the
# memoized False and sent the study back to re-verify the unchanged report: the #56 loop, now with a
# 202 on top. It is the oldest and worst-stranded population, and the one #56 is literally about.
# (A study parked mid-ladder never reaches that line, which is why it was rescued and this was not
# caught -- see test_signoff_override_deploy.py.)
#
# So the caller reads its OWN id. First read for a parked study happens after its gate unblocks
# LIVE -> True -> release. First read for a genuinely old history that RECORDED a re-verify happens
# while still replaying -> False -> re-verify, exactly as recorded.
PATCH_SIGNOFF_GATE_TERMINAL = "signoff-gate-terminal-v1"
# The post-ack follow-up check (#139 step 2, off unless FOLLOWUP_CHECK_HOURS is set). It adds an
# activity, and possibly a child-workflow start, after the ack loop. An ARCHIVED study's history
# ends there, and closed histories are replayed (a query, a reset), so the marker keeps a pre-#139
# history replaying exactly what it recorded. Same hazard and same remedy as PATCH_ACK_LOOP.
PATCH_FOLLOWUP_CHECK = "post-ack-followup-check-v1"
# The follow-up check stops at the Patient/UNRESOLVED placeholder (#195). Before this, a study whose
# patient was never resolved started the check's child workflow, and an archived history of one
# records that start. The marker keeps such a history replaying what it recorded. It is read only
# for that placeholder, so no other study's history gains a marker.
PATCH_FOLLOWUP_UNRESOLVED_PATIENT = "followup-skip-unresolved-patient-v1"
# The follow-up check is not started when the acknowledger answered "already known, no action needed"
# (#139). A worker from before this, given the answer by a newer Communications Agent, ignored it and
# started the check, and an archived history of such a study records that start. The marker keeps it
# replaying what it recorded. It is read only for that answer, so no other history gains a marker.
PATCH_FOLLOWUP_NO_ACTION = "followup-skip-no-action-needed-v1"
# An acknowledgement that lands between the ack loop's comms.checkAck and its comms.escalate (#208).
# Since #199 the escalation then pages nobody and answers `escalated: false`, the same answer as an
# empty on-call directory, so the loop archived an acknowledged result as UNACKNOWLEDGED and its
# follow-up check never started. After `escalated: false` the loop now reads the Task once more.
# That read is a new activity command at the point where a closed history went on to archive, so it
# has its own marker. Retire it (-> workflow.deprecate_patch) once no pre-#208 history is queried.
PATCH_ACK_RECHECK = "ack-recheck-after-unescalated-v1"
# The worklist step states (#158): one publish at each step a reader acts on, so a signed study
# stops reading "to read" until ARCHIVED. Each publish is a new activity command on a path that open
# studies have already walked and closed histories end on, so each is guarded -- and each by its OWN
# marker. `patched()` memoizes per execution, so one shared id would be decided at the first publish
# point a study reaches: a study parked at AWAITING_RADIOLOGIST when this deploys REPLAYS the draft
# point, reads False there, and would then skip every later publish too, although the sign it is
# waiting for happens live. With one id per point, each point is decided where it is reached:
# False while replaying (the command was never recorded), True once live (nothing past the live edge
# was recorded, so the new command is a safe continuation). The escalation re-publish in the ack
# loop shares the ack point's id deliberately: it follows that read within the same loop, so it
# gets the same answer. Retire each (-> workflow.deprecate_patch) once no pre-#158 history is open
# or queried.
PATCH_STEP_DRAFT_READY = "step-state-draft-ready-v1"
PATCH_STEP_SIGNED = "step-state-signed-v1"
PATCH_STEP_HELD = "step-state-held-v1"
PATCH_STEP_AWAITING_ACK = "step-state-awaiting-ack-v1"
# An addendum that lands after verification passed (#183). Only the sign-off gate used to read
# `_report_addendum`, so one that arrived during a verify that then passed, during COMMUNICATE or
# during the ack wait (up to a day under Cat2) was held in memory and dropped at ARCHIVED, while the
# RIS poller counted its signal as delivered. Now it is dead-lettered for a human to re-verify,
# found at two points: when the VERIFY loop is done, and just before the workflow returns. Each
# dead letter is a new activity command on a path open studies have walked and closed histories
# end on, so each point has its OWN marker, for the reason the #158 step markers do: `patched()`
# memoizes per execution, and a study parked in the ack wait when this deploys replays the first
# point (False, never recorded) but reaches the second live (True). The second point also catches
# what the first one skipped while replaying. Retire both (-> workflow.deprecate_patch) once no
# pre-#183 history is open or queried.
PATCH_ADDENDUM_AFTER_VERIFY = "addendum-after-verify-v1"
PATCH_ADDENDUM_BEFORE_ARCHIVE = "addendum-before-archive-v1"
# The ack wait wakes when the ack page reports an acknowledgement (#182). It used to sleep to the
# deadline and ask the ledger only then, so an acknowledged Cat2 result read "ack due" on the
# worklist for the rest of the day and turned red at the deadline. Waking early on the signal only
# matters once one arrives, but a history that recorded a critical_result_acknowledged signal while
# this code was not deployed slept through it, and replaying it with the wake would cancel a timer
# the history saw fire. Read once, when the wait starts: a study already waiting when this deploys
# replays that point (False) and keeps sleeping to the deadline, as it would have. Retire it
# (-> workflow.deprecate_patch) once no pre-#182 history is open or queried.
PATCH_ACK_WAKE = "ack-wake-on-acknowledged-v1"
# An addendum that lands during IMPRESSION or during a verify that passes is adopted and re-verified
# before the dispatch (#211 step 1), the way the sign-off gate adopts one, instead of going to the
# #183 dead letter. Nothing has gone out yet, so the dispatch simply carries the corrected report.
# Read only when an addendum is pending as a verify ends, which is exactly where a history recorded
# without it scheduled the #183 dead letter: replaying such a history reads False there and writes
# the dead letter it recorded. Retire it (-> workflow.deprecate_patch) once no pre-#211 history is
# open or queried.
PATCH_ADDENDUM_REVERIFY = "addendum-reverify-before-communicate-v1"
# A study that arrived without its order, because the RIS was down or the order was entered after the
# images, asks for it again at two points: while it waits for its read, and once its report is
# signed. Both are new activity commands on a path open studies have walked, so each has its OWN
# marker, for the reason the #158 step markers do: a study parked at the wait when this deploys
# replays the first point (False) and reaches the second live (True). They are read only for a study
# without its order, so no other history gains a marker. Retire both (-> workflow.deprecate_patch)
# once no earlier history is open or queried.
PATCH_LATE_ORDER = "late-order-v1"
PATCH_LATE_ORDER_AT_SIGN = "late-order-at-sign-v1"
# Where an addendum was found, as recorded in the workflow result and the dead letter (#183).
ADDENDUM_AT_GATE = "signoff-gate"                 # the gate adopted it and verify re-ran on it
ADDENDUM_BEFORE_COMMUNICATE = "before-communicate"
ADDENDUM_AFTER_COMMUNICATE = "after-communicate"
FOLLOWUP_WORKFLOW_SUFFIX = "-followup"
# How a sign-off gate ended. ACKNOWLEDGED: a radiologist released it (via the #57 override endpoint,
# or -- at M2 -- the addendum flow). ABANDONED: the ladder ran out with nobody acknowledging; the
# study is released anyway, with the FAIL and the non-acknowledgement both recorded.
GATE_ACKNOWLEDGED = "ACKNOWLEDGED"
GATE_ABANDONED = "ABANDONED"
ACK_ESCALATION_CAP = 3
ACK_GRACE = timedelta(minutes=1)
# Acknowledgement signals held at once (#182). One per Task the loop has watched is enough; the cap
# only bounds what a misbehaving sender could make the workflow keep.
ACK_SIGNAL_CAP = 16
# Total loop iterations, counting re-checks that found the Task not yet overdue. A backstop against
# a ledger whose clock is far behind ours: without it, "not overdue -> wait again" could spin.
ACK_LOOP_CAP = 2 * ACK_ESCALATION_CAP + 2
# Shared activity-retry config (#29): the non-idempotent activities -- starting a push skill and
# firing an escalation page each mint a fresh side effect on every attempt -- and the policy loader
# (a deterministic failure that a retry won't fix) share ONE bounded policy instead of an ad-hoc
# RetryPolicy(maximum_attempts=3) repeated per call site. The idempotent read-through calls (_call
# agent skills, publish_priority) deliberately keep Temporal's default UNBOUNDED retry, so a
# transient outage self-heals rather than failing a study that cannot proceed without the result.
BOUNDED_ACTIVITY_RETRY = RetryPolicy(maximum_attempts=3)

# The pre-sign RIS write's policy additionally declares the transport guard's refusal
# non-retryable: InsecureWriteTransportError (#30 / !57) is a CONFIG error -- plaintext http to a
# non-loopback fhir2 without the explicit opt-in -- and retrying re-asks a question with a fixed
# answer, three times, before the skip that was always going to be the outcome. The exception was
# NAMED for exactly this wiring (see its docstring in radagent_common.fhir_client); Temporal
# matches application errors against these strings by exception class name. Transient faults
# (fhir2 down, timeouts) keep their bounded retries.
PRESIGN_WRITE_RETRY = RetryPolicy(
    maximum_attempts=PRESIGN_WRITE_ATTEMPTS,
    non_retryable_error_types=["InsecureWriteTransportError"])

# The two calls that follow the acknowledgement clock of a critical result. By default the wait
# between two attempts doubles up to 100 seconds, so after an outage of the communications agent the
# check, and the escalation behind it, could run that much later than they had to. The cap bounds
# the delay to the outage itself. Attempts stay unlimited, as for every _call. Trying more often is
# safe for these two: a check only reads, except the last one of a loop (failIfOverdue), and a repeat
# of that one writes nothing again, and an escalation that runs twice pages once (#199).
# comms.dispatch has no such guard, so it keeps the default. A replay does not compare retry
# policies, so this needs no patch marker.
ACK_CLOCK_RETRY = RetryPolicy(maximum_interval=timedelta(seconds=10))
SKILL_RETRY = {"comms.checkAck": ACK_CLOCK_RETRY, "comms.escalate": ACK_CLOCK_RETRY}


def signoff_timeout_for(tier: str | None) -> timedelta:
    """Tier-dependent sign-off gate timeout (#23). Unknown/missing tier -> the lenient default."""
    return SIGNOFF_GATE_TIMEOUTS.get(tier or "", SIGNOFF_GATE_TIMEOUT_DEFAULT)


def _page_went_out(answer: Optional[dict]) -> bool:
    """Whether a `comms.dispatch` answer says the page reached a channel. A call that worked is not by
    itself a page somebody got: the agent answers SKIPPED while no channel is connected (#227)."""
    return (answer or {}).get("dispatchStatus") in ("SENT", "PARTIAL")


@workflow.defn
class StudyWorkflow:
    def __init__(self) -> None:
        self._state: State = State.RECEIVED
        self._report_event: Optional[dict] = None
        self._signoff_ack: Optional[dict] = None
        # A CORRECTED report from the RIS addendum flow (#56 (a) / #66). Set by the report_addended
        # signal while the study is parked at the sign-off gate; the gate wakes on it and the VERIFY
        # loop adopts it and re-verifies. Distinct from _signoff_ack, which WAIVES an unchanged
        # report (the #57 override); this REPLACES the report so a genuinely corrected one can PASS.
        self._report_addendum: Optional[dict] = None
        # How the sign-off gate ended, and who released it (#57). Stays empty for a study that
        # passed verification (the gate never opened) -- and ALSO for one released by an addendum
        # whose re-verify passed (#66): the addendum branch re-enters the loop without recording an
        # ack. That addendum is in _addenda instead.
        self._signoff: dict = {}
        # Every addendum this study received and what became of it (#183): re-verified at the gate,
        # or dead-lettered because it came after verification passed. Ids only, never report text.
        self._addenda: list[dict] = []
        self._dispatches = 0   # results handed to the Communications Agent in this run (#232)
        # Derived results (pass-forward; see WorkflowState in state.py).
        self._triage: Optional[dict] = None
        self._ehr: Optional[dict] = None
        self._ai: Optional[dict] = None
        self._impression: Optional[dict] = None
        self._verification: Optional[dict] = None
        # Ack Tasks the ack page reported acknowledged and the ack wait has not woken on yet (#182),
        # and those it has: each Task wakes the wait at most once.
        self._acks_reported: set[str] = set()
        self._acks_woken: set[str] = set()
        # Push-notification results, keyed by A2A taskId (#24). Filled by the skill_completed
        # signal (ingress relays the agent's callback); consumed by _call_push.
        self._skill_results: dict[str, dict] = {}
        self._study_uid: Optional[str] = None
        self._study_context: Optional[dict] = None
        # Chronological lifecycle events for the #160 study timeline (in-memory, deterministic).
        self._timeline: list[dict[str, Any]] = []

    def _record_timeline(
        self,
        event: str,
        state: State,
        at: str | None = None,
        **extra: Any,
    ) -> None:
        entry: dict[str, Any] = {
            "event": event,
            "state": state.value,
            "at": at or workflow.now().isoformat(),
        }
        for key, value in extra.items():
            if value is not None:
                entry[key] = value
        self._timeline.append(entry)

    # ---- helpers -----------------------------------------------------------------
    async def _call(self, agent: str, skill_id: str, payload: dict) -> dict:
        # Idempotent read-through -> Temporal's default unbounded retry (see BOUNDED_ACTIVITY_RETRY).
        return await workflow.execute_activity(
            ACT_CALL_AGENT,
            args=[agent, skill_id, payload],
            start_to_close_timeout=SKILL_TIMEOUT,
            retry_policy=SKILL_RETRY.get(skill_id),
        )

    async def _call_push(self, agent: str, skill_id: str, payload: dict) -> dict:
        """Push-notification variant of _call (#24): start the skill, release the activity slot,
        then durably wait for the agent's callback (relayed as a skill_completed signal).

        Every v1 invocation stays on the unary _call — the stubs answer instantly, so there is
        nothing to wait for. This path exists for M3's long-running tools: switching a skill to
        push mode is a one-word change (_call -> _call_push) with the same payload and result
        shape. Failure semantics differ from unary on purpose: the push sender POSTs each
        callback at most once, so a lost/failed callback re-runs the whole skill (fresh agent
        task, duplicate side effects) — bounded at PUSH_SKILL_ATTEMPTS, then the workflow fails
        with ApplicationError (a Temporal failure exception; anything else would fail only the
        workflow TASK and hot-retry forever, wedging the study).
        """
        attempted: list[str] = []
        try:
            for _ in range(PUSH_SKILL_ATTEMPTS):
                task_id = await workflow.execute_activity(
                    ACT_START_AGENT,
                    args=[agent, skill_id, payload, workflow.info().workflow_id],
                    start_to_close_timeout=PRE_READ_TIMEOUT,  # only the ACK is awaited here
                    retry_policy=BOUNDED_ACTIVITY_RETRY,  # non-idempotent: a retry can mint a dup task
                )
                attempted.append(task_id)
                try:
                    await workflow.wait_condition(
                        lambda tid=task_id: tid in self._skill_results, timeout=SKILL_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    continue  # callback lost (sender never retries a POST) -> re-run the skill
                if not self._skill_results[task_id].get("__failed__"):
                    return self._skill_results[task_id]
            raise ApplicationError(
                f"push skill {skill_id!r} on agent {agent!r} did not succeed in "
                f"{PUSH_SKILL_ATTEMPTS} attempts (tasks: {attempted})",
                type="PushSkillError",
            )
        finally:
            # Reclaim every buffered outcome this call produced (late duplicates for these ids
            # are dropped by the first-write-wins handler until the pop, then re-buffered but
            # capped by PUSH_RESULT_CAP).
            for tid in attempted:
                self._skill_results.pop(tid, None)

    def _base_payload(self, ctx: dict, **derived: Any) -> dict:
        """Skill input = StudyContext + the derived slice this skill depends on."""
        return {"studyContext": ctx, **derived}

    # ---- pre-sign impression assist (#26) -------------------------------------------
    def _has_complete_finding(self) -> bool:
        """Did any Interpretation tool actually produce a real result for this study?

        The v1 registry returns every finding as STUBBED with an empty label -- no tool has run.
        The impression then has nothing to work from and falls through to its constant fallback
        ("No acute findings identified. Clinical correlation recommended."), so writing that draft
        would put a fixed NEGATIVE impression, authored by nobody, into every patient's chart ahead
        of the read. That is the automation bias the post-sign rule existed to prevent.

        So the write is gated on the pre-sign draft actually knowing something: at least one
        COMPLETE finding. Inert until the real tools land in M3, live automatically after.
        A hard condition of the amended locked decision (CLAUDE.md, #26).
        """
        findings = (self._ai or {}).get("findings") or []
        return any(f.get("status") == "COMPLETE" for f in findings)

    async def _presign_impression(self, ctx: dict) -> None:
        """Offer an aiFindings-only draft into the RIS while the radiologist is still reading.

        Both calls are advisory: bounded retries (BOUNDED_ACTIVITY_RETRY), then skip on failure,
        so a down impression-generation agent or a failed fhir2 write never strands the human
        read that follows -- the v1 post-sign safety-net covers the study regardless.
        """
        if not self._has_complete_finding():
            workflow.logger.info(
                "no COMPLETE aiFinding for %s; skipping the pre-sign draft (nothing to offer)",
                ctx["workflowId"],
            )
            return

        try:
            impression = await workflow.execute_activity(
                ACT_CALL_AGENT,
                args=["impression-generation", "impression.generate",
                      self._base_payload(ctx, ehrContext=self._ehr, aiFindings=self._ai)],
                start_to_close_timeout=SKILL_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning(
                "pre-sign impression.generate failed for %s; skipping draft", ctx["workflowId"]
            )
            return

        service_request_ref = (ctx.get("order") or {}).get("fhirServiceRequestId")
        if not service_request_ref:
            return  # nowhere in the RIS to attach the draft yet

        draft = [impression["impressionText"]]
        if impression.get("sections"):
            draft.append(impression["sections"])  # the report around it (#168)

        try:
            await workflow.execute_activity(
                ACT_WRITE_PRESIGN_IMPRESSION,
                args=[service_request_ref, ctx["patient"]["fhirPatientId"], *draft],
                start_to_close_timeout=SKILL_TIMEOUT,
                retry_policy=PRESIGN_WRITE_RETRY,  # guard refusal = config error, fail FAST (#30)
            )
        except ActivityError:
            workflow.logger.warning(
                "pre-sign RIS write failed for %s; draft not offered", ctx["workflowId"]
            )
            return

        # #158: the worklist can say a draft is waiting. Only after the write succeeded, and NOT as
        # a readState: the study is still unread, so it must keep its place in the to-read block.
        if workflow.patched(PATCH_STEP_DRAFT_READY):
            await self._publish_step(ctx, STEP_AI_DRAFT_READY)

    # ---- a study that arrived without its order ----------------------------------------
    @staticmethod
    def _accession_without_order(ctx: dict) -> Optional[str]:
        """The accession number to find the order by, for a study that has no order yet."""
        if (ctx.get("patient") or {}).get("fhirPatientId") != UNRESOLVED_PATIENT:
            return None
        return ctx["study"].get("accessionNumber")

    async def _find_order_while_waiting(self, ctx: dict, accession: str) -> None:
        """Ask the RIS for the order until it answers, while the study waits for its read.

        The attempts are unlimited (Temporal's default), because an outage ends when it ends. A
        report signed meanwhile ends the wait, and run() then asks once more."""
        lookup = workflow.start_activity(
            ACT_FIND_ORDER,
            args=[ctx["workflowId"], accession],
            start_to_close_timeout=PRE_READ_TIMEOUT,
        )
        await workflow.wait_condition(lambda: lookup.done() or self._report_event is not None)
        if not lookup.done():
            lookup.cancel()
            return
        await self._pre_read_with_order(ctx, await lookup)

    async def _find_order_at_sign(self, ctx: dict, accession: str) -> None:
        """Ask once more for an order the study still lacks when its report is signed. The RIS has
        the report, so by now it has the order. Bounded: without an answer the study goes on without
        its order, and a critical result goes to the on-call provider."""
        try:
            found = await workflow.execute_activity(
                ACT_FIND_ORDER,
                args=[ctx["workflowId"], accession],
                start_to_close_timeout=PRE_READ_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("no order found for %s; going on without it", ctx["workflowId"])
            return
        await self._pre_read_with_order(ctx, found)

    async def _pre_read_with_order(self, ctx: dict, found: Optional[dict]) -> None:
        """Adopt the order and run the pre-read steps a second time with it: the priority on the
        worklist, the chart context, the AI tools (some also read the order's reason), and the draft,
        unless the report is already signed. All of it is advisory: retries are bounded, and the
        first result stands where a step fails, so this never holds up the read."""
        if not found:
            return  # the RIS answered: it has no order with this accession number
        ctx["patient"], ctx["order"] = found["patient"], found["order"]
        self._triage, self._ehr, self._ai = await asyncio.gather(
            self._call_again("worklist-triage", "triage.score", ctx, self._triage),
            self._call_again("ehr-assistant", "ehr.assembleContext", ctx, self._ehr),
            self._call_again("interpretation-assistant", "interpretation.runTools", ctx, self._ai),
        )
        for publish, result in ((ACT_PUBLISH_PRIORITY, self._triage),
                                (ACT_PUBLISH_FINDINGS, self._ai)):
            try:
                await workflow.execute_activity(
                    publish,
                    args=[ctx["workflowId"], ctx["study"]["studyInstanceUID"], result or {}],
                    start_to_close_timeout=PRE_READ_TIMEOUT,
                    retry_policy=BOUNDED_ACTIVITY_RETRY,
                )
            except ActivityError:
                workflow.logger.warning("%s failed for %s", publish, ctx["workflowId"])
        if self._report_event is None:
            await self._presign_impression(ctx)

    async def _call_again(self, agent: str, skill_id: str, ctx: dict,
                          first: Optional[dict]) -> Optional[dict]:
        """One pre-read skill, called again now that the order is known. `first` is its answer from
        the first time, which stands when the agent cannot be reached."""
        try:
            return await workflow.execute_activity(
                ACT_CALL_AGENT,
                args=[agent, skill_id, self._base_payload(ctx)],
                start_to_close_timeout=SKILL_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("%s failed the second time for %s; keeping its first answer",
                                    skill_id, ctx["workflowId"])
            return first

    # ---- worklist step states (#158) -------------------------------------------------
    async def _publish_step(self, ctx: dict, step: str, *, rule_ids: Optional[list] = None,
                            deadline: Optional[str] = None,
                            ack_task_id: Optional[str] = None) -> None:
        """Tell the worklist which step the study is at (#158). Advisory, like every worklist
        publish: bounded retry, and an ActivityError is logged and dropped, so a worklist outage
        costs visibility and never the read. The step travels in `state` with readState left out:
        an older worklist-api requires readState and rejects the push (no retry, nothing stored),
        rather than reading any non-empty readState as "read" and sinking an unread study.

        `ack_task_id` (AWAITING_ACK only, #182) is the ledger Task the clock is on. The worklist keeps
        it so that the ack page, which only knows the Task, can tell the ingress whose ack wait to
        wake. Only an activity's arguments change, which a replay does not compare."""
        args = [ctx["workflowId"], ctx["study"]["studyInstanceUID"], None,
                workflow.now().isoformat(), step, rule_ids, deadline]
        if ack_task_id is not None:
            args.append(ack_task_id)
        try:
            await workflow.execute_activity(
                ACT_PUBLISH_STATE,
                args=args,
                start_to_close_timeout=PRE_READ_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("worklist step %s not published for %s", step, ctx["workflowId"])

    def _holding_rule_ids(self) -> list:
        """The rules that put the study in the sign-off gate: ids only, never message/location
        (a message can quote the report), and only the severities that hold (WARN, FAIL)."""
        return [
            i["ruleId"] for i in ((self._verification or {}).get("issues") or [])
            if isinstance(i, dict) and i.get("ruleId") and i.get("severity") in ("WARN", "FAIL")
        ]

    # ---- sign-off gate (#29) -------------------------------------------------------
    def _gate_released(self) -> bool:
        """The gate is released by EITHER a radiologist acknowledgement (#57 override, waives an
        unchanged report) OR an addendum (#56 (a) / #66, a corrected report to re-verify). The
        caller in run() reads self._report_addendum to tell which happened. For a replaying/parked
        study self._report_addendum is always None (no pre-#66 history carries the report_addended
        signal), so this reduces to the pre-existing ack condition and replay is unaffected."""
        return self._signoff_ack is not None or self._report_addendum is not None

    async def _ack_or_timeout(self, timeout: timedelta | None) -> bool:
        """True iff the gate was released -- an ack or an addendum arrived (already, or within
        `timeout`; None = wait). See _gate_released."""
        if timeout is not None and timeout <= timedelta(0):
            return self._gate_released()
        try:
            await workflow.wait_condition(self._gate_released, timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def _acknowledged_within(self, task_id: str, timeout: timedelta) -> bool:
        """True once the ack page reported `task_id` acknowledged, within `timeout` (#182). Each Task
        wakes this at most once, so a report the ledger does not bear out cannot keep the loop
        checking."""
        try:
            await workflow.wait_condition(lambda: task_id in self._acks_reported, timeout=timeout)
        except asyncio.TimeoutError:
            return False
        self._acks_reported.discard(task_id)
        self._acks_woken.add(task_id)
        return True

    async def _page(self, wf_id: str, reason: str, rung: Optional[dict]) -> bool:
        """Fire one escalation dispatch (escalate_activity -> comms.dispatch), best-effort. True when
        the page went out (#227).

        Bounded retries cover a transient comms blip, but a persistent outage must NOT strand
        the durable gate -- we log and let the ladder keep climbing (or the gate keep holding),
        so the next rung still fires on time.
        """
        try:
            answer = await workflow.execute_activity(
                ACT_ESCALATE,
                args=[wf_id, reason, rung],
                start_to_close_timeout=SKILL_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning(
                "escalation paging failed for %s (rung level=%s); gate continues",
                wf_id, (rung or {}).get("level"),
            )
            return False
        if not _page_went_out(answer):
            workflow.logger.warning("no page went out for %s (rung level=%s); gate continues",
                                    wf_id, (rung or {}).get("level"))
            return False
        return True

    async def _record_policy_failure(self, wf_id: str, tier: str | None) -> None:
        """Make a collapsed escalation ladder operator-visible (#54) -- best-effort, never fatal.

        The soft fallback below is deliberate (a broken policy must degrade, not wedge the gate),
        but degraded-AND-silent is the real hazard: the ladder shrinks to one flat page and nothing
        says so. This records a dead letter next to the poller's on /admin/dead-letters.

        Swallowed on failure on purpose: the alert is observability, and the study still has to be
        escalated and read. If we cannot even write the alert, the warning log above stands and the
        gate proceeds -- an unwritable store must never cost a radiologist their page.
        """
        try:
            await workflow.execute_activity(
                ACT_RECORD_POLICY_FAILURE,
                args=[wf_id, tier, "escalation policy could not be loaded",
                      BOUNDED_ACTIVITY_RETRY.maximum_attempts],
                start_to_close_timeout=PRE_READ_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning(
                "could not record the escalation-policy dead letter for %s; "
                "the gate still falls back and pages", wf_id
            )

    # ---- addenda after verification (#183) ---------------------------------------------
    @staticmethod
    def _addendum_ref(event: dict, window: str, outcome: str) -> dict:
        """What the result keeps of an addendum: the lean signal record's ids, never its text."""
        return {
            "diagnosticReportId": event.get("diagnosticReportId"),
            "status": event.get("status"),
            "lastUpdatedCursor": event.get("lastUpdatedCursor"),
            "window": window,
            "outcome": outcome,
        }

    async def _adopt_addendum(self, ctx: dict, window: str) -> None:
        """Make the pending addendum the report, and re-structure the impression from it so the
        verify that follows sees a consistent pair (#66, #211). The caller re-enters the VERIFY loop.
        Taken off `_report_addendum` first, so one that lands during the impression call is still
        pending when that verify ends.

        Deliberate: a sign-off override still pending here acknowledged an OLDER report, so it is
        dropped -- the corrected report re-verifies on its own merits and, if it FAILs, parks for a
        fresh decision about the report as it now reads. Done here and not at the gate alone, so an
        override that landed after the gate adopted one addendum cannot release a later one that
        came in after a PASS and then FAILed (#211, review of !299). State only, no command."""
        self._record_timeline(
            "addendum_adopted",
            self._state,
            mechanism="addendum",
        )
        self._signoff_ack = None
        self._report_event, self._report_addendum = self._report_addendum, None
        # #183: on the record. No command, so no marker: the result is not replayed.
        self._addenda.append(self._addendum_ref(self._report_event, window, "re-verified"))
        self._impression = await self._call(
            "impression-generation",
            "impression.generate",
            self._base_payload(
                ctx,
                report=self._report_event,
                ehrContext=self._ehr,
                aiFindings=self._ai,
            ),
        )

    async def _dead_letter_addendum(self, wf_id: str, window: str) -> None:
        """Hand the pending addendum to a human (#183). Before the dispatch it is re-verified instead
        since #211 (`_adopt_addendum`), so this runs for one that lands after the dispatch, and for
        a history recorded before PATCH_ADDENDUM_REVERIFY.

        Taken off `_report_addendum` before the activity runs, so one that lands while it runs is
        still pending afterwards and the caller's loop finds it. Best-effort like the other
        workflow dead letters: an unwritable store must not strand the study, and the result still
        says the write failed.
        """
        event, self._report_addendum = self._report_addendum or {}, None
        outcome = "dead-lettered"
        try:
            await workflow.execute_activity(
                ACT_RECORD_UNVERIFIED_ADDENDUM,
                args=[wf_id, event, window],
                start_to_close_timeout=PRE_READ_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            outcome = "dead-letter-failed"
            workflow.logger.error(
                "could not dead-letter addendum %s for %s (%s); it is in the workflow result only",
                event.get("diagnosticReportId"), wf_id, window,
            )
        self._addenda.append(self._addendum_ref(event, window, outcome))

    # ---- the critical-results ack loop (#52) -----------------------------------------
    @staticmethod
    def _deadline(iso: str) -> Optional[datetime]:
        """Parse an agent-reported ISO deadline. Pure -- no I/O, no wall-clock read -- so it is safe
        inside the workflow sandbox (golden rule 5). A naive timestamp is read as UTC rather than
        raising when compared against workflow.now(), which is always tz-aware."""
        try:
            dt = datetime.fromisoformat(iso)
        except (TypeError, ValueError):
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    async def _await_ack(self, ctx: dict, comms: dict) -> dict:
        """Watch the ack clock CritCom opened, and escalate a critical result nobody acknowledges.

        The agent records that we told someone and by when they must answer -- and then stops. It
        has NO self-firing timer, so without this loop a Cat1 finding carries a 60-minute deadline
        that nothing is waiting on: the Task sits `requested` in the ledger forever and the on-call
        provider is never told. The orchestrator owns the durable wait; Temporal timers survive a
        worker restart, which is the whole reason the clock lives here and not in the agent.

        Always returns, and the study always archives. An unacknowledged result is recorded as such
        (`ackStatus: UNACKNOWLEDGED`) rather than hanging the workflow -- a stranded study helps
        nobody, and the escalation itself has already paged a human.
        """
        task_id = comms.get("taskId")
        deadline = self._deadline(comms.get("deadline") or "")
        if not task_id or deadline is None:
            # No clock was opened: a routine result, a SKIPPED dispatch, or a sign-off-ladder rung
            # (#29's gate, which deliberately opens no ack loop -- see the agent's two-gates note).
            return {}

        # #158: a critical result is out and the clock is running; the worklist shows the time left.
        publish_ack = workflow.patched(PATCH_STEP_AWAITING_ACK)
        if publish_ack:
            await self._publish_step(ctx, STEP_AWAITING_ACK, deadline=deadline.isoformat(),
                                     ack_task_id=task_id)
        # #182: wake when the ack page reports the acknowledgement. See PATCH_ACK_WAKE.
        wake_on_ack = workflow.patched(PATCH_ACK_WAKE)

        escalations = 0
        for _ in range(ACK_LOOP_CAP):
            wait = deadline + ACK_GRACE - workflow.now()
            if wait > timedelta(0):
                if not wake_on_ack:
                    await workflow.sleep(wait)
                elif await self._acknowledged_within(task_id, wait):
                    # The ledger stays the source of truth: the signal only says when to ask it.
                    state = await self._call(
                        "communications", "comms.checkAck", self._base_payload(ctx, taskId=task_id))
                    if state.get("ackStatus") == "COMPLETED":
                        return self._acknowledged(state, task_id, escalations)
                    # Not borne out (a late ack on a Task the escalation already FAILED reads
                    # FAILED, #128): wait out the rest of the window as before.
                    rest = deadline + ACK_GRACE - workflow.now()
                    if rest > timedelta(0):
                        await workflow.sleep(rest)

            # After the last escalation nobody is paged any more, so a deadline missed now is recorded
            # on the Task by this check. An agent from before the flag ignores it and only reads. Only
            # an activity's arguments change, which a replay does not compare.
            last = {"failIfOverdue": True} if escalations >= ACK_ESCALATION_CAP else {}
            state = await self._call(
                "communications", "comms.checkAck", self._base_payload(ctx, taskId=task_id, **last))
            if state.get("ackStatus") == "COMPLETED":
                return self._acknowledged(state, task_id, escalations)

            if not state.get("overdue"):
                # Not actually late: the ledger's clock trails ours, or the deadline moved. Re-read
                # it and wait again -- escalating a result that is not overdue pages a human early
                # and, worse, teaches them the pages are noise. Floor the next check at one grace
                # period from now: a ledger that keeps reporting the SAME stale deadline would
                # otherwise make every wait non-positive and burn the loop cap in a sleepless spin.
                moved = self._deadline(state.get("deadline") or "")
                floor = workflow.now() + ACK_GRACE
                deadline = max(moved, floor) if moved is not None else floor
                continue

            if escalations >= ACK_ESCALATION_CAP:
                break

            esc = await self._call(
                "communications", "comms.escalate", self._base_payload(ctx, taskId=task_id))
            escalations += 1
            if not esc.get("escalated") and workflow.patched(PATCH_ACK_RECHECK):
                # #208: also the answer when the Task was acknowledged after the check above, and
                # the escalation left it alone. Ask the ledger, not the free-text `reason`.
                state = await self._call(
                    "communications", "comms.checkAck", self._base_payload(ctx, taskId=task_id))
                if state.get("ackStatus") == "COMPLETED":
                    # That escalation paged nobody, so it is not counted.
                    return self._acknowledged(state, task_id, escalations - 1)
            if not esc.get("escalated"):
                # Nobody left to tell -- an empty on-call directory. The agent said so honestly
                # instead of reporting a page it never sent; do not spin on it.
                workflow.logger.error(
                    "critical result on %s is unacknowledged AND unescalatable (%s); archiving",
                    ctx["workflowId"], esc.get("reason") or "no on-call provider",
                )
                return {"ackStatus": "UNACKNOWLEDGED", "taskId": task_id,
                        "escalations": escalations,
                        "reason": esc.get("reason") or "nobody to escalate to"}

            new_task = esc.get("newTaskId")
            new_deadline = self._deadline(esc.get("newDeadline") or "")
            if not new_task or new_deadline is None:
                break  # escalated, but no new loop to watch: nothing further we can do here
            task_id, deadline = new_task, new_deadline
            if publish_ack:  # #158: a new person, a new clock -- the time left changes with it
                await self._publish_step(ctx, STEP_AWAITING_ACK, deadline=deadline.isoformat(),
                                         ack_task_id=task_id)

        workflow.logger.error(
            "critical result on %s never acknowledged after %d escalation(s); archiving unacked",
            ctx["workflowId"], escalations,
        )
        return {"ackStatus": "UNACKNOWLEDGED", "taskId": task_id, "escalations": escalations}

    @staticmethod
    def _acknowledged(state: dict, task_id: str, escalations: int) -> dict:
        """How the ack loop ends for an acknowledged result: with what the acknowledger answered
        on the ack page (#139), when there is an answer."""
        answer = state.get("disposition")
        return {"ackStatus": "COMPLETED", "taskId": task_id, "escalations": escalations,
                **({"disposition": answer} if answer else {})}

    async def _start_follow_up_check(self, ctx: dict, communicated_at: datetime,
                                     answer: Optional[str]) -> dict:
        """Schedule the post-ack follow-up check (#139 step 2) if it is switched on. Best-effort:
        a settings or start failure is logged and the study archives exactly as before."""
        wf_id = ctx["workflowId"]
        try:
            policy = await workflow.execute_activity(
                ACT_LOAD_FOLLOWUP_POLICY,
                start_to_close_timeout=PRE_READ_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("follow-up check settings unavailable for %s; not checking", wf_id)
            return {}
        if not policy.get("windowHours"):
            return {}  # off: the default
        if answer == NO_ACTION_NEEDED and workflow.patched(PATCH_FOLLOWUP_NO_ACTION):
            # Every other answer still gets the check: it is what the physician says was done, and
            # the check looks for it in the chart.
            return {"status": "SKIPPED", "reason": "acknowledged as already known, no action needed"}
        patient = (ctx.get("patient") or {}).get("fhirPatientId")
        if not patient:
            return {"status": "SKIPPED", "reason": "no patient reference to check"}
        if patient == UNRESOLVED_PATIENT and workflow.patched(PATCH_FOLLOWUP_UNRESOLVED_PATIENT):
            # fhir2 answers a search for the placeholder with no rows, and no rows reads as "nothing
            # was done", so the ordering physician would be reminded about a patient nobody
            # looked up (#195).
            return {"status": "SKIPPED", "reason": "the patient was never resolved"}
        child_id = f"{wf_id}{FOLLOWUP_WORKFLOW_SUFFIX}"
        try:
            await workflow.start_child_workflow(
                FollowUpCheckWorkflow.run,
                {"workflowId": wf_id, "patient": patient,
                 "order": (ctx.get("order") or {}).get("fhirServiceRequestId"),
                 "since": communicated_at.isoformat(), **policy},
                id=child_id,
                # ABANDON: the check must outlive the study it checks on, by design.
                parent_close_policy=workflow.ParentClosePolicy.ABANDON,
            )
        except WorkflowAlreadyStartedError:
            workflow.logger.warning("follow-up check %s already exists; not starting another", child_id)
            return {"status": "NOT_SCHEDULED", "reason": "a check with this id already exists"}
        return {"status": "SCHEDULED", "workflowId": child_id, "windowHours": policy["windowHours"]}

    async def _record_signoff_abandoned(self, wf_id: str, tier: Optional[str], pages: int) -> None:
        """Dead-letter a gate that ran out of ladder with nobody acknowledging (#57).

        Best-effort, like the policy dead letter: if the store is unwritable we still release the
        gate. The alert is observability; stranding the study is the harm we are removing.
        """
        try:
            await workflow.execute_activity(
                ACT_RECORD_SIGNOFF_ABANDONED,
                args=[wf_id, tier, pages],
                start_to_close_timeout=PRE_READ_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning(
                "could not dead-letter the abandoned sign-off gate for %s; releasing anyway", wf_id
            )

    async def _hold_signoff_gate(self, wf_id: str) -> str:
        """Hold AWAITING_SIGNOFF until a radiologist acknowledges -- or a report_addended signal
        lands (#66; the gate waits on _gate_released) -- escalating per the tier ladder (#29).
        Returns how the gate ENDED -- GATE_ACKNOWLEDGED or GATE_ABANDONED. An addendum release also
        reads GATE_ACKNOWLEDGED, which is fine only because the caller's addendum branch `continue`s
        without consuming the outcome; the corrected report re-verifies instead.

        The orchestrator owns the durable escalation clock (the real comms agent has no
        self-firing timer): each rung of escalation-policy.yaml fires as its afterMinutes --
        anchored to gate entry, so a slow/failed page never delays later rungs -- elapses without
        an ack, paging a widening audience. A repeating final rung keeps re-firing at its cadence,
        capped by ESCALATION_REPEAT_CAP.

        #57: the gate is now BOUNDED and always terminal. It used to end its ladder and then
        `await self._ack_or_timeout(None)` -- an unbounded wait for a signal that, until #57, no
        production code path could ever send. A study that failed verification with
        requiresHumanReview therefore paged ESCALATION_REPEAT_CAP times and then waited forever, in
        silence: it never reached COMMUNICATE, so the critical finding that made verification FAIL
        was never dispatched, and it never archived. Now the chase is bounded and the terminal state
        is recorded honestly (the !46 house pattern): the ack releases the gate, and if the ladder
        runs out with nobody acknowledging, the gate is dead-lettered and released as ABANDONED so
        the study proceeds to COMMUNICATE with the FAIL on the record. An unread page helps nobody;
        a study nobody can page about helps less.

        The pre-#57 unbounded hold is kept behind the patch marker for histories that recorded it.

        WHERE the marker is consulted is load-bearing, and the obvious placement is wrong. The whole
        population #56 is about is studies ALREADY PARKED in this gate: their history has no marker,
        and a worker that picks one up REPLAYS it before continuing. `workflow.patched()` is memoized
        per execution and returns False while replaying, so a marker read at gate ENTRY -- which is
        replayed -- pins a parked study to the pre-#57 branch for the rest of its life. The override
        would then release the gate, the study would re-verify, re-FAIL, and re-park: exactly #56,
        with a 202 on top. (Reproduced against real pre-#57 histories; see
        test_signoff_override_deploy.py, which fails on the entry-read.)

        So the marker is read LAZILY, at each point the code actually diverges, and always AFTER an
        await. A study parked on a rung timer has caught up with its history by then and is running
        live, so it reads True and takes the new path -- a safe continuation, because nothing past the
        live edge was ever recorded. A genuinely old, still-replaying history reads False at that same
        point and keeps the shape it recorded.

        That is not the whole story, and the missing half is why the CALLER reads a different marker.
        A study whose ladder is EXHAUSTED is parked one line further on, in the terminal
        `_ack_or_timeout(None)` below -- and it reaches the read ABOVE that wait while still replaying,
        so it reads False. That read is CORRECT and must stay False: the pre-#57 gate ended in an
        unbounded wait, which records no timer, and sending an old history down the bounded branch
        would issue a timer command its history does not have.

        But `patched()` memoizes per execution, so that False then followed the study out of the gate
        and into `run()`, which read the same id and sent it back to re-verify an untouched report --
        re-deriving the same FAIL and re-parking it. The #56 loop, on the studies #56 is about. The
        caller therefore reads PATCH_SIGNOFF_GATE_TERMINAL instead; see the comment on that constant.
        """
        tier = (self._triage or {}).get("priorityTier")
        reason = "sign-off gate timed out awaiting radiologist"
        pages = 0   # the ones that went out, for the record an abandoned gate leaves (#227)
        try:
            ladder: list = await workflow.execute_activity(
                ACT_LOAD_ESCALATION_POLICY,
                args=[tier],
                start_to_close_timeout=PRE_READ_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            ladder = []
        if not ladder:  # unavailable or (defensively) empty -> legacy single-timeout gate
            workflow.logger.warning(
                "escalation policy unavailable for %s; using legacy single-timeout gate", wf_id
            )
            # Guarded so a study parked at the gate before this change replays deterministically
            # (see PATCH_POLICY_DEAD_LETTER). The write is best-effort either way; the guard is
            # about replay safety, not the write's own failure handling.
            if workflow.patched(PATCH_POLICY_DEAD_LETTER):
                await self._record_policy_failure(wf_id, tier)
            # The policy is broken, but the gate still must not be unbounded: page flatly on the
            # tier timeout, up to the same cap, then give up honestly rather than hold forever.
            # The marker is read after the page, not before the wait -- see the docstring: pre-#57
            # recorded exactly one flat page here and then re-verified, and only a still-replaying
            # history may take that branch.
            for _ in range(ESCALATION_REPEAT_CAP):
                if await self._ack_or_timeout(signoff_timeout_for(tier)):
                    return GATE_ACKNOWLEDGED
                pages += await self._page(wf_id, reason, None)
                if not workflow.patched(PATCH_SIGNOFF_OVERRIDE):
                    return GATE_ACKNOWLEDGED  # pre-#57: the caller re-verifies and re-enters
            await self._record_signoff_abandoned(wf_id, tier, pages)
            return GATE_ABANDONED

        entered = workflow.now()
        for rung in ladder:
            target = entered + timedelta(minutes=rung["afterMinutes"])
            if await self._ack_or_timeout(target - workflow.now()):
                return GATE_ACKNOWLEDGED
            pages += await self._page(wf_id, reason, rung)

        last = ladder[-1]
        if last.get("repeat"):
            # Anchor the repeat cadence to gate entry too (like the ladder rungs above), so a slow
            # or failed page never pushes out later re-fires: attempt N is due at the final rung's
            # target plus (N-1) cadences, and a <=0 wait fires immediately to catch back up.
            base = entered + timedelta(minutes=last["afterMinutes"])
            cadence = timedelta(minutes=last["repeatEveryMinutes"])
            for attempt in range(2, ESCALATION_REPEAT_CAP + 1):
                if await self._ack_or_timeout(base + (attempt - 1) * cadence - workflow.now()):
                    return GATE_ACKNOWLEDGED
                pages += await self._page(wf_id, reason, {**last, "attempt": attempt})

        # Read here, not at entry: a study parked in the pre-#57 hold below has caught up with its
        # history by the time it reaches this line, so it reads True and is bounded from now on --
        # which is a safe continuation, since the unbounded wait it was sitting in recorded nothing.
        if not workflow.patched(PATCH_SIGNOFF_OVERRIDE):
            await self._ack_or_timeout(None)   # pre-#57: the unbounded hold, for old histories
            return GATE_ACKNOWLEDGED

        # The final page went out a moment ago. Abandoning in the same instant would make that page
        # unanswerable -- we would wake someone and give up on the study before they could reach for
        # a phone. Bounded does not mean abrupt: give the last audience one more window, the length
        # of the beat they were already being paged on.
        if await self._ack_or_timeout(
            timedelta(minutes=last["repeatEveryMinutes"]) if last.get("repeat")
            else signoff_timeout_for(tier)
        ):
            return GATE_ACKNOWLEDGED

        workflow.logger.error(
            "sign-off gate for %s exhausted its ladder with no acknowledgement (%d page(s) went out); "
            "releasing to COMMUNICATE with the verification FAIL on the record", wf_id, pages,
        )
        await self._record_signoff_abandoned(wf_id, tier, pages)
        return GATE_ABANDONED

    # ---- main run ----------------------------------------------------------------
    @workflow.run
    async def run(self, study_context: dict) -> dict:
        ctx = study_context
        wf_id = ctx["workflowId"]
        study_uid = ctx["study"]["studyInstanceUID"]
        self._study_uid = study_uid
        self._study_context = ctx

        # --- RECEIVED: parallel pre-read fan-out (triage ‖ ehr ‖ ai) --------------
        self._state = State.RECEIVED
        self._record_timeline("received", self._state)
        triage_h = self._call("worklist-triage", "triage.score", self._base_payload(ctx))
        ehr_h = self._call("ehr-assistant", "ehr.assembleContext", self._base_payload(ctx))
        ai_h = self._call("interpretation-assistant", "interpretation.runTools", self._base_payload(ctx))
        self._triage, self._ehr, self._ai = await asyncio.gather(triage_h, ehr_h, ai_h)

        # --- READY_FOR_READ: expose priority to the reading worklist --------------
        self._state = State.READY_FOR_READ
        self._record_timeline("ready_for_read", self._state)
        await workflow.execute_activity(
            ACT_PUBLISH_PRIORITY,
            args=[wf_id, study_uid, self._triage],
            start_to_close_timeout=PRE_READ_TIMEOUT,
        )

        # --- Publish AI findings for client-side CAD evidence rendering (#89) ------
        # Guarded by workflow.patched(): inserting an activity command into a path in-flight
        # studies have already walked would fail replay with NondeterminismError. Same shape
        # as PATCH_PRESIGN_IMPRESSION below. Best-effort -- a failed publish is a visibility
        # loss in OHIF only; the workflow's read path is unaffected.
        if workflow.patched(PATCH_PUBLISH_FINDINGS):
            try:
                await workflow.execute_activity(
                    ACT_PUBLISH_FINDINGS,
                    args=[wf_id, study_uid, self._ai or {}],
                    start_to_close_timeout=PRE_READ_TIMEOUT,
                    # Bounded retry per Saptarshi's !94 review: publish_findings inherits the
                    # never-raises contract from worklist_client.publish_findings, but the workflow
                    # layer's default is UNBOUNDED retry. If a future exception class ever escaped
                    # the never-raises contract, an unbounded retry would wedge the study pre-read.
                    # A bounded 3-attempt policy makes "best-effort" true at the workflow layer too.
                    # (Symmetric follow-up welcome on publish_priority, which shares the trap.)
                    retry_policy=BOUNDED_ACTIVITY_RETRY,
                )
            except ActivityError:
                # #202: the three attempts ran out (timeouts or worker restarts; the activity
                # itself does not raise). That costs the CAD overlay, never the read.
                if not workflow.patched(PATCH_BEST_EFFORT_PUBLISH):
                    raise
                workflow.logger.warning("AI findings not published for %s", wf_id)

        # --- PRESIGN IMPRESSION (#26): offer an aiFindings-only draft ahead of the read -----
        # Guarded by workflow.patched(): this block inserts activity commands into the middle of a
        # path that in-flight studies have ALREADY walked. A study parked at the sign-off gate when
        # the worker redeploys replays its history against the new code, finds commands that were
        # not there when it ran, and fails with NondeterminismError -- wedged, mid-gate, on a study
        # awaiting a radiologist. patched() makes the replay of an OLD history skip the block (it
        # never happened for that study) while every NEW study takes it.
        # Retire the marker (-> workflow.deprecate_patch) only once no pre-#26 workflow is open.
        if workflow.patched(PATCH_PRESIGN_IMPRESSION):
            await self._presign_impression(ctx)

        # --- AWAITING_RADIOLOGIST: block until the RIS report is finalized --------
        self._state = State.AWAITING_RADIOLOGIST
        accession = self._accession_without_order(ctx)
        if accession and workflow.patched(PATCH_LATE_ORDER):
            await self._find_order_while_waiting(ctx, accession)
        await workflow.wait_condition(lambda: self._report_event is not None)
        self._report = self._report_event  # type: ignore[attr-defined]
        self._record_timeline(
            "report_signed",
            self._state,
            at=(self._report_event or {}).get("signedAt"),
        )

        # #158: signed -- the row leaves the to-read block now, not at ARCHIVED (which, behind the
        # ack window, is up to 24 hours later). Read after the wait, so a study parked here when
        # this deploys decides it live, on the sign it was waiting for. See PATCH_STEP_DRAFT_READY.
        if workflow.patched(PATCH_STEP_SIGNED):
            await self._publish_step(ctx, STEP_SIGNED)

        accession = self._accession_without_order(ctx)
        if accession and workflow.patched(PATCH_LATE_ORDER_AT_SIGN):
            await self._find_order_at_sign(ctx, accession)

        # --- IMPRESSION (v1: post-sign safety-net / structuring) ------------------
        self._state = State.IMPRESSION
        self._impression = await self._call(
            "impression-generation",
            "impression.generate",
            self._base_payload(
                ctx,
                report=self._report_event,
                ehrContext=self._ehr,
                aiFindings=self._ai,
            ),
        )

        # --- VERIFY: loop until PASS or a human resolves it -----------------------
        while True:
            self._state = State.VERIFY
            self._verification = await self._call(
                "report-verification",
                "report.verify",
                self._base_payload(
                    ctx,
                    report=self._report_event,
                    impression=self._impression,
                    ehrContext=self._ehr,
                    aiFindings=self._ai,
                ),
            )
            status = self._verification.get("verificationStatus")
            if status == "PASS" or not self._verification.get("requiresHumanReview"):
                # #211: a corrected report came in during IMPRESSION or while this verify ran. The
                # result has not gone out, so verify the report as it now reads and send that one.
                # A FAIL on it goes to the sign-off gate like any other. See PATCH_ADDENDUM_REVERIFY.
                if (self._report_addendum is not None
                        and workflow.patched(PATCH_ADDENDUM_REVERIFY)):
                    await self._adopt_addendum(ctx, ADDENDUM_BEFORE_COMMUNICATE)
                    continue
                break

            # AWAITING_SIGNOFF: hold for the radiologist's acknowledgement, climbing the tier's
            # escalation ladder (#29) while the report sits unresolved.
            self._state = State.AWAITING_SIGNOFF
            self._record_timeline(
                "verification_held",
                self._state,
                ruleIds=self._holding_rule_ids(),
            )
            # #158: held, and on which rules (ids only), so the worklist can say why. Published on
            # every entry: an addendum that re-verifies and FAILs again re-enters with new rules.
            if workflow.patched(PATCH_STEP_HELD):
                await self._publish_step(ctx, STEP_HELD, rule_ids=self._holding_rule_ids())
            outcome = await self._hold_signoff_gate(wf_id)

            # --- ADDENDUM re-verify (#56 (a) / #66) ------------------------------------------
            # A CORRECTED report arrived at the gate (the report_addended signal, from the RIS
            # poller detecting an amended/corrected DiagnosticReport). Unlike the #57 override --
            # which WAIVES an unchanged report -- the addendum REPLACES the report, so re-verifying
            # is now meaningful and can legitimately PASS (or FAIL on the new content). Adopt it,
            # re-structure the impression from the corrected report so verify sees a consistent
            # pair, and re-enter the loop.
            #
            # Runtime-state gated on self._report_addendum, NOT a patch marker: only report_addended
            # sets it, and no pre-#66 history carries that signal, so a replaying/parked study finds
            # it None and never takes this branch -- its recorded command sequence is unchanged. A
            # study parked at the gate when this deploys and then genuinely addended is LIVE past its
            # recorded edge by the time the signal lands, so the new commands are a safe continuation
            # (the same property #57's gate release relies on) -- and that is precisely #56's
            # stranded population finally getting a real path back through verification.
            if self._report_addendum is not None:
                # An override that raced in alongside the addendum acknowledged the OLD report, so
                # _adopt_addendum drops it (see there).
                await self._adopt_addendum(ctx, ADDENDUM_AT_GATE)
                continue  # re-verify against the corrected report

            # #57 (#56 decision (b)): the gate is terminal -- do NOT re-verify. Re-running
            # report.verify on the UNCHANGED report just re-derives the same FAIL and drops the
            # study back into the gate, which is the loop that made this state inescapable. The
            # study proceeds to COMMUNICATE carrying the FAIL *and* the acknowledgement (or the
            # non-acknowledgement) on the record -- the studies this gate stranded are exactly the
            # ones that most need COMMUNICATE to run.
            # (#56 (a) / #66) is now implemented in the ADDENDUM branch above: an amended/corrected
            # report updates self._report_event and re-enters this loop BEFORE we reach this terminal
            # override path, so a genuinely corrected report re-verifies instead of being waived.
            #
            # PATCH_SIGNOFF_GATE_TERMINAL, not PATCH_SIGNOFF_OVERRIDE -- see the comment on the
            # marker. Reading the gate's own id here returns whatever the gate memoized, and a study
            # parked in the gate's terminal unbounded wait memoized False on the way in. It would be
            # sent back to re-verify a report nobody has touched, re-derive the same FAIL, and
            # re-park: the exact loop #56 filed, for the exact studies it filed it about. This read
            # is the first of ITS id, and for a parked study it happens after the gate unblocked --
            # live, so True, so released.
            if workflow.patched(PATCH_SIGNOFF_GATE_TERMINAL):
                self._signoff = {
                    "status": outcome,
                    **(self._signoff_ack or {}),
                }
                if outcome == GATE_ACKNOWLEDGED:
                    ack = self._signoff_ack or {}
                    self._record_timeline(
                        "gate_released",
                        self._state,
                        at=ack.get("acknowledgedAt"),
                        mechanism="override",
                        actor=ack.get("acknowledgedBy"),
                    )
                else:
                    self._record_timeline(
                        "gate_abandoned",
                        self._state,
                    )
                break
            # Pre-#57 histories: fall through and re-verify, as they recorded -- and they reset the
            # ack on their way back round to the gate (the ADDENDUM branch above also resets it, for
            # its own reason: see the comment there). The reset used to sit at gate entry,
            # where it silently ate an override that landed in the moment between ingress accepting
            # it (202) and the gate opening: the radiologist was told the study was released, and it
            # then paged its whole ladder and abandoned. Signals are delivered whenever they arrive;
            # the gate must honour one that beat it to the door.
            self._signoff_ack = None

        # --- #183: an addendum that came in while the verify that passed was running ---------
        # Since #211 the loop above adopts it and re-verifies, so one is only still pending here on
        # a history recorded before PATCH_ADDENDUM_REVERIFY. There the dispatch below carries the
        # report as signed, and the correction goes to a human, as that history recorded.
        if self._report_addendum is not None and workflow.patched(PATCH_ADDENDUM_AFTER_VERIFY):
            await self._dead_letter_addendum(wf_id, ADDENDUM_BEFORE_COMMUNICATE)

        # --- COMMUNICATE: hand off to the existing Communications Agent (A2A) -----
        self._state = State.COMMUNICATE
        # When the result was communicated: the start of the window in which follow-up action is
        # looked for (#139). Workflow time, so a replay reads the same instant.
        communicated_at = workflow.now()
        # The key names this one dispatch (#232). A retry sends it again, and the agent then returns
        # what the first try wrote. The run id and not the workflow id: a closed study can start
        # again under the same workflow id, and its result then has to go out again. The count, so
        # that a second dispatch in one run would be a new one. Only the activity's argument
        # changes, and a replay does not compare those, so there is no patch marker.
        self._dispatches += 1
        comms = await self._call(
            "communications",
            "comms.dispatch",
            self._base_payload(
                ctx,
                dispatchKey=f"{workflow.info().run_id}/{self._dispatches}",
                report=self._report_event,
                impression=self._impression,
                verification=self._verification,
                # Whether a radiologist released the hold or nobody answered it decides who hears
                # about the warning (#230). Left out when the report was never held.
                **({"signoffOutcome": self._signoff["status"]} if self._signoff else {}),
            ),
        )

        # The agent opened an ack clock and reported its deadline; nobody else is watching it.
        # Guarded: see PATCH_ACK_LOOP (a query against an already-archived study replays its
        # history, where the next event after the dispatch is the workflow completing).
        ack: dict = {}
        if workflow.patched(PATCH_ACK_LOOP):
            ack = await self._await_ack(ctx, comms)

        self._state = State.ARCHIVED
        self._record_timeline("archived", self._state)

        # --- Tell the reading worklist the read is finished (#108) ----------------
        # The worklist row is built from Orthanc plus the triage priority publish, so without
        # this a signed and archived study keeps rendering as unread. Best-effort and bounded
        # for the same reason as the findings publish: the study is already archived by the
        # time this runs, so a publish outage must never fail the workflow at the finish line.
        if workflow.patched(PATCH_PUBLISH_READ_STATE):
            try:
                await workflow.execute_activity(
                    ACT_PUBLISH_STATE,
                    args=[wf_id, study_uid, self._state.value, workflow.now().isoformat()],
                    start_to_close_timeout=PRE_READ_TIMEOUT,
                    retry_policy=BOUNDED_ACTIVITY_RETRY,
                )
            except ActivityError:
                # #202: the study has archived; a lost publish leaves its worklist row stale.
                if not workflow.patched(PATCH_BEST_EFFORT_PUBLISH):
                    raise
                workflow.logger.warning("worklist read state not published for %s", wf_id)

        # --- #139 step 2: did anyone ACT on the acknowledged result? (off by default) --------
        # Only after an acknowledgement: an unacknowledged result has already been escalated by
        # the ack loop. The check itself runs in a CHILD workflow that outlives this one, so the
        # study still finishes the moment it archives; keeping it open for a day would make the
        # RIS poller's post-archive addendum land in a live study instead of the dead letter #66
        # files it as.
        follow_up: dict = {}
        if ack.get("ackStatus") == "COMPLETED" and workflow.patched(PATCH_FOLLOWUP_CHECK):
            follow_up = await self._start_follow_up_check(ctx, communicated_at,
                                                          ack.get("disposition"))

        # --- #183: an addendum during COMMUNICATE or the ack wait, which can run a day -----------
        # Last, so it also covers the publish and the follow-up start above. A loop, because one
        # can land while the dead letter is being written; the workflow only completes once none
        # is pending. A history replayed past the check above without the marker gets it here.
        while self._report_addendum is not None and workflow.patched(PATCH_ADDENDUM_BEFORE_ARCHIVE):
            await self._dead_letter_addendum(wf_id, ADDENDUM_AFTER_COMMUNICATE)

        return {
            "workflowId": wf_id,
            "finalState": self._state.value,
            "triage": self._triage,
            "verification": self._verification,
            "comms": comms,
            "ack": ack,
            # How the sign-off gate ended, and who released it (#57). Empty when the report passed
            # verification and the gate never opened -- the normal case -- and also when an
            # addendum released the gate and its re-verify passed (#66; that one is in `addenda`).
            "signoff": self._signoff,
            # #183: every addendum received and what became of it -- re-verified at the gate, or
            # dead-lettered because it came after verification passed. Empty in the normal case.
            "addenda": self._addenda,
            # #139 step 2: whether a follow-up check was scheduled, and where it runs. Empty when it
            # is off (the default) or no acknowledged critical result needed one.
            "followUp": follow_up,
        }

    # ---- signals & queries -------------------------------------------------------
    @workflow.signal
    def report_finalized(self, event: dict) -> None:
        self._report_event = event

    @workflow.signal
    def signoff_acknowledged(self, ack: dict) -> None:
        """A radiologist acknowledged the verification finding and released the gate (#57).

        Until #57 nothing in production sent this signal -- it existed only in tests -- which is why
        a FAILed study could never leave AWAITING_SIGNOFF. The producer is the authenticated ingress
        endpoint (POST /signoff/{workflowId}/override); at M2 the addendum flow becomes the main
        path and this stays the escape hatch.

        The payload is the audit record of WHO released a safety gate and WHY, so it is kept whole
        and returned in the workflow result. Ingress validates and normalises it -- a signal handler
        cannot reject one.
        """
        self._signoff_ack = ack

    @workflow.signal
    def report_addended(self, event: dict) -> None:
        """A CORRECTED report arrived from the RIS addendum flow (#56 (a) / #66).

        The producer is the RIS poller in ingress.py: it detects an amended/corrected
        DiagnosticReport (status amended|corrected, as opposed to the final that report_finalized
        carries) and signals the lean record here. The gate (via _ack_or_timeout -> _gate_released)
        wakes on it, and the VERIFY loop adopts it as the report to re-verify. Unlike the #57
        override, which waives an UNCHANGED report, this REPLACES the report, so a genuinely
        corrected one can now legitimately PASS. The event is the same lean, PHI-free shape
        report_finalized carries (see finalized_report_record); status distinguishes them.

        DELIVERY BEFORE THE REPORT GATE: when this is the poller's FIRST sighting of the study's
        report -- the radiologist signed and corrected within one poll interval, a poller/fhir2
        outage spanned both events, or the sign-off predates a fresh-start cursor -- the resource
        only ever shows status amended, report_finalized never fires, and the report gate would
        wait forever with the corrected report buffered here. In that case the addendum IS the
        signed report: satisfy the gate with it. Replay-safe without a patch marker: a pre-fix
        history that recorded this signal after report_finalized takes the else-branch (identical
        to the old behaviour), and one stranded AT the gate recorded no commands after the signal,
        so the new commands are a live continuation past its recorded edge -- the same property
        the gate-release path above relies on.
        """
        if self._report_event is None:
            self._report_event = event
        else:
            self._report_addendum = event

    @workflow.signal
    def critical_result_acknowledged(self, event: dict) -> None:
        """The ack page recorded an acknowledgement on ledger Task `event["taskId"]` (#182).

        The producer is the ingress (POST /critical-results/{workflowId}/acknowledged), which the
        worklist-api calls after `complete_ack_task`. It only wakes the ack wait early: the wait
        then asks the ledger through comms.checkAck, as it does at the deadline, so a report the
        ledger does not bear out changes nothing. A Task the wait already woke on is ignored.
        """
        task_id = event.get("taskId")
        if (not isinstance(task_id, str) or not task_id or task_id in self._acks_woken
                or len(self._acks_reported) >= ACK_SIGNAL_CAP):
            return
        self._acks_reported.add(task_id)

    @workflow.signal
    def skill_completed(self, event: dict) -> None:
        """A push-mode skill finished (#24): ingress relays the agent's callback here.
        event = {"taskId": ..., "result": {...}} — or {"taskId": ..., "failed": true}.
        First write wins per taskId: both signals of a duplicated terminal can land in ONE
        workflow activation (i.e. before the waiter wakes), and a late synthesized failure
        must not overwrite a good result. Size-capped: orphaned taskIds (e.g. from an
        activity retry's duplicate task) are never awaited, so evict oldest-first."""
        task_id = event.get("taskId")
        if not task_id or task_id in self._skill_results:
            return
        while len(self._skill_results) >= PUSH_RESULT_CAP:
            self._skill_results.pop(next(iter(self._skill_results)))
        if event.get("failed"):
            self._skill_results[task_id] = {"__failed__": True}
        else:
            self._skill_results[task_id] = event.get("result") or {}

    @workflow.query
    def current_state(self) -> str:
        return self._state.value

    @workflow.query
    def timeline(self) -> list[dict[str, Any]]:
        """Chronological non-PHI lifecycle events for the study page (#160)."""
        return copy.deepcopy(self._timeline)

    @workflow.query
    def study_instance_uid(self) -> Optional[str]:
        """Non-PHI StudyInstanceUID for clinical context lookup (#160)."""
        return self._study_uid

    @workflow.query
    def triage_summary(self) -> Optional[dict[str, Any]]:
        """Sanitized AI triage tier (#160)."""
        if not isinstance(self._triage, dict):
            return None
        tier = self._triage.get("priorityTier")
        if not isinstance(tier, str):
            return None
        return {"priorityTier": tier}

    @workflow.query
    def verification_inputs(self) -> Optional[dict]:
        """What impression.generate and report.verify get besides the report, for the check before
        Complete (#164). None until the pre-read agents have answered. The chart context in it is
        clinical data: the ingress hands it to the agents and returns none of it."""
        if self._study_context is None or self._ai is None:
            return None
        return self._base_payload(self._study_context, ehrContext=self._ehr, aiFindings=self._ai)

    @workflow.query
    def signoff_context(self) -> dict:
        """What the sign-off gate is holding on (#57): read by the ingress override confirm page.

        Rule IDs and severities only, never `message`/`location`: the page that renders this is
        served before any token is presented, and issue messages may quote report text
        (lean-reference discipline). Read-only -- a query writes no history, so no patch marker.
        """
        v = self._verification or {}
        return {
            "state": self._state.value,
            "verificationStatus": v.get("verificationStatus"),
            "requiresHumanReview": bool(v.get("requiresHumanReview")),
            "issues": [
                {"ruleId": i.get("ruleId"), "severity": i.get("severity")}
                for i in (v.get("issues") or [])
                if isinstance(i, dict)
            ],
        }


@workflow.defn
class FollowUpCheckWorkflow:
    """#139 step 2: after a critical result was ACKNOWLEDGED, check that someone acted on it.

    Acknowledgement is not action (SIIM CAIMI26 feedback). Started by StudyWorkflow as an abandoned
    child, so the study archives on time while this waits. One durable timer for the configured
    window, one fhir2 look for follow-up (an order other than the study's own, an encounter, a
    procedure, as configured), and one reminder to the ordering physician if nothing is there.
    Bounded by construction: one check, at most one reminder, then it ends with its outcome.
    A failed check never sends the reminder, because "could not look" is not "nothing found".
    """

    @workflow.run
    async def run(self, args: dict) -> dict:
        hours = float(args["windowHours"])
        started_at = workflow.now().isoformat()
        await workflow.sleep(timedelta(hours=hours))
        out = {"windowHours": hours, "since": args["since"], "startedAt": started_at,
               "checkedAt": workflow.now().isoformat()}
        try:
            found = await workflow.execute_activity(
                ACT_CHECK_FOLLOWUP,
                args=[args["patient"], args.get("order"), args["since"], args["evidenceTypes"]],
                start_to_close_timeout=SKILL_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("follow-up check for %s could not reach fhir2; no reminder sent",
                                    args["workflowId"])
            return {**out, "status": "CHECK_FAILED"}
        if found.get("evidence"):
            return {**out, "status": "FOUND", "evidence": found["evidence"]}

        # Nothing on record: remind the ordering physician through the same comms.dispatch
        # escalation path the sign-off ladder uses. IDs and policy only, never PHI.
        reason = (f"critical result acknowledged, but no follow-up "
                  f"{', '.join(args['evidenceTypes'])} was recorded within {hours:g} h (#139)")
        rung = {"kind": "follow-up", "level": 1, "targetRole": "ordering-physician",
                "channels": list(args["reminderChannels"]), "urgency": "urgent", "attempt": 1}
        try:
            answer = await workflow.execute_activity(
                ACT_ESCALATE,
                args=[args["workflowId"], reason, rung],
                start_to_close_timeout=SKILL_TIMEOUT,
                retry_policy=BOUNDED_ACTIVITY_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("follow-up reminder for %s could not be sent", args["workflowId"])
            return {**out, "status": "NOT_FOUND", "reminded": False}
        return {**out, "status": "NOT_FOUND", "reminded": _page_went_out(answer)}

