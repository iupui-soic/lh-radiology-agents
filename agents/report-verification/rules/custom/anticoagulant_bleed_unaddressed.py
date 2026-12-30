"""Custom rule: a bleeding-class finding on an anticoagulated patient that the report never
addresses.

Post-sign safety net for the #80 medication path. The EHR Assistant derives
`medicationFlags.onAnticoagulant` from `MedicationRequest?patient=` and the orchestrator passes the
packet forward into `report.verify`, so verification can cross-check the finding against the drug
the patient is actually on. Anticoagulation is what turns a bleeding finding from a description
into a management decision (hold or reverse the agent, check coags, escalate sooner), and the
signed report is where that decision is meant to be visible.

The rule fires only when all three hold: the patient is anticoagulated, the narrative ASSERTS a
bleeding-class finding, and the signed IMPRESSION and RECOMMENDATION never mention anticoagulation
(the drug, its lab, or reversing it).
The third clause is what keeps it quiet on a real service: a radiologist who addressed the
anticoagulant gets no WARN, so the rule surfaces gaps rather than restating work already done.

The third clause reads the signed report body, not the impression agent's payload (#179). The
payload is the AI draft: reading it warned a radiologist who did address the drug whenever the
draft had not, and let a draft that happened to mention it stand in for the radiologist.

A FINDINGS line never counts as addressing the drug (#203, decided by the PI on 2026-12-09).
"Moderate right hemothorax in a patient on apixaban" describes the patient. It does not tell the
reader what to do about the drug. That already held once the report had an IMPRESSION. It now
holds for a findings-only report too, where the whole narrative used to be read and a passing
mention of the drug silenced the rule. Such a report can still address the drug outside FINDINGS,
for example in a NOTIFICATION line.

WARN, not FAIL. Verification is a read-only safety net and this rule rests on text matching, so it
asks for a human look instead of holding a gate. Owner: Saptarshi.
"""
from __future__ import annotations

import re

from radagent_common.negation import find_asserted_terms, scannable_text
from rules.report_body import signed_text

# Bleeding-class findings, kept local to verification for the same reason _CRITICAL_TERMS is
# (golden rule 4: no cross-agent imports; only the negation LOGIC is shared). Both spellings,
# because MIMIC narratives carry the US forms and the o3 deployment may not.
_BLEED_TERMS = (
    "hemorrhage", "haemorrhage", "hemorrhagic", "haemorrhagic",
    "hematoma", "haematoma", "hemothorax", "haemothorax",
    "bleed", "bleeding",
)

# Substrings, NOT word-boundary terms: "anticoagulated" and "anticoagulation" must both match the
# one stem, and a brand name inside a dose string ("Coumadin 5mg") should still count as addressed.
# INR and coagulopathy are here because a report that names either is discussing the same thing by
# its lab and its diagnosis rather than by the drug.
_ADDRESSED_MARKERS = (
    "anticoagul", "coagulopath", "inr",
    "warfarin", "coumadin", "apixaban", "eliquis", "rivaroxaban", "xarelto",
    "dabigatran", "pradaxa", "edoxaban", "savaysa",
    "heparin", "enoxaparin", "lovenox", "bivalirudin", "argatroban",
)

# "Reversal" addresses the drug without naming it ("Urgent reversal.", #179). It is matched by
# sentence and not as a marker above, because radiology uses the same word for things that have
# nothing to do with anticoagulation, and a neck or head study is where a hematoma and one of
# them meet: "reversal of the normal cervical lordosis", "flow reversal in the vertebral artery",
# "reversed halo sign". A sentence that names one of those does not count. A missed address is
# only an extra WARN; a false one would silence the rule, so the exclusions lean that way.
# "Reversible" (as in posterior reversible encephalopathy) is not the word and never counts.
_REVERSAL_RE = re.compile(r"\brevers(?:al|e|ed|ing)\b")
_NOT_ANTICOAGULANT_REVERSAL_RE = re.compile(r"\b(?:lordosis|kyphosis|curvature|flow|halo|shunt)\b")
_SENTENCE_END_RE = re.compile(r"[.;\n]")


def _names_reversal(blob: str) -> bool:
    return any(_REVERSAL_RE.search(sentence) and not _NOT_ANTICOAGULANT_REVERSAL_RE.search(sentence)
               for sentence in _SENTENCE_END_RE.split(blob))


def _addressed(body: dict) -> bool:
    """True when the signed IMPRESSION or RECOMMENDATION already raises anticoagulation. When the
    report has neither header, the narrative minus INDICATION, HISTORY, TECHNIQUE, COMPARISON and
    FINDINGS is read instead, so a plain-text conclusion that ends in a NOTIFICATION line still
    counts, and a drug named only in a FINDINGS section does not (#203).

    The recommendation counts, and is the more likely place: "Hold anticoagulation and recheck" is
    the action a reader is meant to take, and it lives there rather than in the impression.
    """
    blob = signed_text(body, fallback_without=("findings",)).lower()
    return any(marker in blob for marker in _ADDRESSED_MARKERS) or _names_reversal(blob)


def check(ctx: dict) -> dict | None:
    flags = (ctx.get("ehrContext") or {}).get("medicationFlags") or {}
    if not flags.get("onAnticoagulant"):
        return None
    body = (ctx.get("report") or {}).get("body") or {}
    if not body.get("present"):
        return None
    # Same scoping as critical-finding-unflagged: scannable_text drops the provably non-finding
    # sections, so an INDICATION of "on warfarin, rule out bleed" cannot fire the rule by itself,
    # and find_asserted_terms suppresses a negated term ("no hemothorax") while keeping a real one.
    hits = find_asserted_terms(scannable_text(body.get("text") or ""), _BLEED_TERMS, findings=True)
    if not hits:
        return None
    if _addressed(body):
        return None
    return {
        "ruleId": "anticoagulant-bleed-unaddressed",
        "severity": "WARN",
        "message": (
            f"Report describes '{hits[0]}' and the patient is on an anticoagulant, "
            f"but the signed impression and recommendation do not address anticoagulation."
        ),
        "location": "report.body.sections.impression",
    }
