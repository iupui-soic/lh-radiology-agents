"""Official names for the ICD-10 codes the cohort brings without one (#157).

The cohort's problem lists name most of their codes, but the showcase's order reasons arrive bare,
so the loader named their concepts "Radiology order reason <code>" and the RIS order page showed
exactly that instead of what made the study urgent. These are the CMS ICD-10-CM code titles
(public domain). Add a line when a cohort brings another bare reason code.
"""
from __future__ import annotations

# Keyed without the dot: manifests spell a code both ways ("J95.811", "J95811").
ICD10CM_NAMES = {
    "J95811": "Postprocedural pneumothorax",
}


def name_for(codes: list[str]) -> str:
    """The display name for a code set: each code's title, joined. Empty when any code has none,
    so a half-named set keeps the loader's placeholder rather than a misleading partial name."""
    names = []
    for code in sorted({c.strip().upper().replace(".", "") for c in codes if c and c.strip()}):
        name = ICD10CM_NAMES.get(code)
        if not name:
            return ""
        names.append(name)
    return "; ".join(names)
