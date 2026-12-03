"""#178: every spelling of a critical finding raises its flag, and raises it once.

The shared matcher reads a word and its plural, and nothing longer: "infarct" does not read
"infarction", and "hemorrhage" does not read "haemorrhage". So each spelling needs its own line in
`_CRITICAL_KEYWORDS`, and two lines may share one label.
"""
import ast
from pathlib import Path

import pytest

from handler import handle
from radagent_common.validation import validate_skill_output

AGENTS = Path(__file__).resolve().parents[2]
CONTEXT = {
    "schemaVersion": "1.0.0",
    "workflowId": "wf_test",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc123", "modality": "CT",
              "studyDescription": "CT HEAD W/O"},
}

# The words Report Verification scans for and this agent does not, on purpose. Each is a finding this
# agent has never flagged, not another spelling of one it does. A flag can page the ordering
# physician, so adding a finding is a clinical decision. Adding a spelling is not.
NOT_FLAGGED_HERE = {"perforation", "torsion"}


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
])
async def test_each_spelling_raises_the_flag_of_its_finding(conclusion, label):
    out = await _draft(conclusion)
    assert out["criticalFlags"] == [{"label": label, "severity": "critical"}]


@pytest.mark.parametrize("conclusion", [
    "No acute infarction.",
    "No haemorrhage.",
    "No evidence of acute infarction or haemorrhage.",
    "INDICATION: Evaluate for infarction or haemorrhage.\nFINDINGS: Normal brain.\nIMPRESSION: Normal study.",
])
async def test_a_negated_or_asked_about_spelling_raises_nothing(conclusion):
    out = await _draft(conclusion)
    assert out["criticalFlags"] == []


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


async def test_the_flags_keep_the_table_order():
    """The template's sentence names the first flag, so the order is part of the output."""
    out = await _draft("Pulmonary embolism with a small pulmonary infarction. Small pneumothorax.")
    assert [flag["label"] for flag in out["criticalFlags"]] == ["pneumothorax", "infarction", "pulmonary embolism"]
    assert out["impressionText"].startswith("Findings are consistent with pneumothorax.")


def _verification_terms() -> tuple[str, ...]:
    """Report Verification's own list, read from its source: no agent may import another."""
    rule = AGENTS / "report-verification" / "rules" / "custom" / "critical_finding_unflagged.py"
    for node in ast.parse(rule.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and [getattr(t, "id", None) for t in node.targets] == ["_CRITICAL_TERMS"]:
            return ast.literal_eval(node.value)
    raise AssertionError(f"{rule} no longer defines _CRITICAL_TERMS; point this test at the new list")


async def test_every_word_report_verification_scans_for_is_flagged_here_or_a_listed_difference():
    """A word only Report Verification knows ends as its WARN, and no critical flag is raised."""
    not_flagged = {term for term in _verification_terms()
                   if not (await _draft(f"Acute {term}."))["criticalFlags"]}
    assert not_flagged == NOT_FLAGGED_HERE, (
        "the two vocabularies moved apart: add the missing spelling to _CRITICAL_KEYWORDS, or list "
        "the finding in NOT_FLAGGED_HERE")
