"""Impression Generation handler — owner: Chaitra.

v1 returns a deterministic stub draft (no LLM call), but it now STRUCTURES from the report
content (issue #16): the `report` payload is the lean `ris.report.finalized` event
({diagnosticReportId, status, lastUpdatedCursor, ...}) and never carries narrative text inline
(Golden rule 2), so we read the report's `conclusion` from fhir2 by its id and scan it for
critical findings. The fetch is best-effort: if fhir2 is unreachable the draft degrades to "no
acute findings" rather than failing the post-sign safety-net.

Pre-sign (#26): before a report exists, `report` is omitted/empty, so the only signal available
is `aiFindings` (contracts/skills/interpretation.schema.json). Each COMPLETE finding's `label`
runs through the same negation-aware critical-term scan as the report conclusion — but every
signal is scanned SEPARATELY (the conclusion's finding-bearing sections, then each label on its
own, #78), so a pertinent negative in one signal can never silence a positive in another. (One
exception, off by default: #140's switch lets a plain negative in the SIGNED report clear a flag
that only an AI label raised; see `_negated_by_report`.)
STUBBED/ERROR labels are excluded: a STUBBED label may describe a NEGATIVE screen or a referral
code (not a model-asserted finding), and an ERROR label describes a failure -- only COMPLETE
labels assert findings. Post-sign, an aiFindings hit still surfaces even if the conclusion
text misses it. This keeps the handler's own I/O timing-agnostic: the orchestrator decides when to
call it, and writes a pre-sign draft into the RIS (#26).

Pre-sign, a chest radiograph also gets the report around the impression, as `sections` (#168, see
draft_sections.py).

Input  : { studyContext, report?, ehrContext?, aiFindings? }
Output : contracts/skills/impression.schema.json

#77: `impressionText`/`recommendations` prose is LLM-authored (llm_draft.py) when config-gated
on; `criticalFlags`/`structuredFindings` stay this deterministic keyword scan always -- criticality
is never the LLM's call (see #78).
"""
from __future__ import annotations
import logging
import os
import re

from radagent_common.draft_fields import field
from radagent_common.fhir_client import Fhir2Client
from radagent_common.negation import find_asserted_terms, scannable_text
from radagent_common.tracing import now_iso

import draft_sections
from llm_draft import draft_impression

AGENT_VERSION = "0.32.0"
_log = logging.getLogger(__name__)

# Read-only fhir2 client for report-content lookup (#16). Lazily built so importing this module
# has no side effect; tests/harness override `_FHIR` with a fake.
_FHIR: Fhir2Client | None = None


def _fhir() -> Fhir2Client:
    global _FHIR
    if _FHIR is None:
        _FHIR = Fhir2Client()
    return _FHIR


# Each keyword maps to its own correct clinical label. The shared matcher reads a keyword and its
# plural, and nothing longer, so every spelling needs its own line (#178: "infarct" does not read
# "infarction"). Spellings of one finding share a label, and `_labels` reports that label once.
_CRITICAL_KEYWORDS: dict[str, str] = {
    "dissection":  "aortic dissection",
    "pneumothorax": "pneumothorax",
    "free air": "free air",
    "free gas": "free air",
    "free intraperitoneal air": "pneumoperitoneum",
    "pneumoperitoneum": "pneumoperitoneum",
    "hemorrhage":  "intracranial hemorrhage",
    "haemorrhage": "intracranial hemorrhage",
    "occlusion":   "vascular occlusion",
    "rupture":     "rupture",
    "infarct":     "infarction",
    "infarction":  "infarction",
    "embolism":    "pulmonary embolism",
    "fracture":    "fracture",
    "mass":        "mass lesion",
    "tumor":       "neoplasm",
}


def _labels(keywords: set[str]) -> list[str]:
    """The labels of these keywords in table order, each once: "Acute infarct. The infarction ..." is
    one finding, and the alert to the ordering physician lists every flag."""
    return list(dict.fromkeys(label for keyword, label in _CRITICAL_KEYWORDS.items() if keyword in keywords))


def _named(labels: list[str]) -> str:
    """Every label, in the order given: "A", "A and B", "A, B and C" (#193)."""
    return labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]


# #140, OFF by default: may the radiologist's signed report clear a critical flag that only the AI
# raised? Today it cannot (each signal is scanned separately, #78), so an AI false positive the
# radiologist rejected ("No pneumothorax.") still holds the sign-off gate and then pages the
# ordering physician as Cat1. Whether the signed read should win is a PI decision (#140 lists the
# options); this switch is option (a), and unset keeps today's behaviour (option c).
_SIGNED_NEGATION_CLEARS_AI_FLAG = "IMPRESSION_SIGNED_NEGATION_CLEARS_AI_FLAG"


def _signed_negation_clears_ai_flag() -> bool:
    """Same truthy set as the LLM switches, so "0" or "false" never turns it on."""
    return os.environ.get(_SIGNED_NEGATION_CLEARS_AI_FLAG, "").strip().lower() in {"1", "true", "yes"}


# ---- which signed-report text may clear a flag (#140) -------------------------------------------
#
# The flag scan and this check need OPPOSITE biases. Flagging may over-flag, so the shared scanner
# resolves doubt toward "asserted" and scannable_text toward "scan it". Clearing silences a critical
# alert, so here doubt must KEEP the flag. "Mentioned and not asserted" is therefore not enough:
# "No large effusion with small right pneumothorax" reads as not asserted, because
# the cue governs its whole segment. A flag is cleared only when the report says the finding is
# absent in a sentence this code POSITIVELY RECOGNISES, word for word, and names it nowhere else.

# Reviewed findings only: keyword -> the word forms that name it. Every other finding keeps today's
# behaviour whatever the report says ("No mass effect" must never clear a mass).
_CLEARABLE = {"pneumothorax": re.compile(r"\b(?:pneumothorax|pneumothoraces)\b", re.I)}
# Other words a report uses for the same finding or for its signs on the film. One of them anywhere
# in the scanned text means the report discusses it in words this check cannot read: nothing clears.
_ALIASES = {"pneumothorax": re.compile(
    r"\b\w+pneumothora(?:x|ces)\b|\bptx\b|\bpneumo\b|\bpleural\s+(?:air|gas|line)\b|\bvisceral\s+pleura|"
    r"\bdeep\s+sulcus\b|\bair\s+collection|\b(?:air|gas)\s+(?:in|within)\s+the\s+pleural\b|\bintrapleural\b",
    re.I)}

# fhir2 caps a conclusion at 1024 characters, and both writers keep the TAIL of a longer report
# (scripts/mimic/report_text.py). Only the sign-bridge marks the cut, so a body at the cap, or just
# under it in case whitespace was trimmed at the cut, is treated as cut too. On a partial body
# "names it nowhere else" cannot be established.
_FHIR2_CONCLUSION_MAX = 1024
_NEAR_CAP = 64
_TRUNCATED = re.compile(r"\[TRUNCATED\b", re.I)

# The headers that end a section. Only the first three state what THIS film shows.
_SECTION_HEADER = re.compile(
    r"(?i)\b(clinical history|history|indication|technique|comparison|findings|impression|conclusion|"
    r"recommendations?|notification|addendum|examination|exam)(?:[ \t]*:|[ \t]+[-–—](?=[ \t]))")
_FINDING_SECTIONS = frozenset({"findings", "impression", "conclusion"})
# Only a period ends a sentence. A semicolon, a comma or a bracket does not: what follows it
# qualifies the same statement. Neither does a colon: the label in front of it can scope the
# statement ("Left lung: No pneumothorax."), and this check cannot read labels.
_SENTENCE_END = re.compile(r"\.(?=\s|$)")
# Doubt the radiologist put into words, about anything: something "cannot be excluded", or the
# study is "limited". This check cannot tell what the doubt is about ("No pneumothorax is seen. A
# small apical one cannot be excluded." names the finding once), so any of it keeps the flag.
_DOUBT = re.compile(
    r"\b(?:cannot|can\s?not|can't|could\s+not|not)\s+(?:be(?:en)?\s+)?(?:entirely\s+|completely\s+|fully\s+)?"
    r"(?:excluded?|ruled\s+out)\b|\bdifficult\s+to\s+exclude\b"
    r"|\b(?:limited|limitation|suboptimal|obscur\w*)\b"
    r"|\b(?:not\s+well|poorly)\s+(?:seen|evaluated|assessed|visuali[sz]ed)\b", re.I)

# A plain pertinent negative is a cue, a list of bare finding names, and at most "is seen".
_NEGATIVE_CUE = re.compile(
    r"^(?:there (?:is|are) )?no (?:(?:radiographic )?evidence (?:of|for) |signs? of )?"
    r"|^negative for "
    r"|^(?:the )?lungs are clear without (?:evidence of )?")
_SEEN_TAIL = re.compile(
    r" (?:(?:is|are|was|were) )?(?:seen|identified|present|noted|detected|demonstrated|visuali[sz]ed|"
    r"evident|appreciated|observed|found)$")
# Between two items: a comma, "or", "nor", or the cue repeated ("no effusion and no pneumothorax").
# A bare "and" is not accepted: "no effusion and pneumothorax" can be read both ways.
_LIST_JOIN = re.compile(r"( ?, ?(?:and no |no |or |nor )?| (?:or|nor|and no) )")
_ARTICLE = re.compile(r"^(?:a|an|any) ")
# What else may stand in the same negative list. An allow-list, so an unknown word keeps the flag:
# "no chest tube, pneumothorax" must not read as a list of two absent findings.
_CO_NEGATED = frozenset(item.strip() for item in """
    effusion | effusions | pleural effusion | pleural effusions
    | consolidation | consolidations | focal consolidation | focal consolidations
    | airspace consolidation | lobar consolidation | pneumonia | focal pneumonia
    | edema | pulmonary edema | congestion | vascular congestion | pulmonary vascular congestion
    | atelectasis | infiltrate | infiltrates | focal infiltrate | focal infiltrates
    | opacity | opacities | focal opacity | focal opacities | airspace opacity | airspace opacities
    | airspace disease | focal airspace disease
    | pneumomediastinum | pneumoperitoneum | free air | hemothorax | cardiomegaly
    | fracture | fractures | rib fracture | rib fractures | acute fracture | acute fractures
    | displaced rib fracture | displaced rib fractures
    | acute osseous abnormality | acute osseous abnormalities
    | mass | masses | nodule | nodules
""".replace("\n", " ").split("|"))


def _starts_a_section(conclusion: str, header: "re.Match[str]") -> bool:
    """Is the header where a section can start: at the start of the text or of a line, or after a
    full stop (#184)? Only a full stop, as in `_SENTENCE_END`."""
    before = conclusion[: header.start()].rstrip(" \t")
    return not before or before[-1] in "\n."


def _finding_sections(conclusion: str, *, anywhere: bool = True) -> str:
    """The text that states what this film shows: the FINDINGS / IMPRESSION / CONCLUSION bodies, or
    the whole text when it has no section header at all. "" when it has headers but none of those.

    `anywhere` counts a header wherever it matches. Without it a header counts only where a section
    can start, so a section word inside a sentence ("since the prior comparison - limited by
    rotation") does not cut the section short."""
    headers = [h for h in _SECTION_HEADER.finditer(conclusion)
               if anywhere or _starts_a_section(conclusion, h)]
    if not headers:
        return conclusion
    bodies = []
    for i, header in enumerate(headers):
        if header.group(1).lower() in _FINDING_SECTIONS:
            end = headers[i + 1].start() if i + 1 < len(headers) else len(conclusion)
            bodies.append(conclusion[header.end():end])
    return ". ".join(bodies)


def _plain_negative(sentence: str, forms: "re.Pattern[str]") -> bool:
    """Is this sentence, which names the finding, nothing but a pertinent negative naming it bare?

    Yes: "no pneumothorax", "no pleural effusion or pneumothorax is seen", "the lungs are clear
    without focal consolidation, pleural effusion, or pneumothorax". Anything else is not
    recognised, and not recognised keeps the flag: a qualifier ("no large pneumothorax"), a side, a
    trailing clause, a question mark, or a list item that is not on `_CO_NEGATED`."""
    cue = _NEGATIVE_CUE.match(sentence)
    if not cue:
        return False
    pieces = _LIST_JOIN.split(_SEEN_TAIL.sub("", sentence[cue.end():]))
    items, joins = [_ARTICLE.sub("", item) for item in pieces[0::2]], pieces[1::2]
    if joins and joins[-1].strip() == ",":
        return False                    # "no effusion, pneumothorax": not a list that ends in "or"
    return all(forms.fullmatch(item) or item in _CO_NEGATED for item in items)


def _negated_by_report(conclusion: str, keyword: str) -> bool:
    """Does the signed report plainly say this finding is absent, and say nothing else about it?

    Every condition must hold; failing any one keeps the flag:
      * the finding is on the reviewed list (`_CLEARABLE`);
      * the body is not cut short (see `_FHIR2_CONCLUSION_MAX`);
      * nothing the flag scan reads names it by another word (`_ALIASES`);
      * every place the flag scan can see its name is inside a finding section, so a mention in a
        recommendation, an addendum, a notification or loose text keeps the flag (the indication
        and the comparison state the question and the prior film, and the flag scan drops them);
      * the finding sections voice no doubt and no limitation, about anything (`_DOUBT`);
      * the finding sections name it at least once (silence is not a negation);
      * EVERY sentence there that names it is a plain pertinent negative (`_plain_negative`).

    The finding sections are read twice (#184): with a header counted wherever it matches, as
    before, and with one counted only where a section can start. In "IMPRESSION: No pneumothorax.
    Evaluation since the prior comparison - limited by rotation." the first reading ends the
    impression at "comparison -", and the limitation after it went unread. The last four
    conditions must hold in both readings, so the second can only keep a flag the first would
    clear, never clear one it keeps."""
    forms = _CLEARABLE.get(keyword)
    if forms is None:
        return False
    if _TRUNCATED.search(conclusion) or len(conclusion) >= _FHIR2_CONCLUSION_MAX - _NEAR_CAP:
        return False
    scanned = scannable_text(conclusion, keep_requests=True)
    if _ALIASES[keyword].search(scanned):
        return False
    return all(_evidence_clears(_finding_sections(conclusion, anywhere=anywhere), scanned, forms)
               for anywhere in (True, False))


def _evidence_clears(evidence: str, scanned: str, forms: "re.Pattern[str]") -> bool:
    """The conditions of `_negated_by_report` that read the finding sections, for one reading."""
    if len(forms.findall(scanned)) != len(forms.findall(evidence)):
        return False
    if _DOUBT.search(evidence):
        return False
    sentences = [" ".join(s.lower().split()) for s in _SENTENCE_END.split(evidence)]
    naming = [s for s in sentences if forms.search(s)]
    return bool(naming) and all(_plain_negative(s, forms) for s in naming)


async def _report_conclusion(report: dict) -> str:
    """The report narrative to structure from. An inline `conclusion` (M2 pre-sign draft, or a
    test) wins; otherwise fetch it from fhir2 by diagnosticReportId. Best-effort: a fhir2 miss or
    error yields "" so the safety-net still returns a valid draft."""
    inline = report.get("conclusion")
    if isinstance(inline, str) and inline.strip():
        return inline
    report_id = report.get("diagnosticReportId")
    if not report_id:
        return ""
    try:
        return await _fhir().get_report_conclusion(report_id) or ""
    except Exception:  # noqa: BLE001 - fhir2 down must not fail the post-sign impression
        _log.warning("fhir2 conclusion fetch failed for %s; drafting without critical detection", report_id)
        return ""


def _complete_finding_labels(ai_findings: dict) -> list[str]:
    """Labels of COMPLETE findings (#26), one entry per finding. STUBBED/ERROR labels are excluded:
    a STUBBED label may describe a NEGATIVE screen or a referral code (not a model-asserted finding)
    and an ERROR label a failure -- only COMPLETE labels assert findings. A LIST, not a joined
    string: each label is scanned on its own, so a negation cue in one tool's label
    ("No hemorrhage") can never bleed across and silence a positive term in the next tool's (#78)."""
    return [
        finding.get("label") or ""
        for finding in ai_findings.get("findings", [])
        if finding.get("status") == "COMPLETE"
    ]


async def handle(skill_id: str, payload: dict) -> dict:
    if skill_id != "impression.generate":
        raise ValueError(f"unexpected skill {skill_id}")

    ctx = payload["studyContext"]
    report = payload.get("report") or {}
    ai_findings = payload.get("aiFindings") or {}
    conclusion = await _report_conclusion(report)

    # Deterministically detect critical findings from whichever signal is available (pre-sign:
    # aiFindings only; post-sign: report conclusion, plus aiFindings if also passed forward).
    # Negation-aware (#78): a real NORMAL report is pertinent negatives ("No pneumothorax, effusion,
    # or consolidation"), and a bare keyword match flagged every one of them, FAILing verification
    # and parking the whole normal cohort at the sign-off gate. Three scan rules, each of which a
    # reproduced false flag or false silence forced:
    #   * only the finding-bearing SECTIONS of the narrative are scanned (scannable_text): the
    #     INDICATION names the suspicion ("evaluate for pneumothorax"), not a finding;
    #   * every signal is scanned SEPARATELY -- the conclusion and EACH finding label -- so a
    #     negation in one can never bleed across and silence a positive in another (the #140
    #     switch below is the one deliberate exception, and it is off by default);
    #   * word-boundary match, so "mass" never fires on "massive".
    finding_labels = _complete_finding_labels(ai_findings)
    report_scan = scannable_text(conclusion)
    report_hits = set(find_asserted_terms(report_scan, _CRITICAL_KEYWORDS, findings=True))
    label_hits = [set(find_asserted_terms(label, _CRITICAL_KEYWORDS)) for label in finding_labels]
    hits: set[str] = report_hits.union(*label_hits)
    # What screening reports beside the critical findings, such as an effusion.
    other_labels = [label for label, found in zip(finding_labels, label_hits) if label and not found]

    # #140 (off unless _SIGNED_NEGATION_CLEARS_AI_FLAG): post-sign, a flag only the AI raised is
    # cleared when the signed report plainly negates that finding. A flag the report scan itself
    # raised is never touched, and with no report text (pre-sign, or a failed fetch) there is no
    # negation to find, so nothing is cleared. Each cleared flag stays in structuredFindings as a
    # "discordant" entry and is logged with the workflow id; nothing displays that entry yet (#140
    # option b would).
    cleared: set[str] = set()
    if _signed_negation_clears_ai_flag():
        cleared = {keyword for keyword in set().union(*label_hits) - report_hits
                   if _negated_by_report(conclusion, keyword)}
        if cleared:
            # The workflow id and a count, never report text (the agent's logging discipline). The id
            # is what lets an operator find the study: nothing else displays a cleared flag yet.
            _log.warning("%s: signed report plainly negates %d AI-only critical flag(s); cleared "
                         "under %s (#140)", ctx["workflowId"], len(cleared),
                         _SIGNED_NEGATION_CLEARS_AI_FLAG)
        hits -= cleared
        # The screening label behind a cleared flag must not reach the draft either: the prompt would
        # call it a confirmed finding the prose MUST assert, and the template would recite it.
        finding_labels = [label for label, found in zip(finding_labels, label_hits)
                          if not (found and found <= cleared)]

    critical_flags = [{"label": label, "severity": "critical"} for label in _labels(hits)]

    # #168: no report means the radiologist has yet to write one, so draft the rest of it too.
    draft_report = None
    if not report:
        draft_report = await draft_sections.build(ctx, payload.get("ehrContext") or {}, {
            f["toolId"] for f in ai_findings.get("findings", []) if f.get("status") == "COMPLETE"})

    structured_findings = [
        {"label": flag["label"], "severity": flag["severity"]}
        for flag in critical_flags
    ] + [
        {"label": label, "severity": "discordant", "source": "ai-screening",
         "note": "AI screening finding that the signed report negates; critical flag cleared (#140)"}
        for label in _labels(cleared)
    ]

    # #77: LLM-authored prose when IMPRESSION_LLM_BASE_URL/MODEL are configured; unset (the
    # default) or ANY failure falls back to the deterministic template below. The try/except here
    # is a defense-in-depth backstop -- draft_impression() is contracted to never raise -- since
    # this is the one read-path call that must never strand a sign-off on the LLM hosting choice.
    try:
        llm_draft = await draft_impression(
            conclusion=conclusion,
            finding_labels=finding_labels,
            critical_flags=critical_flags,
            ehr_context=payload.get("ehrContext") or {},
            # The table the flags above came from, so the prose is checked against the same
            # vocabulary (#141): a draft asserting a critical finding the flags lack is refused
            # when it was written without a report, and counted when it was written from one.
            critical_keywords=_CRITICAL_KEYWORDS,
            presign=draft_report,
        )
    except Exception:  # noqa: BLE001 - advisory only; must never strand the read (#77)
        _log.warning("impression LLM draft raised unexpectedly; falling back to the template")
        llm_draft = None

    if llm_draft is not None and llm_draft.unflagged_critical:
        # #141's open PI call, made countable: the draft is kept, and this line is how the cases
        # are found for review. The workflow id and a count, never the finding or the prose.
        _log.warning(
            "%s: impression LLM draft asserts %d critical finding(s) the flags do not contain; kept "
            "because it was written from a report (IMPRESSION_LLM_REJECT_UNFLAGGED_CRITICAL=1 "
            "refuses it, #141)", ctx["workflowId"], llm_draft.unflagged_critical)

    if llm_draft is not None:
        impression = llm_draft.impression_text
        if not report:
            # #213: before the read, the model's impression is a line for the radiologist to accept,
            # like a FINDINGS line nothing read. _check_presign refuses what it can name; a size, a
            # severity or a diagnosis that no tool screens for gets past it, and without sections it
            # does not run. One line with one mark: square brackets become round ones, as in
            # draft_sections._sentence.
            impression = field(" ".join(impression.replace("[", "(").replace("]", ")").split()))
        recommendations = [{"text": r} for r in llm_draft.recommendations]
    elif critical_flags:
        # Every flag, in the order they are held (#193). Naming the first alone left a second
        # critical finding out of the text that is shown, and that pre-sign is offered into the RIS.
        impression = (
            f"Findings are consistent with {_named([flag['label'] for flag in critical_flags])}. "
            "Urgent clinical correlation and appropriate follow-up recommended."
        )
        if other_labels:
            # After the urgent wording, which stays first and word for word the same. Without this
            # an effusion that fired together with a pneumothorax was not in the impression at all.
            impression += f" AI screening finding: {'; '.join(other_labels)}."
        recommendations = [{"text": "Urgent clinical consultation recommended."}]
    elif finding_labels:
        # A COMPLETE screening finding whose label carries no critical keyword (the first such
        # producer is interpretation's effusion-detect). The constant negative below would be
        # plainly false here -- "No acute findings identified" for a study a model just flagged,
        # and pre-sign that text is WRITTEN to the chart -- so recite the screening labels
        # instead. Non-critical stays non-critical: criticalFlags is empty, so nothing pages and
        # sign-off does not escalate; this branch only fixes what the draft SAYS.
        impression = (
            "AI screening finding: " + "; ".join(finding_labels) + ". "
            "Clinical correlation recommended."
        )
        recommendations = [{"text": "Clinical correlation recommended."}]
    else:
        impression = "No acute findings identified. Clinical correlation recommended."
        recommendations = [{"text": "Routine follow-up as clinically indicated."}]

    return {
        "schemaVersion": "1.1.0",   # 1.1.0: the optional `sections` (#168)
        "workflowId": ctx["workflowId"],
        "impressionText": impression,
        **({"sections": draft_report.sections} if draft_report else {}),
        "structuredFindings": structured_findings,
        "recommendations": recommendations,
        "criticalFlags": critical_flags,
        "agentVersion": AGENT_VERSION,
        "generatedAt": now_iso(),
    }
