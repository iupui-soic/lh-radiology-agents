"""#140: may the radiologist's signed report clear a critical flag only the AI raised?

Off by default (option c, today's behaviour); IMPRESSION_SIGNED_NEGATION_CLEARS_AI_FLAG turns on
option (a). Kept in its own file so its setup cannot leak into test_handler.py's, and the reverse.
"""
import logging

import pytest

import handler
import llm_draft
from handler import handle
from radagent_common.validation import validate_skill_output

SAMPLE_CONTEXT = {
    "schemaVersion": "1.0.0",
    "workflowId": "wf_test",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc123", "modality": "DX",
              "studyDescription": "CHEST (PA AND LAT)"},
    "patient": {"fhirPatientId": "Patient/1"},
    "order": {"priority": "routine"},
    "meta": {"traceId": "trc_x", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
}


class _FakeFhir:
    """A fhir2 that is down: the conclusion fetch raises, as in an outage."""
    async def get_report_conclusion(self, report_id: str):
        raise RuntimeError("fhir2 down")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    # The LLM path may not leak in from the dev shell (conftest.py does the same for the switch).
    for k in ("IMPRESSION_LLM_BASE_URL", "IMPRESSION_LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    handler._FHIR = None
    handler.draft_impression = llm_draft.draft_impression
    yield
    handler._FHIR = None
    handler.draft_impression = llm_draft.draft_impression



_CLEARS = "IMPRESSION_SIGNED_NEGATION_CLEARS_AI_FLAG"
_PTX_LABEL = "Pneumothorax (screening p=0.91); screening signal only, not a read"
_PTX_AI = {"findings": [{"toolId": "pneumothorax-detect", "status": "COMPLETE", "label": _PTX_LABEL}]}
_PTX_FLAG = [{"label": "pneumothorax", "severity": "critical"}]


async def _post_sign(conclusion: str, ai_findings: dict = _PTX_AI) -> dict:
    out = await handle("impression.generate", {
        "studyContext": SAMPLE_CONTEXT, "report": {"conclusion": conclusion}, "aiFindings": ai_findings})
    validate_skill_output("impression.generate", out)
    return out


def _discordant(out: dict) -> list[str]:
    return [f["label"] for f in out["structuredFindings"] if f.get("severity") == "discordant"]


async def test_by_default_the_signed_negation_does_not_clear_the_ai_flag():
    """Option (c), today's behaviour, stays the default until the PI decides."""
    out = await _post_sign("No pneumothorax.")
    assert out["criticalFlags"] == _PTX_FLAG
    assert _discordant(out) == []


async def test_switched_on_a_signed_negation_clears_an_ai_only_flag(monkeypatch):
    """The #140 case: the AI says pneumothorax, the radiologist signs "No pneumothorax". With the
    switch on the signed read wins: no flag, so no sign-off hold and no Cat1 page -- and the case is
    kept as a discordant entry rather than disappearing."""
    monkeypatch.setenv(_CLEARS, "1")
    out = await _post_sign("No pneumothorax.")
    assert out["criticalFlags"] == []
    assert _discordant(out) == ["pneumothorax"]
    # The cleared screening label is not recited as a finding either.
    assert out["impressionText"] == "No acute findings identified. Clinical correlation recommended."


async def test_switched_on_a_report_that_asserts_the_finding_keeps_the_flag(monkeypatch):
    monkeypatch.setenv(_CLEARS, "1")
    out = await _post_sign("Small left apical pneumothorax.")
    assert out["criticalFlags"] == _PTX_FLAG
    assert _discordant(out) == []


async def test_switched_on_a_flag_the_report_scan_raised_is_never_cleared(monkeypatch):
    """Only an AI-only flag is a candidate. This switch is about the AI's flags; it must never
    overrule the report scan, even when the strict check would clear: here it clears everything."""
    monkeypatch.setenv(_CLEARS, "1")
    monkeypatch.setattr(handler, "_negated_by_report", lambda conclusion, keyword: True)
    out = await _post_sign("Small left apical pneumothorax.")
    assert out["criticalFlags"] == _PTX_FLAG
    assert _discordant(out) == []


async def test_switched_on_a_list_without_a_comma_before_its_last_item_clears_as_one_with_it(monkeypatch):
    """The flag scan read "A, B or C is seen" (no comma before "or") as asserting C, so this list kept
    the AI's flag where the same list with that comma cleared it. Both are the same negative."""
    monkeypatch.setenv(_CLEARS, "1")
    for conclusion in ("No focal consolidation, pleural effusion or pneumothorax is seen.",
                       "No focal consolidation, pleural effusion, or pneumothorax is seen."):
        out = await _post_sign(conclusion)
        assert out["criticalFlags"] == []
        assert _discordant(out) == ["pneumothorax"]


async def test_switched_on_a_section_word_inside_a_sentence_cannot_hide_the_finding(monkeypatch):
    """#184. "comparison -" inside a sentence was read as a header, and the flag scan stopped at
    it: it read only "No pneumothorax. Since the prior", so the switch cleared the AI's flag on a
    report that goes on to describe a large pneumothorax. Reproduced on main 1b8f3e5. The scan
    now reads the whole sentence and raises the flag itself, and a flag the report scan raised is
    never cleared."""
    monkeypatch.setenv(_CLEARS, "1")
    out = await _post_sign("IMPRESSION: No pneumothorax. "
                           "Since the prior comparison - new large right pneumothorax.")
    assert out["criticalFlags"] == _PTX_FLAG
    assert _discordant(out) == []


async def test_switched_on_silence_is_not_a_negation(monkeypatch):
    """A report that never names the finding has not rejected it."""
    monkeypatch.setenv(_CLEARS, "1")
    out = await _post_sign("Lungs are clear. Heart size is normal.")
    assert out["criticalFlags"] == _PTX_FLAG


async def test_switched_on_a_rule_out_is_a_question_not_a_negation(monkeypatch):
    """The shared scanner reads "rule out" as a negation cue (right for flagging); here it clears
    nothing. "Ruled out" is not a recognised sentence either, so it keeps the flag too."""
    monkeypatch.setenv(_CLEARS, "1")
    for conclusion in ("Rule out pneumothorax.", "R/O pneumothorax.", "Pneumothorax has been ruled out."):
        out = await _post_sign(conclusion)
        assert out["criticalFlags"] == _PTX_FLAG, conclusion


async def test_switched_on_only_the_negated_finding_is_cleared(monkeypatch):
    monkeypatch.setenv(_CLEARS, "1")
    ai = {"findings": [
        {"toolId": "pneumothorax-detect", "status": "COMPLETE", "label": _PTX_LABEL},
        {"toolId": "dissection-detect", "status": "COMPLETE", "label": "Aortic dissection (p=0.80)"},
    ]}
    out = await _post_sign("No pneumothorax.", ai)
    assert out["criticalFlags"] == [{"label": "aortic dissection", "severity": "critical"}]
    assert _discordant(out) == ["pneumothorax"]


async def test_switched_on_nothing_is_cleared_without_report_text(monkeypatch):
    """Pre-sign there is no signed read to defer to, and a failed conclusion fetch leaves no text."""
    monkeypatch.setenv(_CLEARS, "1")
    pre = await handle("impression.generate", {"studyContext": SAMPLE_CONTEXT, "aiFindings": _PTX_AI})
    assert pre["criticalFlags"] == _PTX_FLAG
    handler._FHIR = _FakeFhir()
    post = await handle("impression.generate", {
        "studyContext": SAMPLE_CONTEXT, "report": {"diagnosticReportId": "DiagnosticReport/1"},
        "aiFindings": _PTX_AI})
    assert post["criticalFlags"] == _PTX_FLAG


async def test_the_switch_accepts_only_the_documented_truthy_values(monkeypatch):
    for value in ("0", "false", "no", ""):
        monkeypatch.setenv(_CLEARS, value)
        assert (await _post_sign("No pneumothorax."))["criticalFlags"] == _PTX_FLAG, value
    for value in ("1", "true", " YES "):
        monkeypatch.setenv(_CLEARS, value)
        assert (await _post_sign("No pneumothorax."))["criticalFlags"] == [], value


async def test_switched_on_the_cleared_finding_never_reaches_the_draft(monkeypatch):
    """The LLM prompt calls every screening label a confirmed finding the prose MUST assert, so a
    cleared label left in would force the draft to contradict the signed report."""
    monkeypatch.setenv(_CLEARS, "1")
    seen = {}

    async def _spy(**kwargs):
        seen.update(kwargs)
        return None

    handler.draft_impression = _spy
    await _post_sign("No pneumothorax.")
    assert seen["critical_flags"] == []
    assert seen["finding_labels"] == []


# --- only a PLAIN negation clears ---------------------------------------------------------------
#
# A wrongly cleared flag silences a critical alert; a missed clear only leaves today's behaviour in
# place. So the rule recognises a few sentence shapes word for word and keeps the flag on everything
# else. These lists are its definition.

@pytest.mark.parametrize("conclusion", [
    "There is no pneumothorax.",
    "No evidence of pneumothorax.",
    "No radiographic evidence of a pneumothorax.",
    "No pleural effusion or pneumothorax.",
    "No focal consolidation, pleural effusion, or pneumothorax.",
    "No effusion, pneumothorax, or consolidation.",
    "No pleural effusion or pneumothorax is seen.",
    "No pneumothorax identified.",
    "No pleural effusion and no pneumothorax.",
    "No focal consolidation, no pleural effusion, and no pneumothorax.",
    "The lungs are clear without focal consolidation, pleural effusion, or pneumothorax.",
    "Negative for pneumothorax.",
    "No pneumothoraces.",
    "No\npneumothorax is seen.",                      # MIMIC-style hard wrap
    "1. No pneumothorax. 2. Heart size is normal.",    # a numbered impression
    "FINDINGS: Heart size is normal. No pneumothorax or pleural effusion. "
    "IMPRESSION: No acute cardiopulmonary process.",
    # The indication asks the question; the finding sections answer it.
    "INDICATION: Chest pain, evaluate for pneumothorax.\nFINDINGS: Lungs are clear.\n"
    "IMPRESSION: No pneumothorax.",
    "INDICATION: Status post line placement, rule out pneumothorax.\nFINDINGS: No pneumothorax.\n"
    "IMPRESSION: No pneumothorax.",
    # #184: a header at the start of a line, or after a full stop, ends a section in both readings.
    "INDICATION: Chest pain, evaluate for pneumothorax\nFINDINGS: No pneumothorax.",
    "FINDINGS: No pneumothorax. COMPARISON: Limited outside film.",
])
async def test_switched_on_a_plain_negation_clears(monkeypatch, conclusion):
    monkeypatch.setenv(_CLEARS, "1")
    out = await _post_sign(conclusion)
    assert out["criticalFlags"] == [], conclusion
    assert _discordant(out) == ["pneumothorax"]


@pytest.mark.parametrize("conclusion", [
    # The report ASSERTS the finding in a shape the flag scan reads as "not asserted", because the
    # negation cue governs the whole segment. These are why "mentioned and not asserted" cannot clear.
    "There is no mediastinal shift in the setting of a moderate right pneumothorax.",
    "No chest tube is present despite a moderate right pneumothorax.",
    "No evidence of tension physiology despite a large right pneumothorax.",
    "No rib fracture is identified to explain the left pneumothorax.",
    "No lung markings beyond the visceral pleural line at the left apex compatible with a small "
    "pneumothorax.",
    "No focal consolidation or large effusion with small right pneumothorax.",
    "No drain has been placed for the large left pneumothorax.",
    # A qualifier on the finding: only part of what the AI flagged is ruled out.
    "No large pneumothorax.",
    "No tension pneumothorax.",
    "No significant pneumothorax.",
    "No sizable pneumothorax is seen.",
    "No new pneumothorax.",
    "No enlarging pneumothorax.",
    "No apical pneumothorax.",
    "No definite pneumothorax.",
    "No obvious pneumothorax.",
    "No convincing evidence of pneumothorax.",
    "No large pleural effusion or pneumothorax.",     # the qualifier may cover both
    # A side: the screen has no laterality, so the other side is still open.
    "No left pneumothorax.",
    "No pneumothorax on the left.",
    # A limitation, a hedge or a question attached to the same statement.
    "No pneumothorax is seen, although evaluation is limited by patient rotation.",
    "No pneumothorax; evaluation of the apices is limited.",
    "No pneumothorax; a small apical one remains.",
    "No pneumothorax (supine film).",
    "No pneumothorax seen on this single supine view.",
    "Pneumothorax is not seen on this supine film.",
    "No pneumothorax?",
    "Unable to confirm that there is no pneumothorax.",
    # A label can scope the statement, and this check cannot read labels.
    "Lungs: No pneumothorax.",
    "Left lung: No pneumothorax. Right lung is collapsed.",
    # Doubt or a limitation voiced anywhere, even about something else or in a sentence of its own.
    "No pneumothorax is seen. A small apical one cannot be excluded.",
    "No pneumothorax. Cannot exclude a small apical component.",
    "No pneumothorax. A small effusion is not excluded.",
    "No pneumothorax. This has not been ruled out on the lateral view.",
    "No pneumothorax. Evaluation of the apices is limited by overlying hardware.",
    "No pneumothorax. Suboptimal inspiration.",
    "No pneumothorax. The left apex is obscured by the scapula.",
    "No pneumothorax. The apices are not well seen.",
    # Shapes that are true negatives but are not recognised; they keep today's behaviour.
    "The pneumothorax has resolved.",
    "Pneumothorax: None.",
    "No pneumothorax\nHeart size is normal.",          # no period, so not a sentence of its own
    # A list this check cannot read with certainty.
    "No chest tube, pneumothorax.",
    "No effusion, pneumothorax.",
    "No effusion and pneumothorax.",
    "No pneumothorax or left-sided effusion.",
    "No lung sliding or pneumothorax.",
    # One plain negation does not excuse another mention beside it.
    "No pneumothorax. No large pneumothorax.",
    "No pneumothorax. Small apical pneumothorax cannot be excluded.",
    "Possible tiny pneumothorax; no large pneumothorax.",
    "No left pneumothorax. Small right apical pneumothorax.",
    # The finding under another name.
    "Small left apical PTX. No pneumothorax.",
    "Moderate right hydropneumothorax with air-fluid level. No pneumothorax.",
    "No pneumothorax. Thin pleural line at the right apex.",
    "No pneumothorax. Deep sulcus sign on the left.",
    "No pneumothorax. Small residual apical air collection.",
    "No pneumothorax. Findings concerning for small right apical pleural air.",
    "No pneumothorax. Small right pneumo on the lateral view.",
    "No pneumothorax. A small amount of air in the pleural space on the right.",
    "No pneumothorax. Trace intrapleural air after the procedure.",
])
async def test_switched_on_anything_but_a_plain_negation_keeps_the_flag(monkeypatch, conclusion):
    monkeypatch.setenv(_CLEARS, "1")
    out = await _post_sign(conclusion)
    assert out["criticalFlags"] == _PTX_FLAG, conclusion
    assert _discordant(out) == []


@pytest.mark.parametrize("conclusion", [
    # The negation sits where the report states the question or the prior film, not this film.
    "INDICATION: No pneumothorax on the prior film. FINDINGS: Lungs are clear.",
    "INDICATION: Shortness of breath. No pneumothorax on the outside film.\nFINDINGS: Lungs are clear.\n"
    "IMPRESSION: No acute cardiopulmonary process.",
    "INDICATION: Shortness of breath. No pneumothorax.\nFINDINGS: Lungs are clear.",
    "COMPARISON: Chest radiograph 1 day prior. No pneumothorax.\nFINDINGS: Lungs are clear.\n"
    "IMPRESSION: No acute process.",
    "HISTORY: 65-year-old man with COPD. No pneumothorax on prior CT.\nFINDINGS: Hyperinflated lungs.",
    # Named outside the finding sections where the flag scan can see it: kept, even beside a plain
    # negative in the findings. (Conservative on purpose: that text is not provably the question.)
    "INDICATION: Line placement. Rule out pneumothorax.\nFINDINGS: No pneumothorax.",
    # The flag scan leaves such words out since #145. This check still reads them.
    "HISTORY: Line placement. Evaluate for pneumothorax.\nFINDINGS: No pneumothorax.",
    "HISTORY: Line placement. Prior PTX.\nFINDINGS: No pneumothorax.",
    "FINDINGS: No pneumothorax. IMPRESSION: No acute process. RECOMMENDATION: Repeat film in 4 hours "
    "to confirm no pneumothorax develops.",
    "No pneumothorax on the scout view. FINDINGS: No pneumothorax.",
    # A section that is not a finding section cannot supply the negative.
    "ADDENDUM: Reviewed with the clinical team. No pneumothorax.",
    "FINDINGS: Lungs are clear.\nNOTIFICATION: Discussed with the team. No pneumothorax.",
    "FINDINGS: Lungs are clear. RECOMMENDATION: Repeat film in 4 hours. No pneumothorax.",
    "INDICATION: Chest pain. No pneumothorax.",
    "History: trauma. No pneumothorax.",
])
async def test_switched_on_only_the_finding_sections_can_clear(monkeypatch, conclusion):
    monkeypatch.setenv(_CLEARS, "1")
    out = await _post_sign(conclusion)
    assert out["criticalFlags"] == _PTX_FLAG, conclusion
    assert _discordant(out) == []


async def test_switched_on_a_truncated_report_never_clears(monkeypatch):
    """fhir2 caps a conclusion at 1024 characters and the writers keep the tail, so what a long
    report said before the cut is unknown. The sign-bridge marks its cut; the seed path does not, so
    a body at the cap, or just under it, counts as cut."""
    monkeypatch.setenv(_CLEARS, "1")
    marked = ("[TRUNCATED BY ris-sign-bridge: fhir2 caps conclusion at 1024 chars; full text in RIS] "
              "the left. IMPRESSION: No pneumothorax.")
    assert (await _post_sign(marked))["criticalFlags"] == _PTX_FLAG

    def sized(length: int) -> str:
        body = "FINDINGS: No pneumothorax. "
        return body + "x" * (length - len(body) - 1) + "."

    threshold = handler._FHIR2_CONCLUSION_MAX - handler._NEAR_CAP
    assert len(sized(threshold)) == threshold
    assert (await _post_sign(sized(threshold - 1)))["criticalFlags"] == []
    assert (await _post_sign(sized(threshold)))["criticalFlags"] == _PTX_FLAG
    assert (await _post_sign(sized(handler._FHIR2_CONCLUSION_MAX)))["criticalFlags"] == _PTX_FLAG


@pytest.mark.parametrize("keyword, label, conclusion", [
    ("dissection", "Aortic dissection (p=0.80)", "No dissection."),
    ("hemorrhage", "Intracranial hemorrhage (p=0.90)", "No hemorrhage."),
    ("occlusion", "Vascular occlusion (p=0.80)", "No occlusion."),
    ("rupture", "Rupture (p=0.80)", "No rupture."),
    ("infarct", "Acute infarct (p=0.80)", "No infarct."),
    ("embolism", "Pulmonary embolism (p=0.80)", "No embolism."),
    ("fracture", "Rib fracture (p=0.80)", "No fracture."),
    ("mass", "Mass in the left upper lobe (p=0.88)", "No mass."),
    ("tumor", "Tumor (p=0.80)", "No tumor."),
])
async def test_switched_on_only_a_reviewed_finding_can_be_cleared(monkeypatch, keyword, label, conclusion):
    """Each finding has its own vocabulary of qualifiers and look-alikes ("No mass effect", "No
    saddle embolism"). Only pneumothorax has been reviewed; the rest keep today's behaviour."""
    monkeypatch.setenv(_CLEARS, "1")
    ai = {"findings": [{"toolId": "some-detect", "status": "COMPLETE", "label": label}]}
    out = await _post_sign(conclusion, ai)
    assert [f["label"] for f in out["criticalFlags"]] == [handler._CRITICAL_KEYWORDS[keyword]]
    assert _discordant(out) == []
    assert set(handler._CLEARABLE) == {"pneumothorax"}


async def test_switched_on_a_label_naming_a_second_finding_still_reaches_the_draft(monkeypatch):
    """One label, two findings, only one of them cleared: the label is still needed for the other."""
    monkeypatch.setenv(_CLEARS, "1")
    seen = {}

    async def _spy(**kwargs):
        seen.update(kwargs)
        return None

    handler.draft_impression = _spy
    label = "Pneumothorax with displaced rib fracture (screening p=0.80)"
    ai = {"findings": [{"toolId": "trauma-detect", "status": "COMPLETE", "label": label}]}
    out = await _post_sign("No pneumothorax.", ai)
    assert out["criticalFlags"] == [{"label": "fracture", "severity": "critical"}]
    assert _discordant(out) == ["pneumothorax"]
    assert seen["finding_labels"] == [label]


async def test_switched_on_a_clear_is_logged_with_the_study_and_never_the_report(monkeypatch, caplog):
    """Nothing displays the discordant entry yet, so this line is how an operator finds the study."""
    monkeypatch.setenv(_CLEARS, "1")
    with caplog.at_level(logging.WARNING, logger=handler.__name__):
        await _post_sign("Heart size is normal. No pneumothorax.")
    lines = [r.getMessage() for r in caplog.records if "#140" in r.getMessage()]
    assert len(lines) == 1
    assert SAMPLE_CONTEXT["workflowId"] in lines[0] and "1 AI-only" in lines[0]
    assert "Heart size" not in lines[0] and "pneumothorax" not in lines[0].lower()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=handler.__name__):
        await _post_sign("No large pneumothorax.")
    assert [r for r in caplog.records if "#140" in r.getMessage()] == []


# ---- #184: a section word inside a sentence ------------------------------------------------------

async def test_switched_on_the_issues_case_3_conclusion_keeps_the_flag(monkeypatch):
    """#184, the issue's conclusion word for word. On main 1b8f3e5 the cut at "comparison -" left
    the negated FINDINGS line as all the report said, and the switch cleared the AI's flag. The
    scan now reads the impression to its end and raises the flag itself."""
    monkeypatch.setenv(_CLEARS, "1")
    out = await _post_sign("FINDINGS: No pneumothorax.\n"
                           "IMPRESSION: No prior comparison - large right pneumothorax is present.")
    assert out["criticalFlags"] == _PTX_FLAG
    assert _discordant(out) == []


def _one_reading_clears(conclusion: str, anywhere: bool) -> bool:
    forms = handler._CLEARABLE["pneumothorax"]
    evidence = handler._finding_sections(conclusion, anywhere=anywhere)
    return handler._evidence_clears(evidence, handler.scannable_text(conclusion), forms)


@pytest.mark.parametrize("conclusion", [
    "IMPRESSION: No pneumothorax. Evaluation since the prior comparison - limited by rotation.",
    "IMPRESSION: No pneumothorax. Stable lines; comparison - limited by rotation.",
])
async def test_switched_on_a_section_word_inside_a_sentence_cannot_hide_a_doubt(monkeypatch,
                                                                               conclusion):
    """Read with a header counted wherever it matches, the impression ended at "comparison -", and
    the limitation after it went unread: the switch cleared the AI's flag, on main and on the first
    cut of #184. Read with a header counted only where a section can start (and a semicolon is not
    a full stop), the limitation is in the impression."""
    assert _one_reading_clears(conclusion, anywhere=True)      # the first reading alone would clear
    monkeypatch.setenv(_CLEARS, "1")
    out = await _post_sign(conclusion)
    assert out["criticalFlags"] == _PTX_FLAG
    assert _discordant(out) == []


async def test_switched_on_the_second_reading_never_clears_what_the_first_keeps(monkeypatch):
    """On one line with no full stop before it, the IMPRESSION header does not count in the second
    reading, and its limitation falls into the technique. The first reading sees it, and a flag is
    cleared only when both readings allow it."""
    conclusion = "FINDINGS: No pneumothorax. TECHNIQUE: portable IMPRESSION: limited study."
    assert _one_reading_clears(conclusion, anywhere=False)     # the second reading alone would clear
    monkeypatch.setenv(_CLEARS, "1")
    out = await _post_sign(conclusion)
    assert out["criticalFlags"] == _PTX_FLAG
    assert _discordant(out) == []


@pytest.mark.parametrize("conclusion, flag", [
    ("No midline shift, a hemorrhage or mass is present.", "intracranial hemorrhage"),
    ("No pleural effusion, possible pneumothorax or bulla is seen.", "pneumothorax"),
    ("No prior studies, pneumothorax or pneumomediastinum is seen.", "pneumothorax"),
    ("Study without contrast, pneumothorax or pneumomediastinum is present.", "pneumothorax"),
    ("No pleural effusion, pneumothorax or bulla may be present.", "pneumothorax"),
    ("No midline shift, hemorrhage or mass could be present.", "intracranial hemorrhage"),
    ("No pleural effusion, pneumothorax or pneumomediastinum still present.", "pneumothorax"),
    ("No prior CT, hemorrhage or mass is present.", "intracranial hemorrhage"),
    ("No IV contrast was given, pneumothorax or hemorrhage is seen.", "pneumothorax"),
    ("No priors, pneumothorax or pneumomediastinum is seen.", "pneumothorax"),
    ("No prior CXR, pneumothorax or pneumomediastinum is seen.", "pneumothorax"),
    ("No prior CT of the chest, hemorrhage or mass is present.", "intracranial hemorrhage"),
    ("No relevant prior studies, hemorrhage or mass is present.", "intracranial hemorrhage"),
    ("No contrast given, pneumothorax or hemorrhage is seen.", "pneumothorax"),
    ("No history provided, pneumothorax or hemorrhage is present.", "pneumothorax"),
    ("No pleural effusion, pneumothorax or bulla probably present.", "pneumothorax"),
    ("No pleural effusion, pneumothorax or bulla presumably present.", "pneumothorax"),
    ("No pleural effusion, pneumothorax or bulla must be present.", "pneumothorax"),
    ("No pleural effusion, pneumothorax or bulla however is seen.", "pneumothorax"),
    ("No pleural effusion, pneumothorax or perhaps bulla is seen.", "pneumothorax"),
    ("No midline shift, a hemorrhage and/or mass is seen.", "mass lesion"),
    ("No midline shift, the hemorrhage and/or mass is present.", "mass lesion"),
    ("No midline shift, a hemorrhage, mass or infarct is seen.", "mass lesion"),
    ("No midline shift, a hemorrhage, mass or infarct is seen.", "infarction"),
    ("No midline shift, multiple hemorrhages or infarcts are seen.", "intracranial hemorrhage"),
    ("No midline shift is seen, hemorrhage or mass is present.", "intracranial hemorrhage"),
    ("No midline shift, prior study not available, hemorrhage or mass is seen.", "intracranial hemorrhage"),
    ("No midline shift, four or five hemorrhages are seen.", "intracranial hemorrhage"),
    ("No midline shift, her known hemorrhage or mass is seen.", "intracranial hemorrhage"),
    ("No midline shift, ?hemorrhage or mass is seen.", "intracranial hemorrhage"),
    ("No pleural effusion, pneumothorax with or without hemorrhage is seen.", "pneumothorax"),
    ("No midline shift visible, hemorrhage or mass is present.", "intracranial hemorrhage"),
    ("No angiogram, hemorrhage or mass is seen.", "intracranial hemorrhage"),
    ("No midline shift, on the other hand, hemorrhage or mass is seen.", "intracranial hemorrhage"),
    ("No midline shift, in the interim hemorrhage or mass is seen.", "intracranial hemorrhage"),
    ("No pleural effusion, instead pneumothorax or bulla is seen.", "pneumothorax"),
])
async def test_a_finding_that_is_not_an_item_of_the_negated_list_keeps_its_flag(conclusion, flag):
    """The list reading (no comma before "or") dropped these report flags. An item that opens with
    "a" or holds a hedge word or an adverb is a new statement, in front of the closing verb too, and
    so is a finding after a cue whose own segment names the study, the comparison or the request
    ("no prior studies", "no priors", "without contrast", "no history provided"), not a finding. The
    new statement can also begin before the last items ("a hemorrhage and/or mass"), or right after
    a negative that its own verb has ended ("no midline shift is seen", "no midline shift visible").
    The "or" of "with or without" joins no items, and an aside ("on the other hand") or a linking word
    ("instead") in front of an item is no item."""
    out = await _post_sign(conclusion, {"findings": []})
    assert {"label": flag, "severity": "critical"} in out["criticalFlags"]


async def test_the_study_rule_adds_no_flag_outside_the_list_reading():
    """A limitation after "without contrast" names no finding: a normal report raises no pulmonary
    embolism flag, as on main."""
    out = await _post_sign("Study performed without contrast, limiting evaluation for pulmonary embolism. "
                           "No acute cardiopulmonary process.", {"findings": []})
    assert out["criticalFlags"] == []
