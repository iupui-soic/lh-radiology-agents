"""Custom rule: a critical finding requires DOCUMENTED result communication.

Replaces the v1 YAML rule of the same id, which fired on every non-empty criticalFlags
regardless of what the report said -- so a signed report whose NOTIFICATION section already
documented the call still FAILed and parked at the sign-off gate (M4 run-book arc 2 signs and
pages immediately; the gate is arc 3's beat). The check the rule always described: FAIL only
when the impression carries a critical flag AND the report body does not document that the
result was communicated. A body that cannot be fetched still fails -- an unverifiable
communication is an undocumented one. Owner: Saptarshi.

Evidence polarity (#92). The first cut matched evidence keywords over the whole narrative,
so "the referring team was NOT notified", "UNABLE to reach the ordering physician by
telephone", "findings WILL BE communicated", and a CLINICAL HISTORY mention of "family
informed" all satisfied the rule -- the explicit record of a FAILED communication read as
proof of a successful one. Evidence now has to be an AFFIRMATIVE clause in a
notification-bearing scope:

  * Scope: the notification / impression / findings / recommendation sections. The
    anamnestic sections (clinical history, technique, comparison) can never satisfy the
    rule -- "family informed of biopsy plan last week" is history, not result
    communication. An unstructured body (no parsed sections) is scanned whole.
  * Clause model: close to radagent_common.negation's boundaries (#78) -- sentence
    punctuation, parentheses, spaced/doubled dashes, but not the colon (see #185 below);
    newlines collapse first because reports hard-wrap mid-sentence. The vocabularies
    differ on purpose, so the module is not imported: the finding scanners suppress only
    on TIGHT negation cues (a missed finding pages nobody), while evidence dies on ANY
    disqualifier in its clause.
  * Disqualifiers: negation/failure ("not notified", "unable to reach", "without
    success"), and future/plan tense ("will be communicated", "pending", "to be
    relayed") -- a promised call is not a documented one. A disqualifier anywhere in the
    clause voids that clause's cues; a later affirmative clause still counts ("unable to
    reach Dr A; findings discussed with Dr B" documents the Dr B call).

DESIGN BIAS: this is the inverse of the negation module's. These clauses decide whether the
sign-off gate opens, so a FALSE PASS (failed communication read as documented) is the failure
class that matters; a FALSE FAIL merely over-gates and a human waves it through. Anything
ambiguous therefore stays NOT-evidence. Residual accepted with that bias: "communicated to
Dr X, who did NOT have questions" over-gates (the "not" voids its clause).

What #185 changed, each after a body that went the wrong way on main:

  * "Communicating" is anatomy ("anterior communicating artery", "communicating
    hydrocephalus"), and so is "communicates with the ventricle". Only "communicated" and
    "communication" are evidence now.
  * A colon ties a label to its answer, so it no longer ends a clause. "Physician notified: No."
    and "Telephone: unable to reach the ordering physician." were split into a label that read
    as evidence and an answer that was never looked at. "None" and "N/A" are answers of the
    same kind and void the clause as "no" does.
  * A full stop that belongs to a title or an initial does not end a clause either. "Unable to
    reach Dr. Smith by telephone." was split after "Dr", and "Smith by telephone" then stood
    as a clause of its own with nothing to void it.
  * Each section is read apart from the next. They were joined by a line break that was then
    turned into a space, so "No pleural effusion" in the IMPRESSION voided "Ordering team
    notified" in the NOTIFICATION before it.
  * A body with none of the four evidence headers is read through `signed_text` (#179), with
    its HISTORY, INDICATION, TECHNIQUE and COMPARISON sections left out whole. A plain
    conclusion with one trailing COMPARISON header used to lose everything before that header.
    The sections are left out whole, and not as `scannable_text` leaves them out, because that
    drops only a section's first sentence: "CLINICAL HISTORY: Fall. Family informed of the
    plan last week." would hand the gate its second sentence as evidence. A body whose HISTORY
    is set off by a dash and not a colon was read whole, history included. Its first sentence
    is left out now.

Dropping a boundary can only join clauses, and a joined clause is evidence only if one of its
parts already was. So neither boundary change can turn a FAIL into a PASS.

Residuals, all known and all left as they are:
  * FALSE PASS: "communication" is also an anatomical word ("a communication between the true
    and false lumen"). It still counts as evidence. Telling the two apart needs a list of who or
    what a result is communicated to, which is a wording decision for the rule's owner.
  * FALSE PASS: the second sentence of a HISTORY that is set off by a dash, in a body with no
    header that ends in a colon, is read. It was read before as well.
  * FALSE FAIL: a sentence that ends in a one-letter name ("discussed with Dr. B.") runs into
    the next one, and a "no" there voids it. Real names are longer than that.
  * FALSE FAIL: a call written after a COMPARISON or HISTORY header, in a body with no evidence
    header, is left out with that section. So is one written before the first header of a body
    that has an evidence header, as before.
"""
from __future__ import annotations

import re

from rules.report_body import signed_text

# Documentation-of-communication phrasing, incl. the MIMIC-CXR notification idioms ("NOTIFICATION:",
# "findings were discussed with/relayed to Dr ___ by telephone/phone", "the team was notified/paged").
# "Communicating" and "communicates" are left out on purpose: they are anatomy (#185).
_COMM_EVIDENCE = re.compile(
    r"\bnotification\b|\bcommunicated\b|\bcommunication\b|\brelayed\b|\bnotified\b|\bpaged\b"
    r"|\bdiscussed with\b|\binformed\b|\btelephone\b|\bby phone\b",
    re.IGNORECASE,
)

# A full stop after a title or a capital initial is part of a name ("Dr. Smith", "Dr. A. Jones"),
# not the end of a sentence (#185).
_NOT_A_NAME = (r"(?<!\b(?i:dr))(?<!\b(?i:mr))(?<!\b(?i:ms))(?<!\b(?i:drs))(?<!\b(?i:mrs))"
               r"(?<!\b(?i:prof))(?<!\b[A-Z])")

# Clause boundaries, close to radagent_common.negation's model: sentence punctuation,
# parentheses, spaced or doubled dashes. A single unspaced hyphen is a compound ("follow-up") and
# does not split. Unlike that model, a colon does not split here: it ties a label to its answer
# ("Physician notified: No."), and the answer has to be read with the label (#185).
_BOUNDARY = re.compile(_NOT_A_NAME + r"\.|[;()\[\]]|\s[-–—]{1,2}\s|[-–—]{2,}")

# Anything here, anywhere in the clause, voids that clause's evidence cues. Three families:
#   * negation/failure -- the clause records a communication that did NOT happen;
#   * future/plan -- the clause promises a communication that has not happened YET;
#   * an empty answer to a label ("Physician notified: None.", "Communicated: N/A").
_DISQUALIFIER = re.compile(
    r"\b(?:not|no|never|unable|failed|failure|could\s+not|couldn'?t|cannot|can'?t|"
    r"without\s+success|unsuccessful\w*|none|n/a|"
    r"will\s+be|to\s+be|pending|await\w*|plan(?:s|ned)?\s+to|attempt\w*)\b",
    re.IGNORECASE,
)

# Sections that can carry result-communication evidence. History/technique/comparison are
# deliberately absent: a communication mentioned there is anamnesis, not documentation.
_EVIDENCE_SECTIONS = ("notification", "impression", "findings", "recommendation")
_ANAMNESTIC_SECTIONS = ("clinicalHistory", "technique", "comparison")


def _evidence_scope(body: dict) -> str:
    """The evidence sections, each ending in a full stop so that one cannot void the next. A body
    with none of them is read without its HISTORY, INDICATION, TECHNIQUE and COMPARISON sections,
    each left out whole, which leaves the text before the first header. A body with no headers at
    all is read whole."""
    return signed_text(body, _EVIDENCE_SECTIONS, fallback_without=_ANAMNESTIC_SECTIONS)


def _documents_communication(text: str) -> bool:
    for clause in _BOUNDARY.split(text.replace("\n", " ")):
        if not clause:
            continue
        if _COMM_EVIDENCE.search(clause) and not _DISQUALIFIER.search(clause):
            return True
    return False


def check(ctx: dict) -> dict | None:
    if not (ctx.get("impression") or {}).get("criticalFlags"):
        return None
    body = (ctx.get("report") or {}).get("body") or {}
    if body.get("present") and _documents_communication(_evidence_scope(body)):
        return None  # an affirmative, in-scope clause documents the communication
    return {
        "ruleId": "critical-comm-required",
        "severity": "FAIL",
        "message": "Critical finding present; ensure result communication is documented.",
        "location": "impression.criticalFlags",
    }
