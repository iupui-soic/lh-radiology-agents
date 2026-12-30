"""#178: "infarction" and "haemorrhage" raise their findings' flags, and a finding raises one flag.

The shared matcher reads a word and its plural, and nothing longer: "infarct" does not read
"infarction", and "hemorrhage" does not read "haemorrhage". So each spelling needs its own line in
`_CRITICAL_KEYWORDS`, and two lines may share one label.
"""
import pytest

from handler import handle
from radagent_common.validation import validate_skill_output

CONTEXT = {
    "schemaVersion": "1.0.0",
    "workflowId": "wf_test",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc123", "modality": "CT",
              "studyDescription": "CT HEAD W/O"},
}

async def _draft(conclusion: str, *ai_labels: str) -> dict:
    out = await handle("impression.generate", {
        "studyContext": CONTEXT,
        "report": {"conclusion": conclusion},
        "aiFindings": {"findings": [{"toolId": "some-detect", "status": "COMPLETE", "label": label}
                                    for label in ai_labels]},
    })
    validate_skill_output("impression.generate", out)
    return out


@pytest.mark.parametrize("conclusion, label", [
    ("Acute infarct in the left MCA territory.", "infarction"),
    ("Acute infarction in the left MCA territory.", "infarction"),
    ("Multiple acute infarctions.", "infarction"),
    ("FINDINGS: Acute infarction in the left MCA territory.\nIMPRESSION: Acute left MCA infarction.",
     "infarction"),
    ("Acute intraparenchymal hemorrhage.", "intracranial hemorrhage"),
    ("Acute intraparenchymal haemorrhage.", "intracranial hemorrhage"),
    ("Multiple haemorrhages.", "intracranial hemorrhage"),
    ("Free air under the right hemidiaphragm.", "free air"),
    ("Free air is present in the right pleural space.", "free air"),
    ("Free gas under the diaphragm.", "free air"),
    ("Free intraperitoneal air.", "pneumoperitoneum"),
    ("Free air and free gas under the diaphragm.", "free air"),
    ("Free intraperitoneal air. Pneumoperitoneum.", "pneumoperitoneum"),
    ("Pneumoperitoneum.", "pneumoperitoneum"),
])
async def test_each_spelling_raises_the_flag_of_its_finding(conclusion, label):
    out = await _draft(conclusion)
    assert out["criticalFlags"] == [{"label": label, "severity": "critical"}]


@pytest.mark.parametrize("conclusion", [
    "No acute infarction.",
    "No haemorrhage.",
    "No free air.",
    "No free intraperitoneal air.",
    "No free gas under the diaphragm.",
    "No pneumoperitoneum.",
    "No evidence of acute infarction or haemorrhage.",
    "INDICATION: Evaluate for infarction or haemorrhage.\nFINDINGS: Normal brain.\nIMPRESSION: Normal study.",
])
async def test_a_negated_or_asked_about_spelling_raises_nothing(conclusion):
    out = await _draft(conclusion)
    assert out["criticalFlags"] == []


@pytest.mark.parametrize("conclusion, label", [
    ("No midline shift, hemorrhage cannot be excluded.", "intracranial hemorrhage"),
    ("No acute fracture, possible intracranial hemorrhage.", "intracranial hemorrhage"),
    ("No mass effect, suspected acute infarct.", "infarction"),
    ("No pleural effusion, pneumothorax favored.", "pneumothorax"),
    ("No midline shift, probably hemorrhage.", "intracranial hemorrhage"),
])
async def test_a_hedged_finding_after_a_negative_raises_its_flag(conclusion, label):
    """A hedge is doubt, not a negation: the negative before it in the sentence does not reach it."""
    out = await _draft(conclusion)
    assert out["criticalFlags"] == [{"label": label, "severity": "critical"}]


@pytest.mark.parametrize("conclusion, label", [
    ("No midline shift from the subdural hemorrhage.", "intracranial hemorrhage"),
    ("No mass effect from the left MCA infarct.", "infarction"),
    ("No mediastinal shift in the setting of a moderate right pneumothorax.", "pneumothorax"),
])
async def test_a_negative_about_something_else_raises_the_flag_of_the_finding(conclusion, label):
    """The "no" denies the shift and the mass effect. The finding that would cause them is there."""
    out = await _draft(conclusion)
    assert out["criticalFlags"] == [{"label": label, "severity": "critical"}]


@pytest.mark.parametrize("hedge", ["probably", "presumably", "presumed", "perhaps", "maybe", "apparent",
                                   "apparently", "potential", "potentially", "favor", "favoring"])
async def test_a_finding_after_a_negative_raises_its_flag_whatever_the_hedge_word(hedge):
    """#224: these hedge words were missing from the shared scanner, so the flag was not raised."""
    out = await _draft(f"No pleural effusion, {hedge} pneumothorax.")
    assert out["criticalFlags"] == [{"label": "pneumothorax", "severity": "critical"}]


@pytest.mark.parametrize("conclusion, ai_labels, label", [
    ("Acute infarct. The infarction involves the left MCA territory.", (), "infarction"),
    ("Acute haemorrhage. The hemorrhage measures 2 cm.", (), "intracranial hemorrhage"),
    ("Acute infarction in the left MCA territory.", ("Acute infarct (p=0.80)",), "infarction"),
])
async def test_two_spellings_of_one_finding_are_one_flag(conclusion, ai_labels, label):
    """The alert to the ordering physician lists every flag, so a repeated flag would read
    "infarction, infarction"."""
    out = await _draft(conclusion, *ai_labels)
    assert out["criticalFlags"] == [{"label": label, "severity": "critical"}]
    assert out["structuredFindings"] == [{"label": label, "severity": "critical"}]


async def test_free_air_and_pneumoperitoneum_have_distinct_flags():
    out = await _draft("Free air under the diaphragm. Pneumoperitoneum.")
    assert out["criticalFlags"] == [
        {"label": "free air", "severity": "critical"},
        {"label": "pneumoperitoneum", "severity": "critical"},
    ]


async def test_the_flags_keep_the_table_order():
    """The template's sentence names the flags in this order (#193), so the order is part of the output."""
    out = await _draft("Pulmonary embolism with a small pulmonary infarction. Small pneumothorax.")
    assert [flag["label"] for flag in out["criticalFlags"]] == ["pneumothorax", "infarction", "pulmonary embolism"]
    assert out["impressionText"].startswith(
        "Findings are consistent with pneumothorax, infarction and pulmonary embolism.")

