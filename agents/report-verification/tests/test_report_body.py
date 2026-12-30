"""Unit tests for the report-body parser (issue #22)."""
import pytest

from rules.report_body import (
    detect_laterality, parse_birads, parse_breast_density, parse_report_body, signed_text,
    split_sections,
)


def test_detect_laterality():
    assert detect_laterality("Left breast mass.") == "left"
    assert detect_laterality("Right lower lobe opacity.") == "right"
    assert detect_laterality("Bilateral pleural effusions.") == "bilateral"
    assert detect_laterality("Left and right kidneys normal.") == "bilateral"
    assert detect_laterality("No side stated.") is None
    assert detect_laterality("") is None


@pytest.mark.parametrize("text, side", [
    # #181: a negated side names no side.
    ("Large right pneumothorax. No left pleural effusion.", "right"),
    ("Pneumonia. No left effusion.", None),
    ("No left or right pneumothorax.", None),
    ("Left lower lobe consolidation without right-sided involvement.", "left"),
    # #181: INDICATION, HISTORY, COMPARISON and TECHNIQUE are why and how, not what was found.
    ("INDICATION: Left chest pain.\nFINDINGS: Right lower lobe consolidation.", "right"),
    ("REASON FOR EXAM: Left chest pain.\nFINDINGS: Right lower lobe consolidation.", "right"),    # (#145)
    ("HISTORY: Right mastectomy.\nFINDINGS: Left breast mass.", "left"),
    ("COMPARISON: Left rib fracture on the prior.\nFINDINGS: Right apical pneumothorax.", "right"),
    ("INDICATION: Left chest pain.\nFINDINGS: No acute process.", None),
    # Both sides asserted is still bilateral, so a report that involves both stays silent.
    ("FINDINGS: Right lower lobe consolidation. Left pleural effusion.", "bilateral"),
    ("FINDINGS: Right IJ catheter tip in the SVC. Left lower lobe atelectasis.", "bilateral"),
    # The 2026-12-08 audit inputs (#181 comment).
    ("Calcifications bilaterally.", "bilateral"),
    ("The lesion was left untreated.", None),
    ("Recommend biopsy right away.", None),
    ("Right chest tube left in place.", "right"),
    ("Left breast mass, recommend biopsy right away.", "left"),
])
def test_detect_laterality_reads_only_asserted_sides(text, side):
    assert detect_laterality(text) == side


def test_split_sections():
    text = "TECHNIQUE: PA and lateral.\nFINDINGS: Clear lungs.\nIMPRESSION: Normal chest."
    s = split_sections(text)
    assert s["technique"] == "PA and lateral."
    assert s["findings"] == "Clear lungs."
    assert s["impression"] == "Normal chest."


def test_conclusion_header_folds_into_impression():
    assert split_sections("CONCLUSION: No acute disease.")["impression"] == "No acute disease."


def test_no_headers_yields_no_sections():
    assert split_sections("Just a single sentence with no headers.") == {}


def test_parse_birads_including_out_of_range():
    assert parse_birads("BI-RADS 4") == 4
    assert parse_birads("BIRADS category 0") == 0
    assert parse_birads("ACR BI-RADS: 4a") == 4
    assert parse_birads("ACR BI-RADS 7") == 7  # out-of-range value preserved for the validity rule
    assert parse_birads("no assessment") is None


def test_parse_breast_density():
    assert parse_breast_density("ACR density C") == "C"
    assert parse_breast_density("Breast density: b") == "B"
    assert parse_breast_density("ACR (D)") == "D"
    assert parse_breast_density("No density stated.") is None


def test_parse_report_body_present_and_fields():
    empty = parse_report_body("   ")
    assert empty["present"] is False and empty["laterality"] is None

    body = parse_report_body("IMPRESSION: BI-RADS 4 mass, left breast. ACR density B.")
    assert body["present"] is True
    assert body["laterality"] == "left"
    assert body["biradsAssessment"] == 4
    assert body["breastDensity"] == "B"
    assert body["sections"]["impression"].startswith("BI-RADS 4")



# --- #180: the written forms real mammography reports use. Each row is one from the issue, run
#     on main before the change; every one of them parsed wrong there.

@pytest.mark.parametrize("text, expected", [
    ("The breasts are heterogeneously dense.", "C"),
    ("The breasts are extremely dense.", "D"),
    ("Scattered areas of fibroglandular density.", "B"),
    ("The breasts are almost entirely fatty.", "A"),
    ("Breast composition: c", "C"),
    ("There is a focal density a few cm behind the nipple.", None),
])
def test_parse_breast_density_acr_wording(text, expected):
    assert parse_breast_density(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("BI-RADS final assessment category: 4", 4),
    ("BI-RADS\u00ae 4", 4),
    ("COMPARISON: Prior mammogram 2023, BI-RADS 2. IMPRESSION: BI-RADS 5.", 5),
])
def test_parse_birads_written_forms_and_scope(text, expected):
    assert parse_birads(text) == expected


def test_density_letter_still_wins_over_a_descriptor():
    assert parse_breast_density("Breast density: B\nThe breasts are heterogeneously dense.") == "B"
    assert parse_breast_density("ACR category B (scattered fibroglandular density).") == "B"


def test_density_letter_at_the_end_of_a_line():
    assert parse_breast_density("Breast density: c\nIMPRESSION: BI-RADS 1.") == "C"


def test_a_prior_assessment_alone_is_not_this_reports():
    """A BI-RADS that only appears in COMPARISON or HISTORY is the prior study's. Reading it would
    make the mammography rules judge this report by last year's assessment."""
    assert parse_birads("COMPARISON: Prior mammogram 2023, BI-RADS 2.\nFINDINGS: No mass.") is None
    assert parse_birads("HISTORY: BI-RADS 3 last year.\nFINDINGS: Stable.") is None


def test_the_findings_are_read_without_an_impression():
    assert parse_birads("FINDINGS: Prior read as BI-RADS 3. Now enlarging mass, BI-RADS 4.") == 4


# The four rows from the !235 review. Taking the last assessment got all four wrong, and the
# first is a regression against main that silenced mammo-actionable-needs-followup on a 4.
@pytest.mark.parametrize("impression, expected", [
    ("Left breast: BI-RADS 4, suspicious. Right breast: BI-RADS 1, negative.", 4),
    ("BI-RADS 4. Previously assessed as BI-RADS 2 in 2024.", 4),
    ("BI-RADS 2. Density reported per ACR BI-RADS 5th edition.", 2),
    ("OVERALL ASSESSMENT: BI-RADS 0. RIGHT: BI-RADS 0. LEFT: BI-RADS 1.", 0),
])
def test_the_most_urgent_current_assessment_is_reported(impression, expected):
    assert parse_birads(f"FINDINGS: See below.\nIMPRESSION: {impression}") == expected
    assert parse_birads(impression) == expected


@pytest.mark.parametrize("text, expected", [
    ("IMPRESSION: Suspicious mass, new from the prior exam, BI-RADS 4.", 4),
    ("IMPRESSION: Findings from today's diagnostic views are suspicious, BI-RADS 5.", 5),
    ("IMPRESSION: Stable from prior, BI-RADS 2 benign.", 2),
    ("Suspicious mass, new from the prior exam, BI-RADS 4.", 4),
])
def test_the_prior_skip_never_leaves_a_report_without_its_assessment(text, expected):
    """"From" and "prior" are common words in an impression. Each of these parsed as None, and
    the mammography rules read None as "not a mammography read" and went silent."""
    assert parse_birads(text) == expected


def test_a_current_assessment_anywhere_beats_a_skipped_one():
    """The skipped numbers are the last resort: a number that is not a prior's wins wherever it
    is read, in the IMPRESSION or in the rest of the narrative."""
    assert parse_birads("FINDINGS: Enlarging mass, BI-RADS 4.\n"
                        "IMPRESSION: Previously assessed as BI-RADS 2.") == 4
    assert parse_birads("IMPRESSION: Upgraded from BI-RADS 3 to BI-RADS 4.") == 4
    assert parse_birads("IMPRESSION: Downgraded from BI-RADS 4 to BI-RADS 2.") == 2


def test_a_report_that_names_only_a_priors_number_is_read_as_that_number():
    """The stated cost of the fallback. A number in COMPARISON or HISTORY is still never read."""
    assert parse_birads("IMPRESSION: Previously assessed as BI-RADS 3.") == 3
    assert parse_birads("COMPARISON: Prior mammogram 2023, BI-RADS 2.\nIMPRESSION: Stable.") is None


def test_a_prior_assessment_is_skipped_even_when_it_is_the_more_urgent():
    assert parse_birads("IMPRESSION: BI-RADS 2. Previously BI-RADS 4, now benign after biopsy.") == 2
    assert parse_birads("IMPRESSION: Upgraded from BI-RADS 3 to BI-RADS 4.") == 4
    # The cue only reaches back to the start of its own sentence.
    assert parse_birads("IMPRESSION: Compared with the prior exam. BI-RADS 4.") == 4


def test_an_edition_is_not_an_assessment():
    assert parse_birads("Reported per ACR BI-RADS 5th edition.") is None
    assert parse_birads("BI-RADS 5 edition guidance. BI-RADS 1.") == 1


def test_an_out_of_range_assessment_is_never_hidden_behind_a_valid_one():
    assert parse_birads("IMPRESSION: BI-RADS 4. BI-RADS 7.") == 7


def test_the_impression_wins_over_a_findings_mention():
    assert parse_birads("FINDINGS: Would have been BI-RADS 3.\nIMPRESSION: BI-RADS 4.\n"
                        "RECOMMENDATION: Biopsy, see BI-RADS 4 above.") == 4
    assert parse_birads("IMPRESSION: BI-RADS 4.\nRECOMMENDATION: If benign, BI-RADS 2 follow-up.") == 4


def test_signed_text_reads_impression_and_recommendation():
    body = parse_report_body("FINDINGS: Mass.\nIMPRESSION: BI-RADS 4.\nRECOMMENDATION: Biopsy.")
    assert signed_text(body) == "BI-RADS 4.. Biopsy."
    assert signed_text(body, ("findings",)) == "Mass."


def test_signed_text_falls_back_to_the_whole_unstructured_narrative():
    assert signed_text(parse_report_body("BI-RADS 4. Recommend biopsy.")) == "BI-RADS 4. Recommend biopsy."


def test_signed_text_reads_the_narrative_when_neither_section_header_is_there():
    """The text before a trailing NOTIFICATION header is the signed conclusion (!234 review)."""
    text = signed_text(parse_report_body("BI-RADS 4. Recommend biopsy. NOTIFICATION: Dr. A called."))
    assert "Recommend biopsy" in text
    # Read through scannable_text, so the INDICATION is still left out.
    text = signed_text(parse_report_body("INDICATION: On warfarin.\nFINDINGS: Subdural hematoma."))
    assert "Subdural hematoma" in text
    assert "warfarin" not in text


def test_signed_text_is_empty_when_a_signed_section_is_there_but_empty():
    assert signed_text(parse_report_body("FINDINGS: Mass.\nIMPRESSION:")) == ""
    assert signed_text(parse_report_body("")) == ""


# --- #184: the flag scans read past a section word inside a sentence; these readers do not ------

def test_a_section_word_inside_a_sentence_still_ends_what_the_birads_reader_reads():
    """The words after "history:" are a prior's. Read as text, they gave BI-RADS 4 instead of this
    report's 2."""
    assert parse_birads("Benign-appearing calcifications, unchanged, history: BI-RADS 4 in 2024, "
                        "benign biopsy. BI-RADS 2.") == 2


def test_a_section_word_inside_a_sentence_still_ends_the_signed_text():
    """What signed_text returns can silence a rule (the drug named, a biopsy recommended), so it
    reads as before #184."""
    body = parse_report_body("Large right hemothorax, larger than on the prior comparison - "
                             "warfarin was stopped in 2024.")
    assert signed_text(body) == "Large right hemothorax, larger than on the prior"


# --- #203 and #185: sections a rule asks the fallback to leave out ------------------------------

def test_the_fallback_can_leave_the_findings_section_out():
    body = parse_report_body("INDICATION: Fall.\nFINDINGS: Hematoma in a patient on apixaban.\n"
                             "NOTIFICATION: Dr. A was called.")
    assert "apixaban" in signed_text(body)  # the default reads FINDINGS, as before #203
    assert signed_text(body, fallback_without=("findings",)) == "NOTIFICATION: Dr. A was called."
    # Findings and nothing else: nothing was signed outside them.
    assert signed_text(parse_report_body("FINDINGS: Hematoma, on apixaban."),
                       fallback_without=("findings",)) == ""


def test_leaving_a_section_out_changes_nothing_when_the_report_does_not_need_the_fallback():
    structured = parse_report_body("FINDINGS: Mass.\nIMPRESSION: BI-RADS 4.\nRECOMMENDATION: Biopsy.")
    assert signed_text(structured, fallback_without=("findings",)) == signed_text(structured)
    plain = parse_report_body("Hematoma. Hold apixaban.")
    assert signed_text(plain, fallback_without=("findings",)) == "Hematoma. Hold apixaban."


def test_a_section_left_out_of_the_fallback_goes_whole():
    """`scannable_text` drops only a history's first sentence, which is the safe side for a scan
    that must not miss a finding. A rule that those words could silence names the section."""
    body = parse_report_body("Large pneumothorax. HISTORY: Fall. Family informed last week.")
    assert "Family informed" in signed_text(body)
    assert signed_text(body, fallback_without=("clinicalHistory",)) == "Large pneumothorax."


def test_a_section_left_out_twice_or_in_the_middle_keeps_the_text_around_it():
    body = parse_report_body("Hold apixaban. FINDINGS: Hematoma.\nNOTIFICATION: Dr. A was called.\n"
                             "FINDINGS: On apixaban.")
    assert signed_text(body, fallback_without=("findings",)) == (
        "Hold apixaban.. NOTIFICATION: Dr. A was called.")


# #216: a negation cue reaches a side only within the finding it negates.
@pytest.mark.parametrize("text, side", [
    # The six shapes from the !292 review.
    ("No pneumothorax, right lower lobe consolidation.", "right"),
    ("No pneumothorax, left lower lobe consolidation. Right IJ line in place.", "bilateral"),
    ("CT of the chest without contrast demonstrates a left lower lobe mass.", "left"),
    ("No pneumothorax status post right chest tube placement. Left basilar atelectasis.",
     "bilateral"),
    ("COMPARISON: None\nLarge right pneumothorax.", "right"),
    ("Right pleural effusion has decreased, left unchanged.", "bilateral"),
    # The other contrast and procedure wordings.
    ("CT chest without IV contrast: right upper lobe nodule.", "right"),
    ("CT abdomen with and without contrast demonstrates a left renal mass.", "left"),
    ("No evidence of pneumothorax following left thoracentesis.", "left"),
    ("No pneumothorax s/p right-sided chest tube.", "right"),
    ("No pleural effusions, right lower lobe atelectasis.", "right"),
    ("No suspicious findings in the right breast, left breast with a 1 cm mass.", "left"),
    # Still negated: one negated list, a side after the verb, a cue after the cut.
    ("No pneumothorax, left effusion, or consolidation.", None),
    ("No pleural effusion, pneumothorax, or left lower lobe consolidation.", None),
    ("No suspicious mass, calcification, or architectural distortion in the left breast.", None),
    ("No pneumothorax, consolidation or effusion on the right side.", None),
    ("No pneumothorax is seen on the right.", None),
    ("No pneumothorax on the left and right.", None),
    ("No left effusion, pneumothorax.", None),
    ("CT abdomen with and without contrast. No left renal mass.", None),
    ("After contrast administration, no left adrenal mass.", None),
    ("The chest tube was left open to suction.", None),
])
def test_a_negation_reaches_a_side_only_within_its_own_finding(text, side):
    assert detect_laterality(text) == side
