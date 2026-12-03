"""#144: would a decision model pick the same imaging AI tool as the registry's rules?

The baseline is the rules as they run, `agents/interpretation-assistant/registry.py`
`select_tools(modality, description)`. The options are the registry's own tools for the exam's
modality, so the model can never name a tool the registry does not have. The registry returns every
tool of every body region it matches and the model picks one, so agreement means the model's pick is
among the rules' tools.

`cases(source)` reads either

* a CSV of exam names with `modality`, `exam_name` and, where the right answer is known,
  `expected_region`: the registry's region key, `abdomen+pelvis` for several, `none` when the exam
  should get the modality's general screen (`sample_exam_names.csv`, made up for this), or
* the corpus JSON `scripts/mimic/registry_corpus.py` exports from a loaded Orthanc. Those
  descriptions are cohort data.

Offline only: nothing here changes `select_tools`.
"""
from __future__ import annotations

import csv
import importlib.util
import json
import sys
from pathlib import Path

from harness import Case, Decision

REPO = Path(__file__).resolve().parents[2]


def _load_registry():
    """By path: the agent's directory is a standalone root, not a package."""
    path = REPO / "agents" / "interpretation-assistant" / "registry.py"
    spec = importlib.util.spec_from_file_location("interpretation_registry", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


registry = _load_registry()

# What each tool is for, as the model reads it. A test keeps this to exactly the registry's tools.
PURPOSES = {
    "lung-nodule-detect": "Finds lung nodules on a chest CT",
    "pe-detect": "Finds pulmonary embolism on a contrast chest CT",
    "ich-detect": "Finds bleeding inside the skull on a head CT",
    "stroke-detect": "Finds signs of ischemic stroke on a head CT",
    "liver-lesion-detect": "Finds liver lesions on an abdominal CT",
    "pelvic-fracture-detect": "Finds pelvic fractures on a pelvic CT",
    "vertebral-fracture-detect": "Finds vertebral fractures on a spine CT",
    "aortic-dissection-detect": "Finds aortic dissection on a CT of the aorta",
    "generic-ct-screen": "General screen for a CT that no specific CT tool is made for",
    "brain-tumor-screen": "Screens a brain MRI for tumors",
    "ms-lesion-detect": "Finds multiple sclerosis lesions on a brain MRI",
    "cord-compression-detect": "Finds spinal cord compression on a spine MRI",
    "breast-mri-screen": "Screens a breast MRI for suspicious lesions",
    "knee-mri-screen": "Screens a knee MRI for injury",
    "shoulder-mri-screen": "Screens a shoulder MRI for injury",
    "generic-mr-screen": "General screen for an MRI that no specific MRI tool is made for",
    "cxr-screen": "Screens a chest X-ray for any abnormality",
    "pneumothorax-detect": "Finds pneumothorax on a chest X-ray",
    "effusion-detect": "Finds pleural effusion on a chest X-ray",
    "consolidation-detect": "Finds consolidation on a chest X-ray",
    "edema-detect": "Finds pulmonary edema on a chest X-ray",
    "generic-xr-screen": "General screen for an X-ray that is not of the chest",
    "mammo-screen": "Screens a mammogram for cancer",
    "gallstone-detect": "Finds gallstones on an abdominal ultrasound",
    "thyroid-nodule-detect": "Finds thyroid nodules on a thyroid ultrasound",
    "pelvic-us-screen": "Screens a pelvic ultrasound",
    "generic-us-screen": "General screen for an ultrasound that no specific ultrasound tool is made for",
    "fdg-uptake-screen": "Screens a whole-body FDG PET for abnormal uptake",
    "brain-pet-screen": "Screens a brain PET",
    "generic-pet-screen": "General screen for a PET that no specific PET tool is made for",
    "bone-scan-screen": "Screens a nuclear medicine bone scan",
    "myocardial-perfusion-screen": "Screens a myocardial perfusion scan",
    "generic-nm-screen": "General screen for a nuclear medicine scan that no specific tool is made for",
    "coronary-stenosis-detect": "Finds coronary artery stenosis on a coronary angiogram",
    "cerebral-aneurysm-detect": "Finds cerebral aneurysms on a cerebral angiogram",
    "generic-xa-screen": "General screen for an angiogram that no specific angiography tool is made for",
}

DECISION = Decision(
    name="tool-selection",
    prefix="INTERPRETATION",
    question=("An imaging exam is given by its modality and the study description the department typed. "
              "Which tool fits this exam best? Choose the general screen when no specific tool is made "
              "for the body part or the question of the exam."),
    options=PURPOSES,
)


def _regions(modality: str) -> dict[str, list[str]]:
    return registry._REGISTRY.get(modality, {})


def _options(modality: str) -> dict[str, str]:
    return {tool: PURPOSES[tool] for tools in _regions(modality).values() for tool in tools}


def _label(row: int, modality: str, expected: str) -> frozenset[str] | None:
    if not expected:
        return None
    keys = ["*"] if expected == "none" else expected.split("+")
    unknown = [k for k in keys if k not in _regions(modality)]
    if unknown:
        raise ValueError(f"row {row}: the registry has no {modality} region {unknown}")
    return frozenset(tool for k in keys for tool in _regions(modality)[k])


def _exams(source: Path) -> list[tuple[str, str, str]]:
    """(modality, study description, expected region or "") for each exam."""
    if source.suffix.lower() == ".json":
        rows = json.loads(source.read_text())["studyTypes"]
        return [(r["modality"], r["studyDescription"], "") for r in rows]
    with source.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = sorted({"modality", "exam_name"} - set(reader.fieldnames or ()))
        if missing:
            raise ValueError(f"the CSV has no column named {' or '.join(missing)}")
        return [(r["modality"] or "", r["exam_name"] or "", r.get("expected_region") or "") for r in reader]


def cases(source: Path) -> list[Case]:
    exams = _exams(source)
    out = []
    for row, (modality, description, expected) in enumerate(exams, 1):
        modality, description = modality.strip().upper(), description.strip()
        options = _options(modality)
        if len(options) < 2:
            continue   # nothing to choose between: mammography has one tool, an unknown modality none
        out.append(Case(
            id=f"{modality} | {description or '(no description)'}",
            state=f"Modality: {modality}\nStudy description: {description or '(none)'}",
            baseline=frozenset(registry.select_tools(modality, description)),
            label=_label(row, modality, expected.strip()),
            options=options,
        ))
    if len(out) < len(exams):
        print(f"{len(exams) - len(out)} of {len(exams)} exams left out: their modality has fewer than two "
              "tools, so there is nothing to choose", file=sys.stderr)
    return out
