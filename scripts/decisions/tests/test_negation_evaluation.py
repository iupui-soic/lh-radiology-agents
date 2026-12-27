
"""Offline integration tests for Spike #145."""

import csv
import sys
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import harness
import negation
import negation_verification


DATASET = HERE / "sample_negation_cases.csv"


@pytest.mark.parametrize("scanner", [negation, negation_verification])
def test_flag_comparison_on_all_synthetic_cases(scanner):
    cases = scanner.cases(DATASET)
    answers = [{"asserted": 0.3, "uncertain": 0.3, "negated": 0.4}] * len(cases)
    result = harness.score(scanner.DECISION, cases, answers)
    report = harness.render(result)
    assert len(cases) == 115
    assert report.count("| Strategy | Findings caught | False alarms |") == 1
    for row in result["flagComparison"]:
        assert f"| {row['strategy']} |" in report
        for key, total in (("caught", 59), ("falseAlarms", 56)):
            assert row[key]["total"] == total
            assert row[key]["ci95"] == harness.wilson(row[key]["count"], total)
    assert result["flagComparison"][1]["caught"]["count"] == 59
    assert result["flagComparison"][1]["falseAlarms"]["count"] == 56
    assert "flagComparison" not in harness.score(scanner.DECISION, cases)


def test_combined_flags_preserve_rules_on_ties_failures_and_disagreement():
    yes, no = frozenset({"flag"}), frozenset({"no flag"})
    cases = [harness.Case(str(i), "synthetic", baseline, label)
             for i, (baseline, label) in enumerate([
                 (yes, yes), (no, yes), (yes, yes), (no, no), (yes, no), (yes, no), (no, no)])]
    flag, clear = {"asserted": 1.0}, {"negated": 1.0}
    answers = [None, flag, clear, flag, flag, {"asserted": 0.5, "query": 0.5}, None]
    result = harness.score(negation.DECISION, cases, answers)
    assert [(r["strategy"], r["caught"]["count"], r["falseAlarms"]["count"])
            for r in result["flagComparison"]] == [
        ("Rules only", 2, 2), ("Model only", 1, 2), ("Both together", 3, 3)]
    assert "| Both together | 3 of 3 (100%), 44 to 100% | 3 of 4 (75%), 30 to 95% |" in harness.render(result)
    positive = harness.score(negation.DECISION, cases[:1], [None])
    assert positive["flagComparison"][2]["falseAlarms"]["ci95"] is None
    assert "| - |" in harness.render(positive)


def test_five_classification_options():
    assert set(negation.DECISION.options) == {
        "asserted",
        "negated",
        "not_mentioned",
        "uncertain",
        "query",
    }


@pytest.mark.parametrize(
    "label, expected",
    [
        ("asserted", "flag"),
        ("uncertain", "flag"),
        ("negated", "no flag"),
        ("not_mentioned", "no flag"),
        ("query", "no flag"),
    ],
)
def test_safety_outcomes(label, expected):
    assert negation.DECISION.outcome(label) == expected


def test_dataset_integrity():
    cases = negation.cases(DATASET)

    assert len(cases) == 115
    assert len({case.id for case in cases}) == 115

    harness.check(negation.DECISION, cases)

    counts = Counter(case.label for case in cases)

    assert counts[frozenset({"flag"})] == 59
    assert counts[frozenset({"no flag"})] == 56


@pytest.mark.parametrize(
    "module, expected_correct",
    [
        (negation, 84),
        (negation_verification, 84),
    ],
)
def test_baseline_reproducibility(
    module, expected_correct
):
    cases = module.cases(DATASET)
    summary = harness.score(module.DECISION, cases)

    assert summary["cases"] == 115
    assert summary["studies"] == 115
    assert summary["baseline"]["right"] == expected_correct
    assert summary["model"] is None


def test_pneumothorax_examples():
    cases = {
        case.id: case
        for case in negation.cases(DATASET)
    }

    # Explicit assertion.
    assert cases["SYN-001"].baseline == frozenset({"flag"})

    # Explicit negation.
    assert cases["SYN-003"].baseline == frozenset({"no flag"})

    # Known abbreviation miss.
    assert cases["SYN-005"].baseline == frozenset({"no flag"})
    assert cases["SYN-005"].label == frozenset({"flag"})

    # Diagnostic query.
    assert cases["SYN-103"].label == frozenset({"no flag"})

    # Uncertain finding.
    assert cases["SYN-104"].label == frozenset({"flag"})


def test_model_state_excludes_answer_key():
    case = negation.cases(DATASET)[0]

    assert case.state == (
        "Target finding: pneumothorax\n"
        "Radiology report:\n"
        "Imaging demonstrates pneumothorax."
    )


def test_probability_aggregation():
    probabilities = {
        "asserted": 0.45,
        "uncertain": 0.35,
        "negated": 0.10,
        "query": 0.07,
        "not_mentioned": 0.03,
    }

    outcomes = harness.by_outcome(
        negation.DECISION,
        probabilities,
    )

    assert outcomes["flag"] == pytest.approx(0.80)
    assert outcomes["no flag"] == pytest.approx(0.20)

    assert harness.picks(
        outcomes, 0.7
    ) == frozenset({"flag"})

    assert harness.picks(
        outcomes, 0.9
    ) == frozenset()


def test_discordance_counts_unique_studies():
    first = negation.cases(DATASET)[4]

    second = replace(
        first,
        id="SYN-TEST-002",
        study=first.study_key,
    )

    third = replace(
        first,
        id="SYN-TEST-003",
        study="SYN-STUDY-002",
    )

    fourth = replace(
        first,
        id="SYN-TEST-004",
        study="SYN-STUDY-003",
    )

    # Mock probabilities, not actual model predictions.
    high_confidence = {
        "asserted": 0.90,
        "uncertain": 0.05,
        "negated": 0.02,
        "query": 0.02,
        "not_mentioned": 0.01,
    }

    low_confidence = {
        "asserted": 0.30,
        "uncertain": 0.25,
        "negated": 0.20,
        "query": 0.15,
        "not_mentioned": 0.10,
    }

    summary = harness.score(
        negation.DECISION,
        [first, second, third, fourth],
        [
            high_confidence,
            high_confidence,
            None,
            low_confidence,
        ],
    )

    result = next(
        row for row in summary["model"]["thresholds"]
        if row["threshold"] == 0.7
    )

    assert summary["studies"] == 3
    assert summary["model"]["failed"] == 1
    assert result["abstained"] == 1
    assert result["differ"] == 2

    # Two disagreements belong to one study.
    # Three eligible studies remain in the denominator.
    assert result["studiesDifferPer100"] == pytest.approx(
        100 / 3
    )


@pytest.mark.parametrize(
    "column, value, error",
    [
        (
            "data_source",
            "cohort",
            "only synthetic data",
        ),
        (
            "reference_label",
            "invalid",
            "invalid reference label",
        ),
        (
            "expected_safety_flag",
            "0",
            "inconsistent safety label",
        ),
        (
            "case_id",
            "12345678",
            "invalid synthetic case ID",
        ),
    ],
)
def test_invalid_input_rejected(
    tmp_path, column, value, error
):
    with DATASET.open(
        newline="", encoding="utf-8-sig"
    ) as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames
        row = next(reader)

    row[column] = value
    path = tmp_path / "invalid.csv"

    with path.open(
        "w", newline="", encoding="utf-8"
    ) as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)

    with pytest.raises(ValueError, match=error):
        negation.cases(path)
