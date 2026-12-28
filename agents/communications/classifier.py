"""ACR critical-results classifier (#52, MR 3). Owner: Pranathi (lead).

"How urgent is this, and how long may the physician take to acknowledge it?" The answer drives
everything downstream: whether we open an ack clock at all, how long that clock runs, and how
loudly we escalate when it expires.

v1 is DETERMINISTIC and derives the category from signals the pipeline already computed --
Impression Generation's `criticalFlags` (#16/#26) and Report Verification's status. It does not
read the narrative. That is deliberate: CritCom's real classifier is a Gemini call, and an LLM in
the v1 path would mean a non-deterministic, unbudgeted, unavailable-offline dependency inside the
COMMUNICATE step. M3 swaps `classify()` for the Gemini implementation behind this same signature
-- exactly the pattern interpretation-assistant/registry.py uses for its tools.

The ACR categories (ACR Actionable Reporting work group) and the timeouts they imply:
  Cat1  immediate  -- a life-threatening finding; contact within 60 minutes.
  Cat2  urgent     -- contact within 24 hours.
  Cat3  routine    -- normal reporting workflow; no ack clock.
  None  no critical finding.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum


class ACRCategory(str, Enum):
    CAT1 = "Cat1"
    CAT2 = "Cat2"
    CAT3 = "Cat3"
    NONE = "None"


# Minutes the physician has to acknowledge, per category. Env-overridable per deployment (a
# tertiary centre's Cat1 window is not a rural clinic's). Cat3/None open no ack clock at all.
_DEFAULT_ACK_MINUTES = {ACRCategory.CAT1: 60, ACRCategory.CAT2: 1440}


def _ack_minutes(category: ACRCategory) -> int | None:
    default = _DEFAULT_ACK_MINUTES.get(category)
    if default is None:
        return None
    return int(os.environ.get(f"CRITCOM_{category.value.upper()}_ACK_TIMEOUT_MINUTES", default))


# Minutes ON-CALL has to acknowledge an ESCALATED result -- deliberately NOT the category's window.
#
# An escalated result is by definition already late: its original window elapsed with no answer.
# Re-using the category window would hand on-call a fresh 24 hours on a Cat2, so a finding that had
# to be communicated within 24h could take 48 -- the escalation would make the deadline worse, not
# better. Once a result is overdue we chase harder, whatever its category, so the escalated loop
# runs on one short window.
#
# (This replaces a dead `payload.get("ackMinutes")` read in _escalate: comms.escalate's input
# schema admits only studyContext + taskId with additionalProperties false, so that read could
# never receive data and every escalated loop silently took the 60-minute fallback anyway. Now it
# is a stated policy with a knob, rather than a default nobody chose. Raised by @sunbiz on #52.)
ESCALATION_ACK_MINUTES = "CRITCOM_ESCALATION_ACK_TIMEOUT_MINUTES"
_DEFAULT_ESCALATION_ACK_MINUTES = 60


def escalation_ack_minutes() -> int:
    """The ack window for the loop an escalation opens on the on-call provider."""
    return int(os.environ.get(ESCALATION_ACK_MINUTES, _DEFAULT_ESCALATION_ACK_MINUTES))


@dataclass(frozen=True)
class Classification:
    category: ACRCategory
    finding: str          # one-line summary; becomes the Communication's payload
    ack_minutes: int | None

    @property
    def is_critical(self) -> bool:
        """Cat1/Cat2 are the closed-loop categories: someone must acknowledge, on a clock."""
        return self.category in (ACRCategory.CAT1, ACRCategory.CAT2)


# The verification rules that ask something about the report itself and not about the patient (#230):
# a part is missing, or a line of the draft was left in. The radiologist who releases the hold has
# answered that. Two sides that disagree and a BI-RADS code out of range are left out on purpose,
# because either can change what the physician does next. A rule that is not in this list goes to the
# ordering physician, so a new one does not go quiet by accident.
ABOUT_THE_REPORT = frozenset({
    "draft-field-left",
    "empty-impression",
    "impression-section-present",
    "mammo-density-stated",
})
# How the hold on the report ended (contracts/skills/comms.dispatch, `signoffOutcome`): a radiologist
# released it. The other value, ABANDONED, says that nobody answered.
RELEASED = "ACKNOWLEDGED"


def classify(impression: dict, verification: dict, signoff_outcome: str | None = None) -> Classification:
    """Categorise a signed study from the pipeline's own derived signals.

    - A critical flag from Impression Generation -> Cat1. The impression only raises a flag for
      the findings on the critical list (pneumothorax, dissection, ...), all of which are
      immediate-contact findings, so there is no honest way for v1 to sort them into Cat1 vs Cat2
      without reading the narrative. Erring toward Cat1 costs a faster page; erring the other way
      costs an hour on a tension pneumothorax. Take the faster page.
    - Verification FAILed or asked for a human -> Cat2. A human must look, but it is not the same as
      a confirmed life-threatening finding. The exception (#230): a radiologist released the hold,
      and every warning is about the report itself (ABOUT_THE_REPORT). The physician then gets the
      report as a routine result. When nobody answered the hold, every warning goes out, because no
      radiologist has looked; the same when the caller does not say how it ended.
    - Otherwise -> None. Routine result, no ack clock; the report still posts to the EHR inbox.
    """
    flags = impression.get("criticalFlags") or []
    if flags:
        labels = ", ".join(f["label"] for f in flags if f.get("label")) or "critical finding"
        return Classification(ACRCategory.CAT1, labels, _ack_minutes(ACRCategory.CAT1))

    if verification.get("verificationStatus") == "FAIL" or verification.get("requiresHumanReview"):
        # INFO never holds a report, so it does not decide who hears about one either.
        issues = [i for i in verification.get("issues") or [] if i and i.get("severity") != "INFO"]
        about_patient = [i for i in issues if i.get("ruleId") not in ABOUT_THE_REPORT]
        if about_patient or not issues or signoff_outcome != RELEASED:
            # A warning about the patient is the one to name, wherever it stands in the list.
            named = (about_patient or issues or [{}])[0].get("message")
            return Classification(
                ACRCategory.CAT2,
                named or "report verification failed; human review required",
                _ack_minutes(ACRCategory.CAT2),
            )

    return Classification(ACRCategory.NONE, "no critical finding", None)
