"""`critical` on a pixel-tool finding must agree with what impression-generation flags (#154).

interpretation-assistant marks each pixel tool `critical` so the viewer and the worklist can name
and order findings without parsing labels or keeping their own list (#153, #154). The alert path
never reads that field: impression-generation's keyword scan of the label still decides what is
communicated. Two sources of one fact drift (#178), and the agents may not import each other, so
this test reads both from outside and holds them together:

  * for each pixel tool, the tool is marked `critical` exactly when its POSITIVE label is flagged
    by impression-generation's keyword table, and
  * end to end, impression.generate on that positive finding pre-sign raises a critical flag
    exactly when the tool is marked `critical` (for pneumothorax: the number-free label still
    raises it).
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "libs" / "radagent-common"))


def _load(agent_dir: str, name: str):
    adir = ROOT / "agents" / agent_dir
    sys.path.insert(0, str(adir))  # sibling imports (registry, llm_draft) resolve
    spec = importlib.util.spec_from_file_location(name, adir / "handler.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


interp = _load("interpretation-assistant", "drift_interpretation_handler")
impression = _load("impression-generation", "drift_impression_handler")
from radagent_common.negation import find_asserted_terms  # noqa: E402

PIXEL_TOOLS = sorted(interp._PIXEL_TOOL_SPECS)


def _positive(tool_id: str) -> dict:
    probs = {spec["head"]: 0.9 for spec in interp._PIXEL_TOOL_SPECS.values()}
    finding = interp._head_finding(tool_id, probs, "inst-1")
    assert finding["status"] == "COMPLETE"
    return finding


def test_there_are_pixel_tools_to_check():
    assert PIXEL_TOOLS  # an empty table would pass every check below vacuously


@pytest.mark.parametrize("tool_id", PIXEL_TOOLS)
def test_critical_matches_the_impression_keyword_table(tool_id):
    finding = _positive(tool_id)
    flagged = bool(find_asserted_terms(finding["label"], impression._CRITICAL_KEYWORDS))
    assert finding["critical"] is flagged, (
        f"{tool_id}: interpretation says critical={finding['critical']}, impression-generation's "
        f"keyword table {'flags' if flagged else 'does not flag'} {finding['label']!r}")


@pytest.mark.parametrize("tool_id", PIXEL_TOOLS)
def test_a_positive_raises_a_critical_flag_exactly_when_marked_critical(tool_id):
    finding = _positive(tool_id)
    ctx = json.loads((ROOT / "mocks" / "fixtures" / "studycontext.sample.json").read_text())
    out = asyncio.run(impression.handle("impression.generate", {
        "studyContext": ctx,
        "aiFindings": {"findings": [finding]},
    }))
    assert bool(out["criticalFlags"]) is finding["critical"], (tool_id, out["criticalFlags"])
