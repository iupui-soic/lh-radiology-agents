"""#178: every word Report Verification scans for is flagged by Impression Generation, or is a listed difference.

A word only Report Verification knows ends as its WARN with no critical flag, so a spelling missing
from Impression Generation's table sends an acute finding to the ordering physician as a category 2
result instead of category 1. The two agents may not import each other, so this test sits outside
both, as the PI asked for such checks on #154. It reads Report Verification's list from its rule's
source with `negation.py`'s reader, and asks Impression Generation's own handler.
"""
import asyncio
import importlib.util
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))

import negation  # noqa: E402

RULE = REPO / "agents" / "report-verification" / "rules" / "custom" / "critical_finding_unflagged.py"
HANDLER = REPO / "agents" / "impression-generation" / "handler.py"

CONTEXT = {
    "schemaVersion": "1.0.0",
    "workflowId": "wf_test_178",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "synthetic", "modality": "CT",
              "studyDescription": "CT HEAD W/O"},
}

# The words Report Verification scans for and Impression Generation does not flag, on purpose. Each
# is a finding Impression Generation has never flagged, not another spelling of one it does. A flag
# pages the ordering physician within the hour, so which findings raise one is a clinical decision.
NOT_FLAGGED_BY_IMPRESSION = {"perforation", "torsion"}


@pytest.fixture()
def no_impression_settings(monkeypatch):
    """No LLM and no #140 switch: the flags never depend on them, and no test may reach a model."""
    for name in [name for name in os.environ if name.startswith("IMPRESSION_")]:
        monkeypatch.delenv(name)


def _impression_handler():
    """The handler by path: the agent directories are standalone roots, and it imports its sibling,
    llm_draft."""
    sys.path.insert(0, str(HANDLER.parent))
    try:
        spec = importlib.util.spec_from_file_location("impression_handler_for_178", HANDLER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(HANDLER.parent))


def test_every_word_report_verification_scans_for_is_flagged_by_impression_or_a_listed_difference(
        no_impression_settings):
    handler = _impression_handler()

    async def not_flagged(terms) -> set[str]:
        out = set()
        for term in terms:
            result = await handler.handle("impression.generate", {
                "studyContext": CONTEXT, "report": {"conclusion": f"Acute {term}."}})
            if not result["criticalFlags"]:
                out.add(term)
        return out

    terms = negation._read_constant(RULE, "_CRITICAL_TERMS")
    assert len(terms) > len(NOT_FLAGGED_BY_IMPRESSION)
    assert asyncio.run(not_flagged(terms)) == NOT_FLAGGED_BY_IMPRESSION, (
        "the two vocabularies moved apart: add the missing spelling to Impression Generation's "
        "_CRITICAL_KEYWORDS, or list the finding in NOT_FLAGGED_BY_IMPRESSION")
