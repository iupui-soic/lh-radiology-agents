"""Verification contract test + a rule-firing assertion."""
import pytest

from handler import handle
from radagent_common.validation import validate_skill_output

SAMPLE_CONTEXT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_test",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc", "modality": "CT"},
    "patient": {"fhirPatientId": "Patient/1"}, "order": {},
    "meta": {"traceId": "t", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
}


async def test_clean_report_passes():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "impression": {"impressionText": "No acute findings.", "criticalFlags": [], "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert out["verificationStatus"] == "PASS"
    assert out["requiresHumanReview"] is False


async def test_critical_flag_fails_and_requires_review():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "impression": {"impressionText": "Tension pneumothorax.",
                       "criticalFlags": [{"label": "tension pneumothorax", "severity": "critical"}],
                       "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert out["verificationStatus"] == "FAIL"
    assert out["requiresHumanReview"] is True
    assert any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


async def test_critical_flag_with_documented_communication_passes():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "impression": {"impressionText": "Tiny right apical pneumothorax.",
                       "criticalFlags": [{"label": "pneumothorax", "severity": "critical"}],
                       "recommendations": []},
        "report": {"conclusion": "FINDINGS:\n\nTiny right apical pneumothorax.\n\n"
                                 "IMPRESSION:\n\nTiny right apical pneumothorax.\n\n"
                                 "NOTIFICATION: Findings were relayed by Dr. A to Dr. B "
                                 "by phone at 15:44 (0 minutes after discovery)."},
    })
    validate_skill_output("report.verify", out)
    assert not any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


async def test_critical_flag_without_documented_communication_fails():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "impression": {"impressionText": "Large left pneumothorax.",
                       "criticalFlags": [{"label": "pneumothorax", "severity": "critical"}],
                       "recommendations": []},
        "report": {"conclusion": "FINDINGS:\n\nLarge left pneumothorax.\n\n"
                                 "IMPRESSION:\n\nLarge left pneumothorax."},
    })
    validate_skill_output("report.verify", out)
    assert out["verificationStatus"] == "FAIL"
    assert any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


# --- evidence polarity (#92): each of these four bodies satisfied the keyword-only cut of the
#     rule. A negated, failed, promised, or anamnestic mention is NOT documentation. ------------

_CRITICAL_IMPRESSION = {"impressionText": "Large left pneumothorax.",
                        "criticalFlags": [{"label": "pneumothorax", "severity": "critical"}],
                        "recommendations": []}


async def _verify_body(conclusion: str) -> dict:
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "impression": _CRITICAL_IMPRESSION,
        "report": {"conclusion": conclusion},
    })
    validate_skill_output("report.verify", out)
    return out


async def test_negated_communication_is_not_evidence():
    out = await _verify_body("FINDINGS:\n\nLarge left pneumothorax.\n\n"
                             "IMPRESSION:\n\nLarge left pneumothorax. "
                             "The referring team was not notified.")
    assert any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


async def test_failed_communication_attempt_is_not_evidence():
    out = await _verify_body("IMPRESSION: Large left pneumothorax. "
                             "We were unable to reach the ordering physician by telephone.")
    assert any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


async def test_future_tense_communication_is_not_evidence():
    out = await _verify_body("IMPRESSION: Large left pneumothorax. "
                             "Findings will be communicated to the team.")
    assert any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


async def test_history_mention_cannot_satisfy_the_rule():
    out = await _verify_body("CLINICAL HISTORY: Family informed of biopsy plan last week.\n\n"
                             "FINDINGS:\n\nLarge left pneumothorax.\n\n"
                             "IMPRESSION:\n\nLarge left pneumothorax.")
    assert any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


async def test_failed_then_successful_communication_is_evidence():
    # The failed attempt and the successful call are separate clauses; the second one counts.
    out = await _verify_body("IMPRESSION: Large left pneumothorax.\n\n"
                             "NOTIFICATION: Unable to reach Dr. A; findings discussed with "
                             "covering physician Dr. B by telephone at 14:05.")
    assert not any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


# --- #185: bodies that went the wrong way on main. A false PASS opens the sign-off gate on a
#     critical result that nobody was told about, so those come first. Every body in the first
#     test passed before the change. -----------------------------------------------------------

@pytest.mark.parametrize("conclusion", [
    # "Communicating" and "communicates" are anatomy, not a call.
    "IMPRESSION: Anterior communicating artery aneurysm with diffuse subarachnoid hemorrhage.",
    "IMPRESSION: Communicating hydrocephalus with acute hemorrhage.",
    "IMPRESSION: Hemorrhagic cyst that communicates with the lateral ventricle.",
    # A label, a colon, and an answer that says no.
    "IMPRESSION: Tension pneumothorax. NOTIFICATION: Physician notified: No.",
    "IMPRESSION: Tension pneumothorax. Paged: no response.",
    "IMPRESSION: Tension pneumothorax. Telephone: unable to reach ordering physician.",
    "IMPRESSION: Tension pneumothorax. NOTIFICATION: Physician notified: None.",
    "IMPRESSION: Tension pneumothorax. Critical result communicated: N/A.",
    # The full stop of a title or an initial does not end the sentence.
    "IMPRESSION: Tension pneumothorax. Unable to reach Dr. Smith by telephone.",
    "IMPRESSION: Tension pneumothorax. Findings will be communicated to Dr. Smith by telephone.",
    "IMPRESSION: Tension pneumothorax. Could not reach Dr. A. Jones by phone.",
    "IMPRESSION: Tension pneumothorax. Unable to reach Prof. Lee or Mrs. Hall by phone.",
    # A history set off by a dash, in a body with no other header.
    "HISTORY - Family informed of biopsy plan last week.\nLarge left pneumothorax.",
])
async def test_a_body_that_documents_no_call_fails_the_gate(conclusion):
    out = await _verify_body(conclusion)
    assert out["verificationStatus"] == "FAIL"
    assert any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


@pytest.mark.parametrize("conclusion", [
    # One section's "no" voided the call documented in another. Both failed before.
    "NOTIFICATION: Ordering team notified\nIMPRESSION: No pleural effusion. Large pneumothorax.",
    "IMPRESSION: No pleural effusion. Large pneumothorax\nNOTIFICATION: Ordering team notified",
    # A plain conclusion with one trailing header lost everything before that header.
    "Acute right pneumothorax. Results communicated to Dr. Smith. COMPARISON: Prior CXR.",
    # The controls: these passed before and still do.
    "IMPRESSION: Tension pneumothorax. NOTIFICATION: Findings communicated to Dr. Smith by phone.",
    "IMPRESSION: Tension pneumothorax. NOTIFICATION: Physician notified: Yes, Dr. Smith at 10:30.",
    "IMPRESSION: Tension pneumothorax. Findings discussed with Dr. Smith by telephone at 14:05.",
    "Tension pneumothorax. Direct communication with Dr. Smith at 10:30.",
])
async def test_a_body_that_documents_the_call_opens_the_gate(conclusion):
    out = await _verify_body(conclusion)
    assert not any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


@pytest.mark.parametrize("conclusion", [
    "CLINICAL HISTORY: Fall. Family informed of the plan last week.\nLarge left pneumothorax.",
    "Large left pneumothorax. CLINICAL HISTORY: Fall. Family informed of the plan last week.",
    "TECHNIQUE: Portable. Team notified of the delay.\nCOMPARISON: None. Prior call relayed.",
])
async def test_a_history_is_left_out_whole_when_no_evidence_header_follows_it(conclusion):
    """These failed before, because a body with headers and no evidence section was not read at
    all. They are here so the fix for that keeps failing them: the shared `scannable_text` leaves
    out only a history's first sentence, and read through it the second sentence opened the gate."""
    out = await _verify_body(conclusion)
    assert any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


# --- KNOWN RESIDUALS of the evidence scan (#185), pinned so that a change to either is seen. ----

async def test_residual_the_anatomical_noun_communication_still_counts_as_evidence():
    """FALSE PASS residual, the direction that matters. "Communication" is what a result gets and
    also what two lumens have. It still counts, as it did before."""
    out = await _verify_body("IMPRESSION: Aortic dissection with a communication between the true "
                             "and false lumen.")
    # documented residual
    assert not any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


async def test_residual_a_no_in_the_same_sentence_as_the_call_over_gates():
    """FALSE FAIL residual, the tolerated direction. This one passed before, only because the full
    stop in "Dr." cut the sentence in two and the half with the call had no "no" in it."""
    out = await _verify_body("IMPRESSION: Large left pneumothorax, no effusion, discussed with "
                             "Dr. Smith by telephone.")
    # documented residual
    assert any(i["ruleId"] == "critical-comm-required" for i in out["issues"])


# --- empty-impression (#44): blank or absent impression text WARNs. Absent-fires-too is the
#     decided behavior (see the rule's description): for a safety net both states mean there is
#     no impression text to review, and WARN requests review without gating. ---------------------


async def test_empty_impression_text_warns():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "impression": {"impressionText": "", "criticalFlags": [], "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert out["verificationStatus"] == "WARN"
    assert out["requiresHumanReview"] is True
    assert any(i["ruleId"] == "empty-impression" for i in out["issues"])


async def test_absent_impression_input_also_warns():
    out = await handle("report.verify", {"studyContext": SAMPLE_CONTEXT})
    validate_skill_output("report.verify", out)
    assert any(i["ruleId"] == "empty-impression" for i in out["issues"])


async def test_normal_impression_text_does_not_warn():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "impression": {"impressionText": "No acute findings.", "criticalFlags": [], "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert not any(i["ruleId"] == "empty-impression" for i in out["issues"])


# --- report-body parsing feeds the PI rules (#22). An inline `conclusion` stands in for the fhir2
#     fetch so these stay hermetic (the handler prefers it over a network read). -----------------

def _rule_ids(out: dict) -> set[str]:
    return {i["ruleId"] for i in out["issues"]}


async def test_mammo_rules_fire_from_parsed_body():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "IMPRESSION: BI-RADS 4 suspicious mass, left breast."},
        "impression": {"impressionText": "Suspicious mass.", "criticalFlags": [], "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    ids = _rule_ids(out)
    assert "mammo-actionable-needs-followup" in ids  # BI-RADS 4 with no recommendation
    assert "mammo-density-stated" in ids             # mammo read with no density stated
    assert out["verificationStatus"] == "WARN"


async def test_out_of_range_birads_flagged():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "BI-RADS 7. Breast density C."},
        "impression": {"impressionText": "See report.", "criticalFlags": [], "recommendations": [{"text": "f/u"}]},
    })
    validate_skill_output("report.verify", out)
    assert "mammo-birads-code-valid" in _rule_ids(out)


async def test_laterality_mismatch_warns():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "Nodule seen in the right upper lobe."},
        "impression": {"impressionText": "Left upper lobe nodule; follow-up advised.",
                       "criticalFlags": [], "recommendations": [{"text": "CT in 3 months"}]},
    })
    validate_skill_output("report.verify", out)
    assert "laterality-consistency" in _rule_ids(out)


@pytest.mark.parametrize("conclusion, warns", [
    ("Moderate pneumothorax on the right.", True),
    ("Free air under the right hemidiaphragm.", True),
    ("Pneumoperitoneum.", True),
    ("Free intraperitoneal air.", True),
    ("Free gas under the diaphragm.", True),
    ("No free intraperitoneal air.", False),
    ("No free gas under the diaphragm.", False),
    ("No free air.", False),
    ("No pneumoperitoneum.", False),
    # #224: a hedge is doubt, not a negation, and a plain list still names nothing
    ("No pleural effusion, pneumothorax favored.", True),
    ("No midline shift, probably hemorrhage.", True),
    ("No pleural effusion, pneumothorax.", False),
    ("No pleural effusion, pneumothorax, or consolidation.", False),
    ("No apparent pneumothorax.", False),
    # a negated list with no comma before "or", and statements that begin before its last items
    ("No consolidation, pleural effusion or pneumothorax is seen.", False),
    ("No midline shift, a mass and/or hemorrhage is seen.", True),
    ("No midline shift, a mass, infarct or hemorrhage is seen.", True),
    ("No midline shift is seen, hemorrhage or mass is present.", True),
    ("No midline shift, on the other hand, hemorrhage or mass is seen.", True),
    # a negative about something else, and one about the finding itself
    ("No midline shift from the subdural hemorrhage.", True),
    ("No recurrence of the subdural hemorrhage.", False),
])
async def test_critical_in_body_but_unflagged_warns(conclusion, warns):
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": conclusion},
        "impression": {"impressionText": "Findings noted.", "criticalFlags": [], "recommendations": [{"text": "x"}]},
    })
    validate_skill_output("report.verify", out)
    assert ("critical-finding-unflagged" in _rule_ids(out)) == warns


@pytest.mark.parametrize("hedge", ["probably", "presumably", "presumed", "perhaps", "maybe", "apparent",
                                   "apparently", "potential", "potentially", "favor", "favoring"])
async def test_a_hedged_finding_after_a_negative_is_read_as_stated(hedge):
    """#224: these hedge words were missing from the shared scanner, so this rule read "No pleural
    effusion, probably pneumothorax." as one more negated item and did not warn."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": f"No pleural effusion, {hedge} pneumothorax."},
        "impression": {"impressionText": "Findings noted.", "criticalFlags": [], "recommendations": [{"text": "x"}]},
    })
    validate_skill_output("report.verify", out)
    assert "critical-finding-unflagged" in _rule_ids(out)


async def test_pertinent_negative_body_does_not_warn_or_fail():
    """#78 acceptance (verification side): a normal report of pertinent negatives must NOT trip the
    unflagged-critical WARN. Before the negation window, "No pneumothorax..." matched the term, and
    since the impression carried no flag, this rule WARNed on every normal study."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "IMPRESSION: No pneumothorax, pleural effusion, or focal consolidation."},
        "impression": {"impressionText": "No acute cardiopulmonary process.",
                       "criticalFlags": [], "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert "critical-finding-unflagged" not in _rule_ids(out)
    assert out["verificationStatus"] == "PASS"


async def test_indication_naming_the_suspicion_does_not_warn():
    """#78 regression (reproduced): the rule scanned the WHOLE narrative including the INDICATION section, so
    "evaluate for pneumothorax" re-flagged every normal study ordered to exclude it. The scan is
    scoped to the finding-bearing sections (falling back to full text only when no headers parse)."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("INDICATION: Chest pain, evaluate for pneumothorax.\n"
                                  "FINDINGS: Lungs are clear.\n"
                                  "IMPRESSION: No pneumothorax.")},
        "impression": {"impressionText": "No acute findings.", "criticalFlags": [], "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert "critical-finding-unflagged" not in _rule_ids(out)
    assert out["verificationStatus"] == "PASS"


async def test_a_finding_in_the_preheader_preamble_still_warns():
    """#78 regression (reproduced): report_body.split_sections drops text before the first header, so a
    finding dictated ahead of the headers went unscanned. The rule scans via the shared
    scannable_text, which keeps the preamble."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("Large right pneumothorax.\n"
                                  "COMPARISON: None available.\n"
                                  "IMPRESSION: No acute cardiopulmonary process.")},
        "impression": {"impressionText": "Stable.", "criticalFlags": [], "recommendations": [{"text": "x"}]},
    })
    validate_skill_output("report.verify", out)
    assert "critical-finding-unflagged" in _rule_ids(out)


async def test_a_stable_but_present_finding_in_the_body_still_warns():
    """#78 regression (reproduced false negative): "no significant change in the large
    pneumothorax" is standard dictation for a PRESENT finding -- the WARN must fire when the
    impression carries no flag."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "FINDINGS: No significant change in the large pneumothorax."},
        "impression": {"impressionText": "Stable.", "criticalFlags": [], "recommendations": [{"text": "x"}]},
    })
    validate_skill_output("report.verify", out)
    assert "critical-finding-unflagged" in _rule_ids(out)


async def test_findings_without_impression_warns():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "FINDINGS: Stable chest. No acute process.\nTECHNIQUE: PA and lateral."},
        "impression": {"impressionText": "Stable.", "criticalFlags": [], "recommendations": [{"text": "x"}]},
    })
    validate_skill_output("report.verify", out)
    assert "impression-section-present" in _rule_ids(out)


async def test_clean_report_with_narrative_still_passes():
    # A well-formed report body must not trip any rule (guards against false positives).
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "IMPRESSION: No acute cardiopulmonary process."},
        "impression": {"impressionText": "No acute findings.", "criticalFlags": [], "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert out["verificationStatus"] == "PASS"
    assert out["issues"] == []


# --- load-once (#96): report.verify must not re-read the rules directory or re-exec the custom
#     checks. The library is bound at import; these loaders exploding proves nothing calls them. --


async def test_verify_calls_do_not_reload_the_rule_library(monkeypatch):
    import rules.engine as engine

    def _must_not_be_called(*_a, **_k):
        raise AssertionError("report.verify re-read the rules directory (#96 regression)")

    monkeypatch.setattr(engine, "load_yaml_rules", _must_not_be_called)
    monkeypatch.setattr(engine, "load_custom_checks", _must_not_be_called)
    for _ in range(2):
        out = await handle("report.verify", {
            "studyContext": SAMPLE_CONTEXT,
            "impression": {"impressionText": "No acute findings.",
                           "criticalFlags": [], "recommendations": []},
        })
        validate_skill_output("report.verify", out)
        assert out["verificationStatus"] == "PASS"


# --- anticoagulant-bleed-unaddressed (#80): the medication packet reaching a verification rule. --
#     The three live rows this rule was built against, taken off the #68 cohort on 2026-08-23:
#     hemothorax + warfarin (fires), hematoma + enoxaparin (fires), and "bleed" on a patient with
#     no medications at all (silent). That third row is the negative control and it is the reason
#     the rule keys on the flag rather than on the finding alone.

_ANTICOAG = {"medicationFlags": {"onAnticoagulant": True}}
_NO_ANTICOAG = {"medicationFlags": {"onAnticoagulant": False}}

# The impression the pipeline really hands verification when there is no LLM draft and no critical
# flag: impression-generation's template fallback, which always carries a generic recommendation.
_TEMPLATE_IMPRESSION = {
    "impressionText": "No acute findings identified. Clinical correlation recommended.",
    "criticalFlags": [], "structuredFindings": [],
    "recommendations": [{"text": "Routine follow-up as clinically indicated."}],
}


async def test_bleed_on_an_anticoagulated_patient_warns():
    """Cohort row 1: hemothorax, patient on warfarin, report never mentions the drug."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "FINDINGS: Moderate right hemothorax."},
        "impression": {"impressionText": "Right hemothorax.", "criticalFlags": [],
                       "recommendations": [{"text": "Chest CT."}]},
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" in _rule_ids(out)
    assert out["verificationStatus"] == "WARN"


async def test_the_same_bleed_without_the_flag_is_silent():
    """Cohort row 3, the negative control: the same class of finding on a patient carrying no
    medications at all. Without the flag clause this rule would be critical-finding-unflagged with
    extra words, and it would fire here."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "FINDINGS: Moderate right hemothorax."},
        "impression": {"impressionText": "Right hemothorax.", "criticalFlags": [],
                       "recommendations": [{"text": "Chest CT."}]},
        "ehrContext": _NO_ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)


async def test_a_report_that_addresses_the_anticoagulant_is_silent():
    """The clause that keeps this rule off a working radiologist's back: once the signed
    recommendation raises the drug, the gap the rule exists to surface is closed."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("FINDINGS: Moderate right hemothorax.\n"
                                  "RECOMMENDATION: Hold anticoagulation and recheck INR.")},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)


async def test_the_drug_named_in_the_signed_impression_also_counts_as_addressed():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("FINDINGS: Left chest wall hematoma.\n"
                                  "IMPRESSION: Hematoma, likely related to enoxaparin.")},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)


async def test_a_bleed_behind_a_negative_about_something_else_warns():
    """The "no" denies the extravasation, not the hematoma."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "IMPRESSION: No active extravasation within the left thigh hematoma."},
        "impression": {"impressionText": "No active extravasation.", "criticalFlags": [], "recommendations": []},
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" in _rule_ids(out)


async def test_a_negated_bleed_does_not_warn():
    """Same negation discipline as #78: a pertinent negative is not a finding. Every MIMIC normal
    says something like this, so without the shared window the rule would fire across the cohort."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "IMPRESSION: No hemothorax or pleural effusion."},
        "impression": {"impressionText": "No acute cardiopulmonary process.",
                       "criticalFlags": [], "recommendations": []},
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)
    assert out["verificationStatus"] == "PASS"


async def test_an_indication_naming_the_bleed_as_the_question_does_not_warn():
    """The indication names the SUSPICION. "On warfarin, rule out bleed" is the exact phrasing an
    anticoagulated patient's order carries, so firing on it would WARN on every such study
    including the normals. Note what actually saves this one: the rule-out cue, inside the shared
    negation window. The section scoping is NOT load-bearing here, which is what the next test is
    for -- a mutation run proved this case alone passes with the scoping removed."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("INDICATION: On warfarin, rule out bleed.\n"
                                  "FINDINGS: Lungs are clear.\n"
                                  "IMPRESSION: No acute finding.")},
        "impression": {"impressionText": "No acute finding.", "criticalFlags": [],
                       "recommendations": []},
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)


async def test_a_bleed_asserted_only_in_the_history_does_not_warn():
    """The scoping half, isolated. A history that ASSERTS a past bleed carries no negation cue, so
    the negation window cannot suppress it and only scannable_text's section dropping can. This is
    the common anticoagulated follow-up: the patient bled, it was treated, today's film is clear.
    Without the scoping the rule WARNs on exactly the studies where the bleed is already known and
    managed, which is the noise that would get it switched off."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("HISTORY: Hemothorax, status post chest tube.\n"
                                  "FINDINGS: Lungs are clear.\n"
                                  "IMPRESSION: No acute finding.")},
        "impression": {"impressionText": "No acute finding.", "criticalFlags": [],
                       "recommendations": []},
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)


async def test_no_ehr_packet_at_all_is_silent():
    """ehrContext is optional in the skill payload and the EHR hop degrades to an empty packet on a
    fhir2 outage. A rule that fired on a missing flag would turn every outage into a WARN storm."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "FINDINGS: Moderate right hemothorax."},
        "impression": {"impressionText": "Right hemothorax.", "criticalFlags": [],
                       "recommendations": [{"text": "Chest CT."}]},
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)



# --- #180: the mammography rules on the wording real reports use. -----------------------------

async def test_density_stated_in_acr_words_raises_no_density_warning():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("FINDINGS: Heterogeneously dense breasts. No suspicious mass.\n"
                                  "IMPRESSION: Negative. BI-RADS 1.")},
        "impression": {"impressionText": "Negative.", "criticalFlags": [],
                       "recommendations": [{"text": "Annual screening."}]},
    })
    validate_skill_output("report.verify", out)
    assert "mammo-density-stated" not in _rule_ids(out)
    assert out["verificationStatus"] == "PASS"


async def test_a_birads_5_after_a_prior_birads_2_still_asks_for_follow_up():
    """The prior's BI-RADS 2 used to be read as this report's, which is not actionable, so a
    BI-RADS 5 with no recommendation went through silent."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("COMPARISON: Prior mammogram 2023, BI-RADS 2.\n"
                                  "FINDINGS: Spiculated mass, left breast. Extremely dense breasts.\n"
                                  "IMPRESSION: BI-RADS 5.")},
        "impression": {"impressionText": "Spiculated mass.", "criticalFlags": [],
                       "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert "mammo-actionable-needs-followup" in _rule_ids(out)
    assert "mammo-density-stated" not in _rule_ids(out)


async def test_a_birads_4_worded_as_new_from_the_prior_exam_still_asks_for_follow_up():
    """The prior skip used to drop this report's own assessment ("from the prior" precedes it),
    and all three mammography rules went silent on a BI-RADS 4."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("FINDINGS: Scattered fibroglandular densities.\n"
                                  "IMPRESSION: Suspicious mass, new from the prior exam, "
                                  "BI-RADS 4.")},
        "impression": {"impressionText": "Suspicious mass.", "criticalFlags": [],
                       "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert "mammo-actionable-needs-followup" in _rule_ids(out)


async def test_a_per_breast_birads_4_still_asks_for_follow_up():
    """The !235 review's regression: with the last assessment winning, the right breast's
    BI-RADS 1 hid the left breast's BI-RADS 4."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("FINDINGS: Irregular mass, left breast. Scattered fibroglandular "
                                  "density.\nIMPRESSION: Left breast: BI-RADS 4, suspicious. "
                                  "Right breast: BI-RADS 1, negative.")},
        "impression": {"impressionText": "Suspicious left breast mass.", "criticalFlags": [],
                       "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert "mammo-actionable-needs-followup" in _rule_ids(out)


# --- #179: "addressed" is judged on the signed report, never on the AI impression. -------------
#     The first test and the warfarin one below gave the wrong answer on main before the change.

_MAMMO_NO_FOLLOWUP = (
    "FINDINGS: Grouped pleomorphic calcifications, left breast, upper outer quadrant. "
    "ACR density C.\nIMPRESSION: BI-RADS 4. Suspicious calcifications."
)


async def test_an_actionable_birads_with_no_signed_recommendation_warns_under_the_template():
    """The template's generic "Routine follow-up as clinically indicated." used to count as the
    follow-up, so a BI-RADS 4 with no biopsy recommendation passed clean."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": _MAMMO_NO_FOLLOWUP},
        "impression": _TEMPLATE_IMPRESSION,
    })
    validate_skill_output("report.verify", out)
    issue = next(i for i in out["issues"] if i["ruleId"] == "mammo-actionable-needs-followup")
    assert issue["location"] == "report.body.sections.recommendation"
    assert out["verificationStatus"] == "WARN"


async def test_every_actionable_category_warns_without_a_signed_recommendation():
    for category in (0, 4, 5):
        out = await handle("report.verify", {
            "studyContext": SAMPLE_CONTEXT,
            "report": {"conclusion": (f"FINDINGS: Mass, right breast. ACR density B.\n"
                                      f"IMPRESSION: BI-RADS {category}.")},
            "impression": _TEMPLATE_IMPRESSION,
        })
        assert "mammo-actionable-needs-followup" in _rule_ids(out), category


async def test_a_signed_biopsy_recommendation_is_silent_when_the_draft_has_none():
    """An LLM draft can return recommendations: []. The radiologist recommended the biopsy, so
    there is nothing to warn about."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": _MAMMO_NO_FOLLOWUP + "\nRECOMMENDATION: Stereotactic biopsy."},
        "impression": {"impressionText": "Suspicious calcifications, left breast.",
                       "criticalFlags": [], "structuredFindings": [], "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert "mammo-actionable-needs-followup" not in _rule_ids(out)
    assert out["verificationStatus"] == "PASS"


async def test_a_recommendation_in_the_signed_impression_counts():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("FINDINGS: Asymmetry, right breast. ACR density B.\n"
                                  "IMPRESSION: BI-RADS 0. Recall for additional imaging.")},
        "impression": _TEMPLATE_IMPRESSION,
    })
    assert "mammo-actionable-needs-followup" not in _rule_ids(out)


async def test_an_unstructured_report_is_read_whole():
    """No headers at all: the whole narrative is what was signed."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "Spiculated mass, left breast. Density C. BI-RADS 5. Recommend biopsy."},
        "impression": {"impressionText": "Spiculated mass.", "criticalFlags": [],
                       "structuredFindings": [], "recommendations": []},
    })
    assert "mammo-actionable-needs-followup" not in _rule_ids(out)


async def test_a_negated_follow_up_is_not_a_recommendation():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("FINDINGS: Mass, right breast. ACR density B.\n"
                                  "IMPRESSION: BI-RADS 4. No follow-up needed.")},
        "impression": _TEMPLATE_IMPRESSION,
    })
    assert "mammo-actionable-needs-followup" in _rule_ids(out)


async def test_a_signed_impression_that_addresses_warfarin_is_silent_under_the_template():
    """The radiologist dealt with the drug in the IMPRESSION; the template impression never names
    it. This warned before #179, the opposite of what the rule promises."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("FINDINGS: Moderate right hemothorax.\n"
                                  "IMPRESSION: Moderate right hemothorax. Patient is on warfarin; "
                                  "recommend reversal and INR check.")},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)


@pytest.mark.parametrize("signed", [
    "IMPRESSION: Large right subdural hematoma.\nRECOMMENDATION: Urgent reversal.",
    "IMPRESSION: Large right subdural hematoma. Recommend reversing the agent.",
    "Large right subdural hematoma. Reversal was discussed with Dr. A. NOTIFICATION: Dr. A was called.",
])
async def test_a_signed_report_that_asks_for_reversal_is_silent(signed):
    """#179's third criterion: "reversal" addresses the drug without naming it. Each of these
    warned before."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": signed},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)


@pytest.mark.parametrize("signed", [
    "IMPRESSION: Prevertebral hematoma. Reversal of the normal cervical lordosis.",
    "IMPRESSION: Right subdural hematoma. Flow reversal in the left vertebral artery.",
    "IMPRESSION: Parenchymal hemorrhage. Reversed halo sign in the right upper lobe.",
    "IMPRESSION: Posterior reversible encephalopathy syndrome with parenchymal hemorrhage.",
])
async def test_the_other_meanings_of_reversal_do_not_count_as_addressed(signed):
    """The same word describes a spine, a vessel and a lung sign. None of them deals with the
    anticoagulant, so the rule still asks for a look."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": signed},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    assert "anticoagulant-bleed-unaddressed" in _rule_ids(out)


async def test_the_draft_naming_the_drug_does_not_stand_in_for_the_radiologist():
    """The other direction: the AI draft mentions anticoagulation, the signed report does not."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("FINDINGS: Moderate right hemothorax.\n"
                                  "IMPRESSION: Moderate right hemothorax.")},
        "impression": {"impressionText": "Right hemothorax.", "criticalFlags": [],
                       "structuredFindings": [],
                       "recommendations": [{"text": "Hold anticoagulation and recheck INR."}]},
        "ehrContext": _ANTICOAG,
    })
    issue = next(i for i in out["issues"] if i["ruleId"] == "anticoagulant-bleed-unaddressed")
    assert issue["location"] == "report.body.sections.impression"


async def test_the_drug_named_only_in_the_findings_does_not_count():
    """Only the IMPRESSION and RECOMMENDATION decide. A FINDINGS line that names the drug describes
    the patient; it is not the radiologist telling the reader what to do about it."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("FINDINGS: Moderate right hemothorax in a patient on apixaban.\n"
                                  "IMPRESSION: Moderate right hemothorax.")},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    assert "anticoagulant-bleed-unaddressed" in _rule_ids(out)


# --- #203: on a report with FINDINGS and no IMPRESSION, the findings text was read as the signed
#     conclusion. Decided by the PI on 2026-12-09: it does not count for the anticoagulant rule,
#     and it still counts for the mammography follow-up rule. -----------------------------------

@pytest.mark.parametrize("conclusion", [
    "FINDINGS: Moderate right hemothorax in a patient on apixaban.",      # silent before #203
    "FINDINGS: Moderate right hemothorax.",
    "FINDINGS: Moderate right hemothorax in a patient on apixaban.\nIMPRESSION: Hemothorax.",
    # The call is documented, the drug is still only described.
    "FINDINGS: Moderate right hemothorax in a patient on apixaban.\nNOTIFICATION: Dr. A was called.",
])
async def test_a_drug_named_only_in_a_findings_section_never_addresses_it(conclusion):
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": conclusion},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" in _rule_ids(out)


@pytest.mark.parametrize("conclusion", [
    # Findings-only, and the drug is dealt with outside FINDINGS.
    "FINDINGS: Moderate right hemothorax.\nNOTIFICATION: Dr. A was called and will hold apixaban.",
    "FINDINGS: Moderate right hemothorax. NOTIFICATION: Dr. A was called and will hold apixaban.",
    "Hold apixaban. FINDINGS: Moderate right hemothorax.",
    # No headers at all: the plain conclusion is the signed text, as #179 intended.
    "Moderate right hemothorax. Hold apixaban.",
])
async def test_a_report_without_an_impression_can_still_address_the_drug(conclusion):
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": conclusion},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)


@pytest.mark.parametrize("conclusion, warns", [
    ("FINDINGS: Suspicious mass in the left breast. Biopsy is recommended. BI-RADS 4.", False),
    ("FINDINGS: Suspicious mass in the left breast. BI-RADS 4.", True),
    ("FINDINGS: Suspicious mass in the left breast. No hematoma from the biopsy. BI-RADS 4.", True),
])
async def test_a_next_step_written_in_the_findings_still_counts_for_a_mammogram(conclusion, warns):
    """The other half of the decision: a recommendation is a recorded next step wherever it sits."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": conclusion},
        "impression": {"impressionText": "Suspicious mass.", "criticalFlags": [],
                       "structuredFindings": [], "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert ("mammo-actionable-needs-followup" in _rule_ids(out)) is warns


async def test_residual_a_second_indication_sentence_still_addresses_the_drug():
    """FALSE SILENCE residual, found while testing #203 and left as it is. On a report with no
    IMPRESSION, the fallback leaves out only the first sentence of the INDICATION, so a drug named
    in its second sentence is read as the radiologist dealing with it. Leaving the INDICATION out
    whole would close this, and would warn on a plain conclusion written under an INDICATION
    header, which is silent today. That trade is the rule owner's to make."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "INDICATION: Fall. On apixaban.\nFINDINGS: Moderate right hemothorax."},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    # documented residual
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)


# --- !234 review: a conclusion written as plain text, with one trailing header that is not
#     IMPRESSION or RECOMMENDATION, is still what the radiologist signed. All three warned at
#     110de8ed, because the text before the first header was dropped.

@pytest.mark.parametrize("conclusion", [
    "Large right subdural hematoma. Recommend holding warfarin. NOTIFICATION: Dr. A was called at 10:30.",
    "Acute subdural hemorrhage. Hold anticoagulation. COMPARISON: CT head 2026-01-01.",
])
async def test_a_plain_conclusion_with_a_trailing_header_addresses_the_anticoagulant(conclusion):
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": conclusion},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    validate_skill_output("report.verify", out)
    assert "anticoagulant-bleed-unaddressed" not in _rule_ids(out)


async def test_a_plain_conclusion_with_a_trailing_header_records_the_biopsy():
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("Suspicious mass, left breast. BI-RADS 4. Ultrasound-guided biopsy "
                                  "is recommended. NOTIFICATION: results given to patient.")},
        "impression": {"impressionText": "Suspicious mass.", "criticalFlags": [],
                       "structuredFindings": [], "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert "mammo-actionable-needs-followup" not in _rule_ids(out)


async def test_a_bleed_left_unaddressed_in_a_plain_conclusion_still_warns():
    """The fallback reads the narrative, so it has to keep catching the gap too. The drug named
    only in the INDICATION does not count: that section is left out."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("INDICATION: On apixaban, fall.\nLarge right subdural hematoma. "
                                  "NOTIFICATION: Dr. A was called at 10:30.")},
        "impression": _TEMPLATE_IMPRESSION,
        "ehrContext": _ANTICOAG,
    })
    assert "anticoagulant-bleed-unaddressed" in _rule_ids(out)


async def test_a_section_word_inside_a_sentence_cannot_silence_the_follow_up_warning():
    """#184. The flag scans read past "comparison -" inside a sentence; the text this rule looks in
    for a next step still ends there, as before. Read on, the prior's "biopsy" counted as a
    recommendation and the BI-RADS 4 went through silent."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": ("Suspicious mass in the left breast, enlarged since the prior "
                                  "comparison - biopsy in 2024 was benign. BI-RADS 4.")},
        "impression": {"impressionText": "Suspicious mass.", "criticalFlags": [],
                       "recommendations": []},
    })
    validate_skill_output("report.verify", out)
    assert "mammo-actionable-needs-followup" in _rule_ids(out)


# The four rows of #181, through the whole verify path. The first two are wrong-side drafts the
# rule exists for, which the old word-anywhere reading silenced. The last two must stay silent.
@pytest.mark.parametrize("conclusion, impression, warns", [
    ("FINDINGS: Large right pneumothorax. No left pleural effusion. "
     "IMPRESSION: Large right pneumothorax.", "Large left pneumothorax.", True),
    ("INDICATION: Left chest pain. FINDINGS: Right lower lobe consolidation. "
     "IMPRESSION: Right lower lobe pneumonia.", "Left lower lobe pneumonia.", True),
    ("FINDINGS: Right IJ catheter tip in the SVC. Left lower lobe atelectasis.",
     "Left basilar atelectasis.", False),
    ("FINDINGS: Right lower lobe consolidation. IMPRESSION: Right lower lobe pneumonia.",
     "Pneumonia. No left effusion.", False),
])
async def test_laterality_is_read_from_asserted_text(conclusion, impression, warns):
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": conclusion},
        "impression": {"impressionText": impression,
                       "criticalFlags": [], "recommendations": [{"text": "Clinical correlation"}]},
    })
    validate_skill_output("report.verify", out)
    assert ("laterality-consistency" in _rule_ids(out)) is warns


# The six shapes from the !292 review (#216), through the whole verify path, each with the
# impression that showed what it cost: three missed wrong-side drafts and three false WARNs.
@pytest.mark.parametrize("conclusion, impression, warns", [
    ("FINDINGS: No pneumothorax, right lower lobe consolidation.",
     "Left lower lobe pneumonia.", True),
    ("FINDINGS: No pneumothorax, left lower lobe consolidation. Right IJ line in place.",
     "Left lower lobe pneumonia.", False),
    ("FINDINGS: CT of the chest without contrast demonstrates a left lower lobe mass.",
     "Right lower lobe mass.", True),
    ("FINDINGS: No pneumothorax status post right chest tube placement. "
     "Left basilar atelectasis.", "Right chest tube in place without pneumothorax.", False),
    ("COMPARISON: None\nLarge right pneumothorax.", "Large left pneumothorax.", True),
    ("FINDINGS: Right pleural effusion has decreased, left unchanged.",
     "Left pleural effusion, unchanged.", False),
])
async def test_a_negation_does_not_take_a_side_from_another_finding(conclusion, impression, warns):
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": conclusion},
        "impression": {"impressionText": impression,
                       "criticalFlags": [], "recommendations": [{"text": "Clinical correlation"}]},
    })
    validate_skill_output("report.verify", out)
    assert ("laterality-consistency" in _rule_ids(out)) is warns


async def test_a_finding_after_a_bare_comparison_none_still_warns():
    """#216. "COMPARISON: None" with no full stop read as unfinished, so the next line was taken
    for the rest of the COMPARISON section and the pneumothorax on it was never scanned."""
    out = await handle("report.verify", {
        "studyContext": SAMPLE_CONTEXT,
        "report": {"conclusion": "COMPARISON: None\nLarge right pneumothorax."},
        "impression": {"impressionText": "Stable.", "criticalFlags": [], "recommendations": [{"text": "x"}]},
    })
    validate_skill_output("report.verify", out)
    assert "critical-finding-unflagged" in _rule_ids(out)
