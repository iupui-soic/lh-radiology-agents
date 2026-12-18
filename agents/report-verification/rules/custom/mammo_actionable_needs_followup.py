"""Custom rule: an actionable BI-RADS assessment must carry a follow-up.

BI-RADS 0 (recall), 4 (suspicious) and 5 (highly suggestive of malignancy) are
actionable: the report must record a recommendation (recall / biopsy / short
interval). Fires when one of those assessments is present but no recommendation
was recorded.

"Recorded" means in what the radiologist signed: the IMPRESSION and
RECOMMENDATION sections of the report body, or, when it has neither header, the
narrative minus INDICATION, HISTORY, TECHNIQUE and COMPARISON (#179). The
impression agent's `recommendations` do not count. Its template fallback always
carries a generic line ("Routine follow-up as clinically indicated."), so
reading it let a BI-RADS 4 with no biopsy recommendation pass, and an LLM draft
with an empty list warned on a report that did recommend a biopsy.

On a report with a FINDINGS section and neither of those headers, the FINDINGS
text is read too (#203, decided by the PI on 2026-12-09). "Biopsy is
recommended" is a recorded next step wherever it sits, so this rule keeps that
reading. `anticoagulant-bleed-unaddressed` does not, because it asks a
different question.

Known limit: this is term matching, not a reading of what the next step is.
"Follow-up of known mass", "Patient declined biopsy" and "Status post biopsy"
all count as a recorded next step, so the rule stays quiet on them. That is
accepted for a WARN that rests on text matching.

Seeded from EMBED BI-RADS semantics (docs/embed-mammography-mapping.md, 5.1).
Gated on a BI-RADS assessment being present, so it never fires on a
non-mammography study. Owner: Saptarshi.
"""
from __future__ import annotations

from radagent_common.negation import find_asserted_terms
from rules.report_body import signed_text

_ACTIONABLE = {0, 4, 5}

# Wording that records a next step. Matched through the shared negation scanner, so "no
# follow-up needed" or "biopsy is not recommended" does not count. Bare modality names
# ("ultrasound", "MRI") are left out on purpose: in an impression they usually describe the exam
# that was done, not one that is being asked for, and "ultrasound-guided biopsy" is caught by
# "biopsy" anyway.
_FOLLOWUP_TERMS = (
    "recommend", "recommended", "recommendation", "advise", "advised", "suggest", "suggested",
    "biopsy", "biopsies", "tissue sampling", "excision", "surgical consultation",
    "recall", "recalled", "additional imaging", "additional views", "additional evaluation",
    "diagnostic mammogram", "diagnostic mammography", "spot compression", "magnification views",
    "follow-up", "follow up", "followup", "short-interval", "short interval",
)


def check(ctx: dict) -> dict | None:
    body = (ctx.get("report") or {}).get("body") or {}
    birads = body.get("biradsAssessment")
    if birads is None:  # not a mammography read we can assess (note: 0 is a real, actionable value)
        return None
    if birads not in _ACTIONABLE:
        return None
    if find_asserted_terms(signed_text(body), _FOLLOWUP_TERMS):
        return None
    return {
        "ruleId": "mammo-actionable-needs-followup",
        "severity": "WARN",
        "message": f"BI-RADS {birads} is actionable but the signed report records no follow-up recommendation.",
        "location": "report.body.sections.recommendation",
    }
