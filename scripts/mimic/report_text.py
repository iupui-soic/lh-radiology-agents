"""Report-body text helpers shared by the ETL seed path (load_cohort) and the ris-sign-bridge.

fhir2 validates DiagnosticReport.conclusion against a 1,024-char column; anything longer is a
422 and the whole write is lost (live-bisected 2026-08-04: 1024 -> 200, 1025 -> 422; and
presentedForm does not persist on this build). Both writers therefore clamp -- and both must clamp
in the SAME direction, or the seed and the sign disagree about which half of a long report
survives. A signed report's full text goes beside the clamped one (signed_text, #168); a seed's
does not.
"""
import html
import re

FHIR2_CONCLUSION_MAX = 1024

# A tag starts with a letter, `/` or `!` after the `<`. Dictated comparisons -- "effusion
# < 3 cm and > baseline" -- must never be eaten as a pseudo-tag, and the old any-char pattern
# (`<[^>]+>`) did exactly that whenever a later `>` existed in the sentence.
_TAG = re.compile(r"</?[A-Za-z!][^>]*>")

# The section whose LOSS is the #105 Class B defect. `conclusion` is the surface Verification
# parses and the flip-to-final rehearsal cues on, and three cohort studies reached the host with
# their impression gone -- head kept, tail dropped exactly at the header, whitespace collapsed.
# Nothing in this repo produces that shape (clamp_conclusion keeps the TAIL and never fires
# under the cap; strip_html deliberately never collapses runs), so the transform happened
# RIS-side -- which is precisely why the writer that projects RIS text has to check.
# CONCLUSION counts as an impression, the same fold report_body._SECTION_HEADERS applies.
_IMPRESSION_HEADER = re.compile(r"(?i)\b(?:impression|conclusion)[ \t]*:")


def has_impression(text: str) -> bool:
    """True when the narrative carries an IMPRESSION (or CONCLUSION) header."""
    return bool(_IMPRESSION_HEADER.search(text or ""))



def _untag(s: str, tag) -> str:
    """Every tag replaced by `tag` (a string, or a function of the match) and every entity
    unescaped, repeated until nothing changes. Bounded, not while-True, so a pathological body can
    never wedge the bridge."""
    text = s or ""
    for _ in range(4):  # depth 4 >> any real editor round-trip (the live case needed 2)
        stripped = html.unescape(_TAG.sub(tag, text))
        if stripped == text:
            break
        text = stripped
    return text


def strip_html(s: str) -> str:
    """Markup -> text, run to a FIXPOINT: strip tags, unescape entities, repeat until stable.

    One strip-then-unescape pass is not enough for what the RIS actually stores. TinyMCE
    re-encodes markup handed to it as text, so a pasted body reaches the radiology_report row
    double-encoded (`<p>&lt;p&gt;FINDINGS...`) -- and a single pass strips the outer tags,
    then UNESCAPES the inner ones back into literal `<p>`. That is how mangled conclusions
    reached fhir2 and parked a signed study at the verification gate (s56689183, 2026-08-09).

    Whitespace runs are deliberately never collapsed: the cohort forensics fingerprint
    stored-vs-manifest bodies on exactly that invariant.
    """
    return _untag(s, " ").strip()


# The tags that begin or end a line on the page. Every other tag sits inside one.
_LINE_TAG = re.compile(r"(?i)</?(?:p|br|div|li|ul|ol|h[1-6]|tr|table|blockquote|pre|hr)\b")


def html_to_lines(s: str) -> str:
    """`strip_html` with the line breaks kept, for the full text of a signed report (#168).

    `conclusion` stays the one line `strip_html` makes of it (#131). The full text has room for the
    lines the radiologist wrote, and the scanners read sections better with them. The words are the
    same, in the same order, and a test holds the two to that: `Fhir2Client` uses the full text only
    when `conclusion` is the end of it.
    """
    text = _untag(s, lambda tag: "\n" if _LINE_TAG.match(tag.group()) else " ")
    lines = [line.strip() for line in text.replace("\xa0", " ").splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def clamp_conclusion(text: str, limit: int = FHIR2_CONCLUSION_MAX,
                     reserve: int = 0) -> tuple[str, bool]:
    """Fit the report into fhir2's conclusion column without losing the sections the pipeline
    parses. Prefer dropping the preamble (wet read, history) by starting at FINDINGS; fall back
    to keeping the tail, because MIMIC reports end with IMPRESSION and verification (#42) and
    the flip-to-final rehearsal both need that section present.

    Returns (text, was_truncated): the caller owns the side effects of a cut (the sign-bridge
    prefixes its in-band marker and logs loudly; the ETL seed path does neither). `reserve`
    holds back marker room from the limit ONLY when truncation happens, so a body that already
    fits is never cut just to make space for a marker it doesn't need.
    """
    if len(text) <= limit:
        return text, False
    budget = limit - reserve
    i = text.find("FINDINGS")
    if i != -1 and len(text) - i <= budget:
        return text[i:], True
    return text[-budget:], True
