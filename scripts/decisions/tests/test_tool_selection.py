"""#144's decision: its options and its baseline are the interpretation registry's, not a copy of them."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import harness  # noqa: E402
import tool_selection as ts  # noqa: E402

LISTS = Path(__file__).resolve().parents[1]


def test_every_registry_tool_has_a_purpose_and_nothing_else_does():
    """A tool added to the registry without one would be missing from the model's table."""
    registered = {tool for regions in ts.registry._REGISTRY.values() for tools in regions.values() for tool in tools}
    assert set(ts.PURPOSES) == registered


@pytest.mark.parametrize("file, exams", [
    ("sample_exam_names.csv", 42),   # 44 names; the two mammography ones have one tool, so nothing to choose
    ("sample_exam_names_shorthand.csv", 62)])
def test_the_baseline_is_the_rules_as_they_run(file, exams):
    by_id = {c.id: c for c in ts.cases(LISTS / file)}
    assert len(by_id) == exams and all(c.label for c in by_id.values())
    for id_, case in by_id.items():
        modality, name = id_.split(" | ")
        assert case.baseline == set(ts.registry.select_tools(modality, name)) and case.baseline
        # Only this modality's tools are offered, and they include every tool the rules can return.
        assert set(case.options) == {t for tools in ts.registry._REGISTRY[modality].values() for t in tools}
        assert case.state == f"Modality: {modality}\nStudy description: {name}"
    harness.check(ts.DECISION, list(by_id.values()))


@pytest.mark.parametrize("file", ["sample_exam_names.csv", "sample_exam_names_shorthand.csv"])
def test_the_rules_are_right_on_every_name_in_the_lists(file):
    """#240. A name the rules miss gets the general screen, not the tools of its region."""
    assert {c.id: sorted(c.baseline) for c in ts.cases(LISTS / file) if c.baseline != c.label} == {}


def test_expected_regions_become_tools(tmp_path):
    path = tmp_path / "names.csv"
    path.write_text("modality,exam_name,expected_region\nct,CT CHEST ABDOMEN,chest+abdomen\nCT,CT WRIST,none\nCT,CT NECK,\n")
    chest_abdomen, wrist, neck = ts.cases(path)
    assert chest_abdomen.label == {"lung-nodule-detect", "pe-detect", "liver-lesion-detect"}
    assert wrist.label == {"generic-ct-screen"} == wrist.baseline
    assert neck.label is None


def test_an_answer_key_naming_an_unknown_region_is_refused(tmp_path):
    path = tmp_path / "names.csv"
    path.write_text("modality,exam_name,expected_region\nCT,CT HEAD,head\nMR,MR LIVER,abdomen\n")
    with pytest.raises(ValueError, match="row 2: the registry has no MR region"):
        ts.cases(path)


def test_it_reads_the_corpus_registry_corpus_exports(tmp_path, capsys):
    """The shape scripts/mimic/registry_corpus.py writes: no answer key, and a blank description happens."""
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps({"studyTypes": [
        {"modality": "DX", "studyDescription": "CHEST (PA AND LAT)", "count": 90},
        {"modality": "CR", "studyDescription": "", "count": 3},
        {"modality": "RF", "studyDescription": "BARIUM SWALLOW", "count": 1}]}))
    chest, blank = ts.cases(path)
    assert chest.baseline == {"cxr-screen", "pneumothorax-detect", "effusion-detect", "consolidation-detect", "edema-detect"}
    assert blank.baseline == {"generic-xr-screen"} and blank.id == "CR | (no description)"
    assert chest.label is blank.label is None
    assert "1 of 3 exams left out" in capsys.readouterr().err
