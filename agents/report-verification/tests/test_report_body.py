"""Unit tests for the report-body parser (issue #22)."""
import pytest

from rules.report_body import (
    detect_laterality, parse_birads, parse_breast_density, parse_report_body, split_sections,
)


def test_detect_laterality():
    assert detect_laterality("Left breast mass.") == "left"
    assert detect_laterality("Right lower lobe opacity.") == "right"
    assert detect_laterality("Bilateral pleural effusions.") == "bilateral"
    assert detect_laterality("Left and right kidneys normal.") == "bilateral"
    assert detect_laterality("No side stated.") is None
    assert detect_laterality("") is None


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


def test_the_last_assessment_wins_without_an_impression():
    assert parse_birads("FINDINGS: Prior read as BI-RADS 3. Now enlarging mass, BI-RADS 4.") == 4


def test_the_impression_wins_over_a_findings_mention():
    assert parse_birads("FINDINGS: Would have been BI-RADS 3.\nIMPRESSION: BI-RADS 4.\n"
                        "RECOMMENDATION: Biopsy, see BI-RADS 4 above.") == 4
    assert parse_birads("IMPRESSION: BI-RADS 4.\nRECOMMENDATION: If benign, BI-RADS 2 follow-up.") == 4
