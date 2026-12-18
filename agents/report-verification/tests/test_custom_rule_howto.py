"""The custom-rule how-to and the folder it describes (#187).

The example rule used to sit in rules/custom/, where the engine loads every file, so it ran on
every report and warned on "No pulmonary nodule." It now lives in docs/verification-custom-rules.md.
These tests run the block on that page, so the page cannot drift from code that works, and they
hold the folder to rules that are meant to run.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from handler import handle
from radagent_common.validation import validate_skill_output
from rules.report_body import parse_report_body

AGENT = Path(__file__).resolve().parents[1]
HOWTO = AGENT.parents[1] / "docs" / "verification-custom-rules.md"

SAMPLE_CONTEXT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_test",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc", "modality": "CT"},
    "patient": {"fhirPatientId": "Patient/1"}, "order": {},
    "meta": {"traceId": "t", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
}


def _howto_check():
    """The `check` of the example on the how-to page."""
    block = re.search(r"<!-- howto-example:start -->\s*```python\n(.*?)```\s*<!-- howto-example:end -->",
                      HOWTO.read_text(encoding="utf-8"), re.S)
    assert block, "the how-to has lost its marked example"
    scope: dict = {}
    exec(compile(block.group(1), str(HOWTO), "exec"), scope)  # noqa: S102 -- our own doc
    return scope["check"]


def _ctx(narrative: str) -> dict:
    return {"report": {"body": parse_report_body(narrative)}}


def test_the_howto_example_warns_on_a_nodule_with_no_next_step():
    issue = _howto_check()(_ctx("FINDINGS: Clear pleura.\nIMPRESSION: 6 mm nodule in the right upper lobe."))
    assert (issue["ruleId"], issue["severity"]) == ("nodule-followup-missing", "WARN")
    assert "6 mm" not in issue["message"], "a rule message never quotes the report"


@pytest.mark.parametrize("narrative", [
    "IMPRESSION: No pulmonary nodule.",                                   # the case in #187
    "IMPRESSION: 6 mm nodule in the right upper lobe.\nRECOMMENDATION: Follow-up CT in 6 months.",
    "INDICATION: Nodule on an outside film.\nIMPRESSION: Clear lungs.",   # the question, not a finding
    "",                                                                   # no report text at all
])
def test_the_howto_example_is_silent_where_it_should_be(narrative):
    assert _howto_check()(_ctx(narrative)) is None


def test_nothing_in_the_custom_folder_is_an_example():
    names = sorted(p.name for p in (AGENT / "rules" / "custom").glob("*.py"))
    assert names and not [n for n in names if "example" in n], names


@pytest.mark.parametrize("impression_text, conclusion", [
    ("No pulmonary nodule.", None),
    ("No pulmonary nodule.", "IMPRESSION: No pulmonary nodule."),
    ("6 mm nodule in the right upper lobe.", "IMPRESSION: 6 mm nodule in the right upper lobe."),
])
async def test_a_nodule_with_no_recommendation_holds_no_study(impression_text, conclusion):
    """The first row warned on main: `"nodule" in text`, with no look at the "No" before it. The
    last row no longer warns either, because the example is not a live rule."""
    payload = {"studyContext": SAMPLE_CONTEXT,
               "impression": {"impressionText": impression_text, "criticalFlags": [],
                              "recommendations": []}}
    if conclusion:
        payload["report"] = {"conclusion": conclusion}
    out = await handle("report.verify", payload)
    validate_skill_output("report.verify", out)
    assert out["issues"] == [] and out["verificationStatus"] == "PASS"
    assert out["requiresHumanReview"] is False
