"""LLM-authored impression prose (#77). Owner: Chaitra.

Prose ONLY: `impressionText` + `recommendations`. `criticalFlags` (and `structuredFindings`,
derived from it) stay a deterministic derivation from handler.py's keyword/negation scan --
never influenced by this module. That split is #78's whole point: criticality pages physicians
via CritCom and must stay auditable and testable without a model, so this file only ever
CONSUMES an already-computed `critical_flags` list -- it never derives or overrides one.

Config-gated + best-effort: unset IMPRESSION_LLM_BASE_URL/MODEL -> feature off, handler.py's
deterministic template is the default AND the fallback. ANY failure here -- network, timeout,
malformed output, a half-set misconfiguration, or prose that contradicts the confirmed critical
flags -- returns None rather than raising. The read must never be stranded on a hosting choice
the PI has not made yet.

The hosting is a config value -- base URL + model name. A local model (vLLM, Ollama) is asked in the
OpenAI chat-completions shape. The Gemini API is asked through radagent_common.gemini, which tells it
to store nothing (`store: false`), whichever of Google's addresses the base URL names.

Never logs prompt or response CONTENT -- only exception class/message text and HTTP status
codes, matching fhir_client.py's "host only, never the clinical text" logging discipline. The
malformed-output ValueErrors raised below carry deliberately content-free reason strings (which
check failed, e.g. "empty impressionText"), so logging their message is safe and is what makes a
malformed-vs-empty-vs-flag-mismatch rejection distinguishable in production logs.
"""
from __future__ import annotations
import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

from radagent_common import gemini
from radagent_common.negation import find_asserted_terms

from draft_sections import TEMPLATE, DraftReport, words

_log = logging.getLogger(__name__)
_warned_misconfigured = False

_DEFAULT_TIMEOUT_SECONDS = 12.0

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# An unfilled template placeholder the model left in the prose: "[patient name]", "[insert
# context]". Observed live at ~7% of normal-case drafts (2 of 30) against a local 3B model, and
# the pre-sign path writes impressionText STRAIGHT into the chart as a preliminary
# DiagnosticReport -- so the failure mode is a clinician reading "[patient name]" in a real
# record, on a study where nothing else looks wrong.
#
# SQUARE brackets only, and deliberately so:
#   * curly braces are legitimate prose here -- "Density measures 40 HU {sic}." is a pinned
#     acceptance (test_brace_inside_the_prose_does_not_unbalance_the_scan), so rejecting {...}
#     would break a documented case;
#   * angle brackets carry the comparison operators radiology actually writes ("nodule <5 mm"),
#     which a paired-span test would trip over.
# Square brackets survive that filter: impression prose does not use them, and both observed
# leaks were square. Same conservative bias as every other check in _parse_draft -- a false
# reject costs the deterministic template, a false accept reaches a chart.
_PLACEHOLDER = re.compile(r"\[[^\]]*\]")
# A side the draft states. Checked against the text the draft was grounded in, never asserted
# outright: post-sign the report conclusion usually DOES name a side, and that side may ride.
_LATERALITY = re.compile(r"\b(?:left|right|bilateral|bilaterally)\b", re.I)
# "left" and "right" also occur carrying NO anatomical claim at all -- "if left untreated",
# "the drain should be left in place", "recommend a chest tube right away". These are ordinary
# phrasing for exactly the recommendations this agent writes, and a bare word-anywhere scan
# rejected every draft containing one, silently costing the LLM draft for a sentence that never
# named a side. Stripped before the scan, on BOTH sides of the comparison -- an idiom in the
# grounding must not ground a real side either, or the carve-out becomes a hole.
#
# Deliberately a short, closed list rather than a general rule: anything NOT listed still
# rejects, which is the safe direction (a deterministic template, not a wrong side in a chart).
# "left unchanged" was taken out (#216): in a report it usually names the left side ("right
# effusion has decreased, left unchanged"). report-verification keeps a copy of this list in
# rules/report_body.py; keep the two in step.
_SIDE_IDIOM = re.compile(
    r"\bleft\s+(?:untreated|alone|open|undrained|in\s+(?:place|situ))\b"
    r"|\bright\s+away\b", re.I)


def _sides_stated_in(text: str) -> set[str]:
    """The sides `text` actually asserts, idioms removed. "bilaterally" folds onto "bilateral"."""
    return {m.group(0).lower().rstrip("ly")
            for m in _LATERALITY.finditer(_SIDE_IDIOM.sub(" ", text))}


def _is_plaintext_remote(base_url: str) -> bool:
    """Plaintext `http` to a non-loopback host: the transport that exposes anything sent on it."""
    parsed = urlparse(base_url)
    return parsed.scheme != "https" and (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS


def _egress_transport_is_secure(base_url: str) -> bool:
    """May we POST the report conclusion + EHR context to this LLM base URL (#77)?

    The request body carries clinical text -- the report conclusion and the EHR
    problems/labs summary -- to whatever IMPRESSION_LLM_BASE_URL names. Over plaintext `http` to a
    remote host that (plus any Authorization key) is exposed on the wire, and for MIMIC content
    that is a DUA problem. So mirror fhir_client's write guard exactly: refuse plaintext-remote
    UNLESS the target is loopback (local model / unit tests) or the deployment has accepted the risk
    on a trusted internal network via IMPRESSION_LLM_ALLOW_INSECURE. `https` is always fine. The
    truthy set matches FHIR2_ALLOW_INSECURE_WRITE so an operator's opt-in behaves identically here.
    """
    if not _is_plaintext_remote(base_url):
        return True  # https, or a loopback host
    return os.environ.get("IMPRESSION_LLM_ALLOW_INSECURE", "").strip().lower() in {"1", "true", "yes"}


def _reject_unflagged_critical_with_a_report() -> bool:
    """#141's open safety call, as a switch: may a draft WRITTEN FROM A REPORT assert a critical
    finding the flags do not contain?

    Without a report the answer is always no (see _parse_draft): the model was given the screening
    labels and the coded EHR summary, and neither can show it a finding of THIS study that the
    flags lack. With a report it can be right: the deterministic scan reads only the
    finding-bearing sections with a conservative matcher, so a finding the scan missed (an
    abbreviation, an unusual phrasing) may be one the model read correctly. Rejecting that draft
    puts the template's "No acute findings identified" in its place, so whether to reject is the
    PI's decision. Off (the default) keeps the draft and reports the count to the caller, which
    logs it with the study; the same truthy set as IMPRESSION_LLM_ALLOW_INSECURE turns the reject on.
    """
    return os.environ.get("IMPRESSION_LLM_REJECT_UNFLAGGED_CRITICAL", "").strip().lower() in {
        "1", "true", "yes"}


@dataclass(frozen=True)
class LLMDraft:
    impression_text: str
    recommendations: list[str]
    # #141: how many critical findings the prose asserts that the flags do not contain. Non-zero
    # only on a draft written from a report with the reject switch off; the caller logs it with the
    # study, because this module is never told which study it is drafting for.
    unflagged_critical: int = 0


def _timeout_seconds() -> float:
    raw = os.environ.get("IMPRESSION_LLM_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_TIMEOUT_SECONDS
    try:
        return float(raw)
    except ValueError:
        _log.warning(
            "IMPRESSION_LLM_TIMEOUT_SECONDS=%r is not a number; using the %.0fs default",
            raw, _DEFAULT_TIMEOUT_SECONDS,
        )
        return _DEFAULT_TIMEOUT_SECONDS


def _configured() -> tuple[str, str, str, float] | None:
    """(base_url, model, api_key, timeout), or None to fall back to the deterministic template.

    Unset (neither var) -> off, silently -- that's the default. Half-set -> a misconfiguration:
    warned ONCE (mirrors radagent_common.tracing's _warned_missing pattern) then treated as off,
    never raised -- this sits on the read path and must never strand it on a config typo."""
    base_url = os.environ.get("IMPRESSION_LLM_BASE_URL", "").strip()
    model = os.environ.get("IMPRESSION_LLM_MODEL", "").strip()
    if not base_url and not model:
        return None
    if bool(base_url) != bool(model):
        global _warned_misconfigured
        if not _warned_misconfigured:
            _warned_misconfigured = True
            _log.warning(
                "IMPRESSION_LLM_BASE_URL and IMPRESSION_LLM_MODEL must both be set; "
                "falling back to the deterministic template."
            )
        return None
    api_key = os.environ.get("IMPRESSION_LLM_API_KEY", "").strip()
    return base_url, model, api_key, _timeout_seconds()


def _labels_as_text(finding_labels: str | list[str] | tuple[str, ...] | set[str]) -> str:
    """`finding_labels` is a lowercased str today; #78 (in flight) changes its producer to return
    list[str]. This handler-side value is never touched by this module's caller (handler.py's
    scan block is #78's territory), so normalize defensively here instead of assuming either
    shape survives untouched across merge order."""
    if isinstance(finding_labels, str):
        return finding_labels
    return " ".join(str(v) for v in finding_labels if v)


def _finding_terms(finding_labels: str | list[str] | tuple[str, ...] | set[str]) -> list[str]:
    """Canonical pathology term per COMPLETE finding label, deduped, for the assertion check.

    A finding label reads "<Display>; screening signal only, not a read" (since #154; before it,
    "<Display> (screening p=0.65, raw 0.376 vs op 0.103); screening signal only, not a read").
    Only the leading display phrase names a pathology; everything after the first ";" or "(" is
    disclaimer or calibration detail no prose would ever repeat, so matching on the whole label
    would reject every draft. Split at whichever comes first and keep the head.

    Why this exists (found rehearsing #76 on the demo host, 2026-08-20): the prompt named only
    CRITICAL findings as authoritative, and effusion-detect is the first non-critical producer.
    A study whose only COMPLETE finding was a pleural effusion got the draft "No acute
    cardiopulmonary abnormality." -- written to the chart pre-sign, contradicting the finding that
    authorised the write. Reproduced on 5 of 5 effusion-only studies, one at p=0.77.
    """
    labels = [finding_labels] if isinstance(finding_labels, str) else list(finding_labels or [])
    terms: list[str] = []
    for label in labels:
        head = re.split(r"[(;]", str(label or ""), maxsplit=1)[0].strip().rstrip(".,;:").lower()
        if head and head not in terms:
            terms.append(head)
    return terms


def _summarize_ehr_context(ehr_context: dict) -> str:
    """An explicit allowlist -- never a blanket json.dumps(ehr_context). `contrastFlags` and
    `medicationFlags` are additionalProperties:true in contracts/skills/ehr.schema.json, so a raw
    dump would silently forward whatever a future EHR Assistant change adds there to an external
    endpoint, unreviewed.

    CODED entries only, for the same reason: fhir_client's projector (`_first_coding_value`)
    falls back to the CodeableConcept's free `text` for the display when no coding carries a
    code, so an UNCODED entry's display can be clinician-typed narrative -- which must not ride
    to an external endpoint ("a code is a code", the `_order_reason_codes` rule). When a code IS
    present the display is the coding's own terminology display, so it may travel.

    NAMED entries only, which is the other half and was learned the hard way. A code with no
    display used to fall back to the bare code, so the prompt said "Active problems: E11.9,
    M17.11" -- and a model asked for clinical prose does the only thing it can with that: it
    invents a name. Measured over the 25 CAD-positive cohort studies on the deployed model, 5 of
    25 drafts printed a raw ICD code into the impression and 2 attached an invented diagnosis to
    one: a haematological code came back as a liver laceration and a head-injury code as an
    unspecified abdominal injury. Dropping the unnamed entries took both to 0 of 25. This is
    not a model quirk and no model can do better: the name is simply not in the data, so ANY
    name is invented. It reached the prompt because the cohort ETL provisions
    problems from ICD-10 codes without display text (0 of 300 carry one), and this is a pre-sign
    path, so an invented comorbidity lands in a chart. The measured examples are deliberately
    described rather than quoted: a cohort subject's code list is patient data. Dropping a
    comorbidity costs an impression some context; inventing one puts a wrong diagnosis in front
    of a radiologist."""
    problems = ", ".join(
        p["display"] for p in ehr_context.get("activeProblems", [])
        if p and p.get("code") and p.get("display")
    )
    labs = ", ".join(
        f"{lab['display']}: {lab.get('value', '')} {lab.get('unit', '')}".strip()
        for lab in ehr_context.get("relevantLabs", []) if lab and lab.get("code")
        and lab.get("display")
    )
    parts = []
    if problems:
        parts.append(f"Active problems: {problems}.")
    if labs:
        parts.append(f"Relevant labs: {labs}.")
    return " ".join(parts)


_SYSTEM_PROMPT = (
    "You are drafting the prose portion of a radiology impression. You will be given the "
    "confirmed critical findings -- already decided by a separate deterministic process -- plus "
    "supporting context. Write natural clinical prose that is consistent with, and does not "
    "contradict or invent findings beyond, the confirmed critical findings and the conclusion "
    "text given. Respond with ONLY a JSON object of the shape "
    '{"impressionText": "...", "recommendations": ["...", "..."]} -- no markdown, no commentary. '
    # Said explicitly because the omission cost us the whole feature (#103): a normal study
    # warrants no recommendation, the model correctly returned [], and the parser threw the draft
    # away as malformed. Most of a screening cohort is normal, so most drafts were discarded.
    "recommendations may be an empty array when none are warranted; do not invent one. "
    # The mirror of that, learned in the same session: told only that empty was acceptable, the
    # model returned [] next to a confirmed pneumothorax, which the parser refuses (prose naming a
    # critical finding and advising nothing reads as reassurance) -- so the LLM path failed exactly
    # where it is most valuable. Ask for the action wherever one is load-bearing.
    "When confirmed critical findings are listed, at least one recommendation is REQUIRED. "
    # And the JSON itself has to survive json.loads: raw newlines and unescaped quotes inside the
    # string values were the other live failure ("Expecting ',' delimiter").
    "Both fields must be valid JSON strings: escape any double quote, and use no literal newlines "
    "inside a string. "
    # The pair for _PLACEHOLDER (#117). !159 added the parser reject after a live run left
    # "[patient name]" and "[insert context]" in 2 of 30 normal-case drafts; every other hard
    # reject in _parse_draft already had a prompt clause, and that one did not. Asking costs
    # nothing; re-asking costs a whole extra model call per leak, on the case (a normal study)
    # that is most of a screening cohort. Named literally because the model writes these when it
    # reaches for context it was never given -- the prompt carries no identifiers by design
    # (golden rule 2), so there is nothing to fill in and nothing to leave a blank for.
    "Never write a bracketed placeholder such as [patient name], [insert context] or [date]. "
    "You have no patient identifiers and need none: state only what the text above supports, "
    "and leave a detail out entirely rather than marking a blank to be filled in later. "
    # The three fabrications a pre-sign draft cannot carry, each measured on the deployed model
    # over the 25 CAD-positive cohort studies before this clause existed. They are listed
    # literally because the model does not invent at random: it fills the shapes a radiology
    # impression usually has -- an indication, an examination, a side -- and none of those
    # shapes is supplied here. A pre-sign draft has NO report, so there is even less to ground
    # it than the post-sign case, and it is the one that reaches the chart.
    #
    # 1. Symptoms and history: 9 of 25 wrote a presentation nobody supplied ("respiratory
    #    symptoms consistent with pneumothorax, including shortness of breath and chest pain").
    # 2. Confirmation: 24 of 25 called the screen "confirmed", and several named a source for
    #    it ("as confirmed by both the clinical examination and radiographic evidence"). The
    #    word comes from this prompt's own "Confirmed ... findings" labels, which exist so the
    #    model cannot negate a finding (#76 rehearsal) and are staying -- so the meaning has to
    #    be pinned instead of the word removed.
    # 3. Laterality: a side appeared on studies whose classifier has no laterality head at all,
    #    so left/right can only ever be a guess here.
    "State ONLY what the supplied text supports. Specifically: do not describe symptoms, a "
    "presentation, a clinical history or a physical examination -- none is given to you. Do not "
    "write that a finding was confirmed by an examination, by a clinician, or by anything other "
    "than the automated screening itself; where a finding is marked confirmed above, that means "
    "a screening tool reported it, not that it has been clinically verified. Do not state a "
    "side (left, right, bilateral) unless the text above states it."
)


# The impression of a sectioned pre-sign draft (#168). The model is now also given the header of the
# report and worked examples, and both are something to repeat: on #141 a model copied a finding out
# of a worked example into about half of its drafts. So each rule here has a check in _check_presign.
_PRESIGN_SYSTEM_PROMPT = _SYSTEM_PROMPT + (
    " This impression closes a draft report that is written before the radiologist has looked at the "
    "images. The header of that report is given too, so do not repeat it. Its indication is the "
    "question the study was ordered to answer: it is not a finding and not a history. The confirmed "
    "screening findings are all that is known about the images. Nothing looked for a normal region, "
    "and nothing compared this study with an earlier one, so do not write that anything is normal, "
    "clear, absent, new, unchanged, better or worse. Say that the findings come from automated "
    "screening, and never that anything confirmed them. These examples show the length and the "
    "phrasing. They are other studies: never take a finding from them.\n"
) + "\n".join(
    f"Confirmed AI screening findings: {example.findings}\n"
    + json.dumps({"impressionText": example.impression, "recommendations": example.recommendations})
    for example in TEMPLATE.impression_examples)

_NOTHING_CHECKED = re.compile(
    r"\b(?:no|not\s+(?:seen|present|identified|evident|detected)|without|free\s+of|absen\w+|negative|"
    r"normal|unremarkable|clear|intact|new|stable|unchanged|interval|prior|previous\w*|compar\w+|"
    r"increas\w+|decreas\w+|improv\w+|worsen\w+|progress\w+|resolv\w+|resolution|confirm\w*)\b", re.I)


def _check_presign(impression: str, draft: DraftReport) -> None:
    """Refuse a pre-sign impression that says more than the screening did. The radiologist has to
    accept each FINDINGS line that nothing read, but the impression carries no such mark. After a
    refusal the model is asked once more, and when that answer is refused too, the deterministic
    impression is used, which names the screening results and no more."""
    said = impression.lower()
    if _NOTHING_CHECKED.search(said):
        raise ValueError("pre-sign prose says something is normal, absent, changed or confirmed")
    if any(word in said for word in draft.unreported):
        raise ValueError("pre-sign prose names a finding no tool reported")
    if draft.header_words & words(said):
        raise ValueError("pre-sign prose repeats the header of the report")


def _build_prompt(*, conclusion: str, labels_text: str, critical_flags: list[dict],
                  finding_terms: list[str], ehr_summary: str) -> str:
    flag_labels = ", ".join(f["label"] for f in critical_flags if f.get("label")) or "none"
    lines = [
        f"Confirmed critical findings (authoritative, do not contradict): {flag_labels}",
        # The non-critical half of the same fact. Without this line a confirmed pleural effusion
        # arrived as unlabelled context under "critical findings: none" with no report conclusion,
        # and the model reasonably concluded the study was normal (#76 rehearsal, 2026-08-20).
        f"Confirmed AI screening findings (authoritative, do not contradict): "
        f"{', '.join(finding_terms) or 'none'}",
        f"Report conclusion: {conclusion or '(none available)'}",
        f"AI finding labels: {labels_text or '(none)'}",
    ]
    if finding_terms:
        lines.append(
            "At least one screening finding is confirmed, so the impression MUST name each of "
            "them as present. Do NOT write that the study is normal, and do NOT negate a "
            "confirmed finding."
        )
    if ehr_summary:
        lines.append(ehr_summary)
    if critical_flags:
        # Repeated per-request, not left to the system prompt alone: this is the case the parser
        # refuses outright, so it is worth spending a line on it where the findings are named.
        lines.append(
            "This study has confirmed critical findings, so recommendations must contain at "
            "least one concrete action."
        )
    return "\n".join(lines)


# The object the system prompt asks for. Gemini holds its answer to it. _parse_draft still checks all of
# it, because a local model is only asked for "a JSON object".
_DRAFT_SCHEMA = {
    "type": "object",
    "properties": {
        "impressionText": {"type": "string"},
        "recommendations": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["impressionText", "recommendations"],
}


async def _ask_model(base_url: str, model: str, api_key: str, timeout: float, prompt: str,
                     system_prompt: str) -> str:
    if gemini.is_gemini(base_url):
        return await gemini.generate(model=model, prompt=prompt, api_key=api_key, timeout=timeout,
                                     system=system_prompt, schema=_DRAFT_SCHEMA)
    return await _chat_completion(base_url, model, api_key, timeout, prompt, system_prompt)


async def _chat_completion(base_url: str, model: str, api_key: str, timeout: float, prompt: str,
                           system_prompt: str) -> str:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers=headers,
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.2,
                "response_format": {"type": "json_object"},
            },
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]


def _first_json_object(text: str) -> str:
    """The first balanced {...} run in `text`, or `text` unchanged when there is none.

    Backends decorate the object despite `response_format` (#103): a ```json fence, a leading
    "Here is the impression:", a trailing sentence after the closing brace. `json.loads` on the
    whole string then dies with "Extra data" and a perfectly good draft is discarded. Scanning to
    the matching brace keeps the object and ignores the decoration. String-aware, so a brace
    inside the prose (a measurement, a quoted snippet) cannot unbalance the scan.
    """
    start = text.find("{")
    if start < 0:
        return text
    depth = 0
    in_string = False
    escaped = False
    for i, ch in enumerate(text[start:], start):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return text


def _parse_draft(content: str, critical_flags: list[dict],
                 finding_terms: list[str] | None = None, grounding: str = "",
                 critical_keywords: Mapping[str, str] | None = None,
                 reject_unflagged_critical: bool = False,
                 presign: DraftReport | None = None) -> LLMDraft:
    """Raises on anything unusable; draft_impression() turns every raise into a None.

    `critical_keywords` is handler.py's keyword -> label table, the one criticalFlags is derived
    from. With it, prose asserting a critical finding the flags do not contain is rejected when
    `reject_unflagged_critical` is set, and otherwise counted on the returned draft (#141).
    Without it the check cannot run at all, which is why handler.py's passing it is pinned by a
    test of its own."""
    parsed = json.loads(_first_json_object(content.strip()))
    impression_text = parsed["impressionText"]
    recommendations = parsed["recommendations"]
    if not isinstance(impression_text, str) or not impression_text.strip():
        raise ValueError("empty impressionText")
    if not isinstance(recommendations, list) or not all(
        isinstance(r, str) and r.strip() for r in recommendations
    ):
        raise ValueError("malformed recommendations")
    # Prose the model never finished filling in (see _PLACEHOLDER). Recommendations are scanned
    # too, not just the impression: "Contact [ordering physician]" is the same defect one field
    # over, and the recommendations are what a reader is meant to act on.
    #
    # Must stay BELOW the shape check above, which is what guarantees every recommendation is a
    # str -- .search() on a non-str raises TypeError, which the caller's ladder does catch, but
    # the operator would then read the wrong reason for the fallback.
    if _PLACEHOLDER.search(impression_text) or any(_PLACEHOLDER.search(r) for r in recommendations):
        # Reason only, never the matched text: a placeholder sits INSIDE cohort-derived prose,
        # and this string is logged (see the module docstring's logging discipline).
        raise ValueError("unfilled placeholder in the drafted prose")
    # A SIDE the source text never gave. The prompt asks for this too, and asking was not enough:
    # measured on the deployed model over the 25 CAD-positive cohort studies, 3 of 25 pre-sign
    # drafts still wrote "A pneumothorax is present in the right lung" with no report, no side in
    # the context, and a classifier that has no laterality head to produce one. The rate went UP
    # as the prompt got cleaner, because the model fills the shapes an impression usually has and
    # a side is one of them. Same lesson as _PLACEHOLDER (#117/!159): a prompt clause is a
    # request, a parser reject is a guard, and the ones that matter get both.
    #
    # Grounded sides ride: post-sign the report conclusion routinely names one, and this rejects
    # only a side that appears in NEITHER the conclusion nor the context the model was given.
    # Conservative as ever -- a reject costs the deterministic template, which never states a
    # side it was not given.
    stated_sides = _sides_stated_in(impression_text)
    for recommendation in recommendations:
        stated_sides |= _sides_stated_in(recommendation)
    if stated_sides:
        if stated_sides - _sides_stated_in(grounding):
            # Reason only, never the prose: the same logging discipline as the placeholder reject.
            raise ValueError("prose states a side the source text does not")
    # An EMPTY list is legitimate and must stay that way (#103). A normal study warrants no
    # recommendation, the model says so by returning [], and requiring one here threw away the
    # draft for most of a screening cohort -- silently, since the fallback is by design. Where a
    # recommendation IS load-bearing, next to a confirmed critical flag, an empty list is still
    # refused: prose that names a critical finding and then advises nothing reads as reassurance.
    if critical_flags and not recommendations:
        raise ValueError("no recommendations alongside a confirmed critical flag")
    # Criticality is never the LLM's call (#78 owns that derivation) -- so the prose must ASSERT
    # every confirmed critical flag, checked with the SAME negation-aware, word-boundary matcher
    # as the #78 scanners. Two failure shapes a bare substring test waves through, both rejected
    # here: "No pneumothorax is identified." names the flag only to NEGATE it -- exactly the
    # reassuring-prose-next-to-a-real-finding case this check exists for -- and prose naming one
    # of two confirmed flags is silent about the other. A conservative reject falls back to the
    # deterministic template (same bias as #78: an over-flag is tolerated, a silent miss is not).
    # Verbatim label match stays deliberate: prose that says "PTX" for a "pneumothorax" flag is
    # rejected -- a false reject costs deterministic prose, a false accept could read as
    # reassuring next to a real finding.
    flag_labels = [f["label"].lower() for f in critical_flags if f.get("label")]
    if flag_labels:
        asserted = set(find_asserted_terms(impression_text, flag_labels))
        missing = [label for label in flag_labels if label not in asserted]
        if missing:
            raise ValueError(
                f"prose does not assert {len(missing)} of {len(flag_labels)} confirmed critical flag(s)")
    # The converse (#141): prose ASSERTING a critical finding the flags do not contain. The flags
    # are derived before the model runs, so such a draft changes no flag -- but its prose still
    # travels: pre-sign it is written to the RIS as the preliminary draft a radiologist reads, and
    # post-sign Report Verification's rules read it. Same scanner as the derivation, so "possible
    # pneumothorax" counts as asserted here exactly as it would there.
    #
    # BOTH spellings of each finding are scanned: the keyword the derivation looks for and the
    # label it reports. They differ ("infarct" -> "infarction", "tumor" -> "neoplasm"), and the
    # label is the word this module's own prompt shows the model, so it is the word a draft uses.
    # The table's blind spots stay blind here too: an inflection it does not spell ("embolus",
    # "ruptured") is seen by neither the derivation nor this check.
    #
    # impressionText only. A recommendation is advice, and the scanner reads ordinary next-step
    # advice ("CT to rule out pulmonary embolism") as asserting the finding it names, so scanning
    # recommendations would reject routine drafts for a sentence that states no finding.
    #
    # Whether to reject depends on what the model was given, which the caller decides. With no
    # report it had the screening labels, which the flags already came from, and the coded EHR
    # summary, which is history and not a finding of this study -- so an extra critical finding in
    # the impression was invented or lifted from that history, and the draft is rejected. With a
    # report, see _reject_unflagged_critical_with_a_report.
    #
    # The reject is conservative in the scanner's usual direction: a negative it does not
    # recognise ("Nothing to suggest pneumothorax.") reads as asserted and costs the LLM draft too.
    # Measured on 74 saved pre-sign drafts (a local llama3.2:3b over the 25 CAD-positive cohort
    # studies, three runs): none is refused by this check.
    unflagged: set[str] = set()
    if critical_keywords:
        label_of = {spelling.lower(): label.lower()
                    for keyword, label in critical_keywords.items() for spelling in (keyword, label)}
        unflagged = {label_of[term] for term in find_asserted_terms(impression_text, label_of, findings=True)}
        unflagged -= set(flag_labels)
        if unflagged and reject_unflagged_critical:
            # Count only, never the finding or the prose: the module's logging discipline.
            raise ValueError(
                f"prose asserts {len(unflagged)} critical finding(s) the flags do not contain")
    # The same rule for a CONFIRMED NON-CRITICAL finding. Criticality decides whether anything
    # pages; it does not decide whether the prose may contradict the model. A draft is only
    # written when some finding is COMPLETE, so prose that asserts normality next to one is the
    # reassuring-text-in-a-chart case, exactly as above -- and pre-sign it is written to the chart
    # before a radiologist has looked. Same negation-aware matcher, same conservative bias: a
    # reject costs the deterministic template, which recites the finding correctly.
    for term in finding_terms or []:
        if term not in set(find_asserted_terms(impression_text, [term])):
            raise ValueError("prose does not assert a confirmed screening finding")
    if presign is not None:
        _check_presign(impression_text, presign)
    return LLMDraft(
        impression_text=impression_text.strip(),
        recommendations=[r.strip() for r in recommendations],
        # Set only on a draft that passed every check, so the caller never counts one as kept that
        # a later check refused.
        unflagged_critical=len(unflagged),
    )


_ATTEMPTS = 0
_FALLBACKS = 0


def _note_fallback() -> None:
    """Count how often the LLM draft is discarded, and say so (#103).

    The fallback is safe by design, which is exactly why it needs a number: the feature can be
    configured, reach the model, and still be inert on nearly every study with nothing in the
    deployment looking wrong. #103 was 11 of 12 studies before anyone noticed. Counts only, no
    model output and no report text.
    """
    global _FALLBACKS
    _FALLBACKS += 1
    _log.warning(
        "impression LLM draft fell back to the deterministic template (%d of %d attempts since start)",
        _FALLBACKS, _ATTEMPTS,
    )


async def draft_impression(
    *, conclusion: str, finding_labels: str | list[str], critical_flags: list[dict], ehr_context: dict,
    critical_keywords: Mapping[str, str] | None = None, presign: DraftReport | None = None,
) -> LLMDraft | None:
    """The sole entry point. Returns None -- never raises -- when the LLM path is unset,
    misconfigured, or fails/produces something unusable for any reason; handler.py falls back to
    the deterministic template on None, exactly as it already does for a fhir2 fetch failure.

    `critical_keywords` is the table `critical_flags` was derived from (handler.py passes it), so
    the parser can check the prose against the same vocabulary (#141).

    `presign` is the report this impression closes, when it is a sectioned pre-sign draft (#168). The
    model is given its header and never a FINDINGS line."""
    config = _configured()
    if config is None:
        return None
    base_url, model, api_key, timeout = config
    global _ATTEMPTS
    _ATTEMPTS += 1

    # EVERYTHING from here sits under the never-raise ladder, the transport guard and prompt
    # build included: urlparse raises ValueError on a malformed base URL (e.g. a junk port), and
    # an unexpectedly-shaped ehr_context/critical_flags must degrade to the template exactly like
    # a network failure would -- this module's contract is None, never a raise, and relying on
    # handler.py's backstop to honour it would make that backstop load-bearing.
    try:
        # No clinical text (report conclusion + EHR context) over plaintext HTTP to a remote host
        # (#77). Best-effort like every other failure here: skip to the deterministic template
        # rather than raise, so a transport misconfiguration never strands the read -- but the
        # PHI never leaves.
        if not _egress_transport_is_secure(base_url):
            _log.warning(
                "impression LLM draft skipped: refusing to POST report + EHR context over plaintext "
                "HTTP to non-loopback host %s; use an https base URL, or set "
                "IMPRESSION_LLM_ALLOW_INSECURE=1 for a trusted internal network",
                urlparse(base_url).hostname,
            )
            _note_fallback()
            return None
        if _is_plaintext_remote(base_url):
            # Proceeding only because of the insecure opt-in; leave an audit trail of what rides
            # this hop in cleartext. Host only -- never the report or EHR content.
            _log.warning(
                "impression LLM draft proceeding over PLAINTEXT http to %s under "
                "IMPRESSION_LLM_ALLOW_INSECURE: report conclusion, EHR context, and the "
                "Authorization key (when set) are in cleartext on this hop",
                urlparse(base_url).hostname,
            )

        finding_terms = _finding_terms(finding_labels)
        # No report text means the model saw no finding of this study beyond the screening labels
        # (#141): a pre-sign draft, or a post-sign one whose conclusion fetch failed.
        reject_unflagged = not (conclusion or "").strip() or _reject_unflagged_critical_with_a_report()
        prompt = _build_prompt(
            conclusion=conclusion,
            labels_text=_labels_as_text(finding_labels),
            critical_flags=critical_flags,
            finding_terms=finding_terms,
            ehr_summary=_summarize_ehr_context(ehr_context),
        )
        # The header is not grounding: "right" in an indication must not let the prose state a side.
        checks = {"grounding": prompt, "critical_keywords": critical_keywords,
                  "reject_unflagged_critical": reject_unflagged, "presign": presign}
        system_prompt = _SYSTEM_PROMPT
        if presign is not None:
            prompt += (f"\nThe header of the draft report:\n{presign.header}\n"
                       "Automated screening is the only source. Do not write that anything is confirmed.")
            system_prompt = _PRESIGN_SYSTEM_PROMPT
        content = await _ask_model(base_url, model, api_key, timeout, prompt, system_prompt)
        try:
            return _parse_draft(content, critical_flags, finding_terms, **checks)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as first:
            # One retry, and only for a reply we could not use (#103). The model answered, so the
            # endpoint and the key are fine; it emitted a raw newline or an unescaped quote inside
            # a string, or skipped the recommendation a critical finding needs. Sampling is not
            # deterministic even at temperature 0.2, so asking again usually lands. Measured on
            # the demo host after the prompt hardening: 2 of 28 studies still failed to parse,
            # and each cost a real LLM impression.
            #
            # Deliberately NOT retried: transport failures. Those already cost the full timeout,
            # and this call sits in front of a radiologist's read -- a second timeout would double
            # the wait for prose that is advisory anyway.
            _log.warning("impression LLM draft malformed: %s: %s; retrying once",
                         first.__class__.__name__, first)
            content = await _ask_model(base_url, model, api_key, timeout, prompt, system_prompt)
            return _parse_draft(content, critical_flags, finding_terms, **checks)
    except (httpx.InvalidURL, httpx.UnsupportedProtocol) as e:
        _log.warning("impression LLM draft skipped: unusable IMPRESSION_LLM_BASE_URL (%s)", e.__class__.__name__)
    except httpx.HTTPStatusError as e:
        _log.warning("impression LLM draft failed: HTTP %s", e.response.status_code)
    except (httpx.TimeoutException, httpx.HTTPError) as e:
        _log.warning("impression LLM draft failed: %s", e.__class__.__name__)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        # e's message is safe to log: JSONDecodeError describes a syntax position, KeyError names
        # a missing key, and the ValueErrors raised in _parse_draft are hand-written, content-free
        # reason strings -- none of them carry model output or report text.
        _log.warning("impression LLM draft malformed: %s: %s", e.__class__.__name__, e)
    except Exception as e:  # noqa: BLE001 - never-raises backstop; this path is advisory only
        _log.warning("impression LLM draft unexpected failure: %s", e.__class__.__name__)
    _note_fallback()
    return None
