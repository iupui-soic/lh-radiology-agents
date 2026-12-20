"""Report-body parsing for the verification rule library (issue #22).

The `ris.report.finalized` event is lean (IDs only, no narrative -- Golden rule 2), so the
handler fetches the report narrative from fhir2 (its `conclusion`, the one clinical field
verification is entitled to, mirroring Impression Generation #16) and passes it here. This
module turns that free-text narrative into the structured `report.body` fields the PI rules
match on: laterality, sections, and the mammography codes (BI-RADS, ACR breast density).

Pure and deterministic: no I/O, no clock, no randomness. Same text in -> same fields out, so a
rule's firing is reproducible from the report alone. Owner: Saptarshi (PI).
"""
from __future__ import annotations
import re

from radagent_common.negation import find_asserted_terms, scannable_text

# Section headers a radiology narrative commonly uses -> normalized key. `conclusion` folds into
# `impression` (same section clinically); `history`/`indication` fold into `clinicalHistory`.
_SECTION_HEADERS = {
    "clinical history": "clinicalHistory",
    "history": "clinicalHistory",
    "indication": "clinicalHistory",
    "technique": "technique",
    "comparison": "comparison",
    "findings": "findings",
    "impression": "impression",
    "conclusion": "impression",
    "recommendations": "recommendation",
    "recommendation": "recommendation",
    # MIMIC-CXR reports document result communication under a NOTIFICATION header; the
    # critical-comm-required rule scopes its evidence scan to this section (#92).
    "notification": "notification",
    "notifications": "notification",
}

# One alternation of every header label, longest first so "clinical history" wins over "history".
_HEADER_ALT = "|".join(re.escape(h) for h in sorted(_SECTION_HEADERS, key=len, reverse=True))
_HEADER_RE = re.compile(rf"(?i)\b({_HEADER_ALT})[ \t]*:")

# The side words, as terms for the shared negation scanner. "bilaterally" is its own term, so
# "Calcifications bilaterally" is read as bilateral (#181).
_SIDE_TERMS = ("left", "right", "bilateral", "bilaterally")
# "left" and "right" with no side meant: "if left untreated", "the drain was left in place",
# "biopsy right away". Taken out before the side is read (#181). The same closed list as
# `_SIDE_IDIOM` in agents/impression-generation/llm_draft.py, copied because one agent cannot
# import another (golden rule 4). Keep the two in step. "left unchanged" is not in it (#216): in a
# report, "right effusion has decreased, left unchanged" is about the left side.
_SIDE_IDIOM = re.compile(
    r"\bleft\s+(?:untreated|alone|open|undrained|in\s+(?:place|situ))\b"
    r"|\bright\s+away\b", re.I)

# The shared negation scanner lets a cue reach far, which is right for the critical scan and wrong
# for a side word that belongs to another finding (#216). Three places where a cue does not reach
# a side, applied before the scan and only for the side reading:
#   * how a CT names its technique: "CT of the chest without contrast demonstrates a left lower
#     lobe mass" negates nothing;
#   * a procedure history: in "No pneumothorax status post right chest tube placement" the "No"
#     is about the pneumothorax, and the tube was on the right;
#   * a comma with no "or"/"nor" after it in the sentence: "No pneumothorax, right lower lobe
#     consolidation" is two findings, while "No pneumothorax, left effusion, or consolidation" is
#     one negated list and stays negated.
_CONTRAST_TECHNIQUE = re.compile(
    r"\bwith(?:out)?(?:\s+and\s+with(?:out)?)?\s+(?:(?:iv|intravenous|oral)\s+)?contrast\b", re.I)
_PROCEDURE_HISTORY = re.compile(r"\b(?:status\s+post|s/p|after|following)\b", re.I)
_LIST_CLOSER = re.compile(r"\b(?:or|nor)\b", re.I)
_SENTENCE_END = re.compile(r"[.;:]")


def _side_scoped(text: str) -> str:
    """`text` with the three places above turned into clause boundaries (or, for the contrast
    phrase, taken out), so a negation cue stops before a side that is not part of what it negates.
    Only ever adds asserted sides compared with the plain scan."""
    text = _CONTRAST_TECHNIQUE.sub(" ", text)
    text = _PROCEDURE_HISTORY.sub(lambda m: "; " + m.group(0), text)
    out = list(text)
    for comma in re.finditer(",", text):
        rest = text[comma.end():]
        stop = _SENTENCE_END.search(rest)
        if not _LIST_CLOSER.search(rest[: stop.start()] if stop else rest):
            out[comma.start()] = ";"
    return "".join(out)

# "BI-RADS 4", "BIRADS category 4a", "ACR BI-RADS: 7", "BI-RADS(R) 4", "BI-RADS final assessment
# category: 4" (#180). Capture the number WITHOUT clamping the range: an out-of-range value (>6) is
# exactly what mammo-birads-code-valid must be able to see. An edition is not an assessment, so
# "ACR BI-RADS 5th edition" is not read as a 5.
_BIRADS_RE = re.compile(
    r"bi[\s-]*rads(?:\s*(?:\u00ae|\(r\)))?[\s:]*"
    r"(?:(?:final\s+)?assessment[\s:]*)?(?:category[\s:]*)?"
    r"(\d+)(?!\d|(?:st|nd|rd|th)\b|\s*ed(?:ition|\.))",
    re.I,
)

# Words that make the BI-RADS after them a prior study's ("previously assessed as BI-RADS 2",
# "upgraded from BI-RADS 3"). Only looked for between the start of the sentence, or the previous
# assessment if it is nearer, and the assessment itself.
_PRIOR_CUE_RE = re.compile(r"\b(?:previously|prior|from)\b", re.I)
_SENTENCE_BREAK_RE = re.compile(r"[.;\n](?:\s|$)")

# ACR orders the overall assessment by the action each category needs, so that is how one
# assessment is picked from several (per-breast ones, say): 5, 4, 0, 6, 3, 2, 1. A number outside
# 0-6 comes first so mammo-birads-code-valid always gets to see it.
_BIRADS_URGENCY = (5, 4, 0, 6, 3, 2, 1)

# ACR breast density A-D written as a letter. `\b` after the cue makes the letter a standalone
# token, so the cue word "density" never captures its own leading "d" ("ACR density C" -> "C").
# The letter must also END the statement (end of line, punctuation or a bracket), which is what
# keeps "a focal density a few cm behind the nipple" from reading as density A (#180).
_DENSITY_RE = re.compile(
    r"(?:breast\s+density|density|composition|acr)\b[\s:()]*(?:category[\s:()]*)?"
    r"([A-Da-d])\b(?=[ \t]*(?:[\r\n.,;:()\[\]-]|$))",
    re.I,
)

# The four ACR BI-RADS density descriptors, which is how most reports state density: in words,
# with no letter at all (#180). "Predominantly fatty" is the 4th-edition wording for A.
_DENSITY_WORDS = (
    (re.compile(r"\b(?:almost\s+)?entirely\s+fat(?:ty)?\b|\bpredominantly\s+fatty\b", re.I), "A"),
    (re.compile(r"\bscattered\s+(?:areas\s+of\s+)?fibroglandular\b", re.I), "B"),
    (re.compile(r"\bheterogeneously\s+dense\b", re.I), "C"),
    (re.compile(r"\bextremely\s+dense\b", re.I), "D"),
)


def detect_laterality(text: str) -> str | None:
    """left | right | bilateral | None, from the sides the text ASSERTS (#181). 'bilateral' when
    stated or when both sides are asserted; a single side when only one is; None when neither is
    -- so a laterality rule comparing two sides never fires on an absent one.

    Used for the report body and the impression alike, so both ends of the comparison are read the
    same way. A side is not counted when it sits in:
      * INDICATION, HISTORY, COMPARISON or TECHNIQUE (`scannable_text`): "INDICATION: left chest
        pain" is why the study was done, not what it found;
      * a negated clause (the shared negation scanner): "No left pleural effusion" names no side;
      * an idiom (`_SIDE_IDIOM`): "left untreated", "right away".
    A negation cue reaches a side only within the finding it negates (`_side_scoped`, #216): not
    past "without contrast", a procedure history, or a comma that does not lead on to "or"/"nor".
    Before #181 any "left" plus any "right" anywhere made the report bilateral, which silenced the
    rule on most chest reports, and a negated side in the impression raised a false WARN.
    """
    if not text:
        return None
    scoped = _side_scoped(_SIDE_IDIOM.sub(" ", scannable_text(text)))
    asserted = set(find_asserted_terms(scoped, _SIDE_TERMS))
    if asserted & {"bilateral", "bilaterally"} or {"left", "right"} <= asserted:
        return "bilateral"
    if "left" in asserted:
        return "left"
    if "right" in asserted:
        return "right"
    return None


def split_sections(text: str) -> dict[str, str]:
    """Split a narrative into {sectionKey: text} by its headers (FINDINGS:, IMPRESSION:, ...).
    Text before the first header is dropped (not attributable to a section). Returns {} when the
    narrative carries no recognizable headers. Duplicate headers append rather than clobber."""
    if not text:
        return {}
    matches = list(_HEADER_RE.finditer(text))
    sections: dict[str, str] = {}
    for i, m in enumerate(matches):
        key = _SECTION_HEADERS[m.group(1).strip().lower()]
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        sections[key] = f"{sections[key]}\n{body}".strip() if key in sections else body
    return sections


def _assessments(text: str) -> tuple[list[int], list[int]]:
    """The BI-RADS numbers in `text`, twice: those not skipped as a prior's, and all of them."""
    own: list[int] = []
    every: list[int] = []
    prev_end = 0
    for m in _BIRADS_RE.finditer(text or ""):
        breaks = list(_SENTENCE_BREAK_RE.finditer(text, prev_end, m.start()))
        lead = text[breaks[-1].end() if breaks else prev_end:m.start()]
        prev_end = m.end()
        every.append(int(m.group(1)))
        if not _PRIOR_CUE_RE.search(lead):
            own.append(int(m.group(1)))
    return own, every


def _most_urgent(numbers: list[int]) -> int | None:
    if not numbers:
        return None
    return min(numbers, key=lambda n: _BIRADS_URGENCY.index(n) if n in _BIRADS_URGENCY else -1)


def parse_birads(text: str) -> int | None:
    """This report's BI-RADS final assessment number, or None. Not range-clamped: 7 is returned so
    an out-of-range code can be flagged.

    A prior study's assessment is not this report's (#180). So the IMPRESSION section wins when it
    states one; otherwise the narrative is read without its COMPARISON / HISTORY / INDICATION /
    TECHNIQUE sections (the shared `scannable_text` scoping). Every match of those section words
    is read as a header there, as before #184: a word inside a sentence ("history: BI-RADS 4 in
    2024") would otherwise bring a prior's number into what is read.

    Within what is read, every assessment is collected and the one that needs the most action is
    reported, in ACR's order 5, 4, 0, 6, 3, 2, 1. Diagnostic reports give one per breast
    ("Left breast: BI-RADS 4. Right breast: BI-RADS 1."), and the overall assessment is the more
    urgent of the two. An assessment is skipped as a prior's when "previously", "prior" or "from"
    comes before it in the same sentence ("Previously assessed as BI-RADS 2 in 2024"). That is a
    word match, so a sentence like "Prior to biopsy, BI-RADS 4" is also skipped; if nothing else in
    the IMPRESSION states one, the rest of the narrative is read as usual.

    The skip never leaves a report without an assessment. "From" and "prior" are common words in
    an impression ("Suspicious mass, new from the prior exam, BI-RADS 4"), and the mammography
    rules read a missing assessment as "not a mammography read" and go silent, on a BI-RADS 4 or 5
    as on any other. So when every number that is read was skipped, the skipped ones are used: the
    IMPRESSION's first, then the rest of the narrative's. The cost is that a report which names
    only a prior's number outside COMPARISON and HISTORY is read as that number. That errs toward
    the rules running, which is the right side for a WARN.
    """
    if not text:
        return None
    own_i, every_i = _assessments(split_sections(text).get("impression") or "")
    own_n, every_n = _assessments(scannable_text(text, any_match_is_a_header=True))
    for numbers in (own_i, own_n, every_i, every_n):
        if numbers:
            return _most_urgent(numbers)
    return None


def parse_breast_density(text: str) -> str | None:
    """The ACR breast-density category as an upper-case letter A-D, or None. An explicit letter
    ("ACR density C", "Breast composition: c") wins; otherwise the first ACR descriptor in the text
    ("heterogeneously dense" -> C).

    Known limit: the descriptors are matched without looking at negation, so "The breasts are not
    extremely dense" reads as D. That wording is rare, so it is left as it is.
    """
    if not text:
        return None
    m = _DENSITY_RE.search(text)
    if m:
        return m.group(1).upper()
    hits = [(m.start(), letter) for pat, letter in _DENSITY_WORDS for m in [pat.search(text)] if m]
    return min(hits)[1] if hits else None


def _without_sections(text: str, keys: tuple[str, ...]) -> str:
    """`text` with the words of every section in `keys` taken out, each from its header to the next
    header as `split_sections` cuts them. The header stays, so the sections around it still end
    where they did."""
    matches = list(_HEADER_RE.finditer(text))
    kept: list[str] = []
    last = 0
    for i, m in enumerate(matches):
        if _SECTION_HEADERS[m.group(1).strip().lower()] not in keys:
            continue
        kept.append(text[last:m.end()] + "\n")
        last = matches[i + 1].start() if i + 1 < len(matches) else len(text)
    kept.append(text[last:])
    return "".join(kept)


def signed_text(body: dict, keys: tuple[str, ...] = ("impression", "recommendation"), *,
                fallback_without: tuple[str, ...] = ()) -> str:
    """What the radiologist signed in the given sections of `report.body`, joined, for the rules
    that ask whether the report dealt with something (#179).

    When the report has none of the `keys` headers, the narrative is read through
    `scannable_text` instead, which leaves out INDICATION, HISTORY, TECHNIQUE and COMPARISON. A
    fhir2 `conclusion` is often the impression itself written as plain text, and MIMIC reports end
    it with a NOTIFICATION line. `split_sections` drops the text before the first header, so
    reading only the sections would say nothing was signed on a report that did the right thing.
    Every match of those section words is read as a header, as before #184: what this returns can
    silence a rule, so it must not grow when a section word sits inside a sentence.

    `fallback_without` names sections that the fallback leaves out as well, each whole, from its
    header to the next header. Two rules use it, for two reasons:

      * A FINDINGS section (#203). The fallback reads it, which is right for a rule that asks
        whether a next step was written down, wherever it was written. It is wrong for a rule that
        asks whether the report dealt with something: a FINDINGS line describes the patient, and it
        is not a conclusion. `anticoagulant-bleed-unaddressed` leaves it out.
      * The sections `scannable_text` already leaves out (#185). It drops only what is provably
        such a section's own text, which is its first sentence: a second sentence in a HISTORY is
        read. That doubt is settled the right way for a scan that must not miss a finding, and the
        wrong way for a gate that those words could open. `critical-comm-required` leaves them
        out whole.

    The text before the first header and every other section are still read, so a findings-only
    report that deals with the matter in a NOTIFICATION line still counts. A body with no headers
    at all is read whole either way.

    Known limit: a long report whose FINDINGS header was lost to fhir2's 1024-character cut has no
    FINDINGS section to leave out, and is read whole (#168 is about that cut).

    "" when one of the `keys` headers is there and empty, or when nothing is left to read.
    Sections are joined with a period so a negation in one cannot run into the next.
    """
    sections = body.get("sections") or {}
    if any(k in sections for k in keys):
        return ". ".join(sections[k] for k in keys if sections.get(k))
    text = body.get("text") or ""
    if fallback_without:
        text = _without_sections(text, fallback_without)
    return scannable_text(text, any_match_is_a_header=True)


def parse_report_body(text: str) -> dict:
    """Structure a report narrative into the `report.body` fields the rules match on. `present`
    marks that a narrative was actually parsed, so rules can stay inert (rather than fire on
    absence) when fhir2 gave us nothing."""
    stripped = (text or "").strip()
    if not stripped:
        return {"present": False, "text": "", "sections": {}, "laterality": None,
                "biradsAssessment": None, "breastDensity": None}
    return {
        "present": True,
        "text": stripped,
        "sections": split_sections(stripped),
        "laterality": detect_laterality(stripped),
        "biradsAssessment": parse_birads(stripped),
        "breastDensity": parse_breast_density(stripped),
    }
