"""Workflow state enum, the derived WorkflowState store, and agent endpoint config."""
from __future__ import annotations
import os
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field


class State(str, Enum):
    RECEIVED = "RECEIVED"
    READY_FOR_READ = "READY_FOR_READ"
    AWAITING_RADIOLOGIST = "AWAITING_RADIOLOGIST"
    IMPRESSION = "IMPRESSION"
    VERIFY = "VERIFY"
    AWAITING_SIGNOFF = "AWAITING_SIGNOFF"
    COMMUNICATE = "COMMUNICATE"
    ARCHIVED = "ARCHIVED"


# Task queue + activity names (strings keep the workflow sandbox free of I/O imports).
TASK_QUEUE = "lhrad-study-tq"
ACT_CALL_AGENT = "call_agent_skill_activity"
ACT_START_AGENT = "start_agent_skill_activity"
ACT_PUBLISH_PRIORITY = "publish_priority_activity"
ACT_PUBLISH_FINDINGS = "publish_findings_activity"
ACT_PUBLISH_STATE = "publish_state_activity"
ACT_ESCALATE = "escalate_activity"
ACT_LOAD_ESCALATION_POLICY = "load_escalation_policy_activity"
ACT_WRITE_PRESIGN_IMPRESSION = "write_presign_impression_activity"
ACT_RECORD_POLICY_FAILURE = "record_policy_failure_activity"
ACT_RECORD_SIGNOFF_ABANDONED = "record_signoff_abandoned_activity"
# #183: an addendum that arrived after verification passed, dead-lettered for a human to re-verify.
ACT_RECORD_UNVERIFIED_ADDENDUM = "record_unverified_addendum_activity"
# #139 step 2: the post-ack follow-up check (off unless FOLLOWUP_CHECK_HOURS is set).
ACT_LOAD_FOLLOWUP_POLICY = "load_followup_policy_activity"
ACT_CHECK_FOLLOWUP = "check_followup_activity"
# A study that arrived without its order asks the RIS for it again.
ACT_FIND_ORDER = "find_order_activity"

# #158: where a study is between READY_FOR_READ and ARCHIVED, as published to the worklist's
# POST /state in the `state` field. A vocabulary of its own rather than State values: these are the
# steps a reader acts on, and renaming an internal state must not rename what the worklist shows.
# ARCHIVED stays on the #108 `readState` publish, which keeps its meaning ("the read finished").
STEP_AI_DRAFT_READY = "AI_DRAFT_READY"   # the pre-sign draft was written into the RIS
STEP_SIGNED = "SIGNED"                   # report_finalized arrived; impression + verify running
STEP_HELD = "HELD"                       # verification held it at the sign-off gate (with ruleIds)
STEP_AWAITING_ACK = "AWAITING_ACK"       # a critical result is out, waiting on the ack (deadline)

# The patient reference ingress gives a study whose accession resolves to no order, or whose lookup
# failed. A placeholder, not a patient: nothing should search fhir2 for it (#195).
UNRESOLVED_PATIENT = "Patient/UNRESOLVED"

# The answer on the ack page that leaves nothing to follow up (#139): comms_ledger.NO_ACTION_NEEDED,
# written out because the workflow imports nothing from the shared library.
NO_ACTION_NEEDED = "already-known-no-action-needed"

# The most pages a repeating final rung of the sign-off ladder sends (#29), so that an abandoned
# study cannot grow workflow history without bound. The policy sets the number per tier
# (`repeatMaxPages`, #233) and may not go above this one. It applies as it stands when the policy
# leaves the number out, on a ladder recorded before the policy had it, and when the policy cannot be
# loaded. Since #57 the last page also ENDS the gate: the ladder running out is a terminal, recorded
# outcome (GATE_ABANDONED), not a silent hold.
ESCALATION_REPEAT_CAP = 50

# How often the pre-sign draft is tried. The workflow's retry policy and the activity share it: the
# activity offers the impression alone on the last try (#168).
PRESIGN_WRITE_ATTEMPTS = 3


def callback_base_url() -> str:
    """Where agents POST push-notification callbacks (#24): this ingress, reachable from the
    agents' network. Env override -> docker-compose default: the `orchestrator` service, which
    serves the ingress on 8090 (#196; no service is named `ingress`)."""
    return os.environ.get("INGRESS_CALLBACK_BASE_URL", "http://orchestrator:8090").rstrip("/")


def worklist_api_base_url() -> str:
    """Where the orchestrator publishes triage priority (issue #20 + follow-up).
    Env override -> docker-compose default. Consumed by publish_priority_activity."""
    return os.environ.get("WORKLIST_API_URL", "http://worklist-api:8107").rstrip("/")


def agent_base_url(agent: str) -> str:
    """Resolve an agent base URL (env override -> docker-compose default)."""
    defaults = {
        "worklist-triage": "http://worklist-triage:8101/",
        "ehr-assistant": "http://ehr-assistant:8102/",
        "interpretation-assistant": "http://interpretation-assistant:8103/",
        "impression-generation": "http://impression-generation:8104/",
        "report-verification": "http://report-verification:8105/",
        "communications": "http://communications:8106/",
    }
    env_key = "AGENT_URL_" + agent.upper().replace("-", "_")
    return os.environ.get(env_key, defaults[agent])


class WorkflowState(BaseModel):
    """Derived results accumulated by the orchestrator (lean-reference + pass-forward).

    Agents never refetch each other's outputs from source; the slice they need is passed
    into their skill input from here.
    """
    workflowId: str
    state: State = State.RECEIVED
    studyContext: dict[str, Any]
    triage: Optional[dict] = None
    ehrContext: Optional[dict] = None
    aiFindings: Optional[dict] = None
    report: Optional[dict] = None
    impression: Optional[dict] = None
    verification: Optional[dict] = None
    history: list[str] = Field(default_factory=list)
