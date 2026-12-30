"""#145: the baselines in `negation.py` are what the two agents really answer, not a copy that drifts.

Neither agent offers its critical-term scan as a function of its own. `negation.py` therefore reads
each agent's vocabulary from its source and puts the two shared calls together itself. That is a
second copy of the call, and `docs/decision-models.md` asks for the code as it runs. These tests
close the gap: every sample case goes through the code each agent runs, `impression.generate` and
the `critical-finding-unflagged` rule, and the baseline has to say the same.

If one of them fails, an agent changed how it scans. Change `negation.py` to match, never the agent.
"""
import asyncio
import csv
import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))

import negation  # noqa: E402
import negation_verification  # noqa: E402

DATASET = HERE / "sample_negation_cases.csv"
FLAG = frozenset({"flag"})

# The label Impression Generation gives each target finding (the values of its `_CRITICAL_KEYWORDS`).
IMPRESSION_LABELS = {
    "pneumothorax": "pneumothorax",
    "pulmonary embolism": "pulmonary embolism",
    "aortic dissection": "aortic dissection",
    "intracranial hemorrhage": "intracranial hemorrhage",
    "cerebral infarction": "infarction",
}

CONTEXT = {
    "schemaVersion": "1.0.0",
    "workflowId": "wf_spike_145",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "synthetic", "modality": "CR",
              "studyDescription": "CHEST"},
}


def _load(name: str, path: Path, beside: bool = False):
    """An agent's module by path: the agent directories are standalone roots, not packages."""
    if beside:   # the handler imports its sibling, llm_draft
        sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if beside:
            sys.path.remove(str(path.parent))


def _reports() -> dict[str, tuple[str, str]]:
    """{case id: (target finding, report text)}, read the way `negation.cases` reads them."""
    with DATASET.open(newline="", encoding="utf-8-sig") as f:
        return {row["case_id"].strip(): (row["target_finding"].strip().lower(), row["report_text"].strip())
                for row in csv.DictReader(f)}


@pytest.fixture
def no_impression_settings(monkeypatch):
    """No LLM and no #140 switch: the flags never depend on them, and no test may reach a model."""
    for name in [name for name in os.environ if name.startswith("IMPRESSION_")]:
        monkeypatch.delenv(name)


def test_the_impression_baseline_is_what_impression_generate_flags(no_impression_settings):
    handler = _load("impression_handler_for_145", REPO / "agents" / "impression-generation" / "handler.py",
                    beside=True)
    reports = _reports()

    async def flags(report: str) -> set[str]:
        out = await handler.handle("impression.generate",
                                   {"studyContext": CONTEXT, "report": {"conclusion": report}})
        return {flag["label"] for flag in out["criticalFlags"]}

    async def differing() -> list[str]:
        out = []
        for case in negation.cases(DATASET):
            target, report = reports[case.id]
            if (IMPRESSION_LABELS[target] in await flags(report)) != (case.baseline == FLAG):
                out.append(case.id)
        return out

    assert set(IMPRESSION_LABELS) == set(negation.TARGET_TERMS)
    assert asyncio.run(differing()) == []


def test_the_verification_baseline_is_what_the_unflagged_rule_fires_on():
    rule = _load("unflagged_rule_for_145", REPO / "agents" / "report-verification" / "rules" / "custom"
                 / "critical_finding_unflagged.py")
    reports = _reports()
    differing, excluded = [], {}
    for case in negation_verification.cases(DATASET):
        target, report = reports[case.id]
        issue = rule.check({"report": {"body": {"present": True, "text": report}},
                            "impression": {"criticalFlags": []}})
        # The rule names its first hit only. When that is another finding's word, it says nothing
        # about this case's target, so the case is left out of the comparison.
        named = re.search(r"'([^']+)'", issue["message"]).group(1) if issue else None
        if named is not None and named not in negation.TARGET_TERMS[target]:
            excluded[case.id] = named
            continue
        if (issue is not None) != (case.baseline == FLAG):
            differing.append(case.id)

    assert differing == []
    # SYN-008 targets pneumothorax, but the rule names free air in the pleural space.
    assert excluded == {"SYN-008": "free air"}


def test_the_baselines_read_a_negative_about_something_else_as_the_agents_do(no_impression_settings):
    """No sample case has a sentence like this one. Both agents raise the flag on it (findings=True)."""
    report = "No midline shift from the subdural hemorrhage."
    handler = _load("impression_handler_for_145_linked", REPO / "agents" / "impression-generation" / "handler.py",
                    beside=True)
    rule = _load("unflagged_rule_for_145_linked", REPO / "agents" / "report-verification" / "rules" / "custom"
                 / "critical_finding_unflagged.py")

    out = asyncio.run(handler.handle("impression.generate",
                                     {"studyContext": CONTEXT, "report": {"conclusion": report}}))
    assert [flag["label"] for flag in out["criticalFlags"]] == ["intracranial hemorrhage"]
    assert rule.check({"report": {"body": {"present": True, "text": report}},
                       "impression": {"criticalFlags": []}}) is not None
    for scanner in ("impression", "verification"):
        assert negation._baseline(report, "intracranial hemorrhage", negation._vocabulary(scanner)) == FLAG
