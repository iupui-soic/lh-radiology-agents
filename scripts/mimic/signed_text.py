"""A signed report's full text, beside fhir2's 1024-character `conclusion` (#168).

`conclusion` keeps the cut text, as before, so everything that reads it still works. The full text
is a text Observation the report's `result` points to, under a concept of its own, so it is never
mistaken for another result. `Fhir2Client.get_report_conclusion` follows the link.
"""
from __future__ import annotations
import os
from datetime import datetime, timezone

import httpx

# Provisioned by docker/openmrs/bootstrap_presign_concept.py, read by radagent_common.fhir_client.
# libs/radagent-common/tests/test_presign_concept_drift.py holds the three together.
DEFAULT_CONCEPT = "5c2e9d5a-1aa7-5cfd-930c-264a0c7118ab"


def _concept() -> str:
    return os.environ.get("FHIR2_SIGNED_REPORT_TEXT_CONCEPT", DEFAULT_CONCEPT)


def _is_ours(resource: dict) -> bool:
    codings = (resource.get("code") or {}).get("coding") or []
    return any(c.get("code") == _concept() for c in codings)


def _of_this_sign(obs: dict, text: str, when: str | None) -> bool:
    """Two studies of one patient can be signed with the same words, so the time must match too.
    fhir2 gives an instant back without its milliseconds, so the two are compared as times."""
    if not _is_ours(obs) or obs.get("valueString") != text:
        return False
    stored = obs.get("effectiveDateTime")
    return not when or bool(stored) and datetime.fromisoformat(stored) == datetime.fromisoformat(when)


def write(c, patient_uuid: str, text: str, when: str | None) -> str:
    """Put the full text in the patient's chart and return its reference.

    The report is saved after this, and a save that fails is tried again every cycle. So the text of
    this same sign is used again when the chart already has it, or every try would add a copy.
    `_count` because fhir2 otherwise returns the 10 oldest only."""
    found = c._fget("Observation", {"patient": patient_uuid, "code": _concept(), "_count": "100"})
    for entry in found.get("entry") or []:
        obs = entry.get("resource") or {}
        if obs.get("id") and _of_this_sign(obs, text, when):
            return f"Observation/{obs['id']}"
    obs = c._fpost("Observation", {
        "resourceType": "Observation",
        "status": "final",
        "code": {"coding": [{"code": _concept()}], "text": "Signed radiology report text"},
        "subject": {"reference": f"Patient/{patient_uuid}"},
        "effectiveDateTime": when or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "valueString": text,
    })
    return f"Observation/{obs['id']}"


def unlink(c, report: dict) -> list[str]:
    """Take the signed-text links off `report`'s `result`, in place, and return their references.
    Every other result stays. Without this, a new sign or a restage would keep the last text."""
    kept, ours = [], []
    for link in report.get("result") or []:
        ref = link.get("reference") or ""
        if ref.startswith("Observation/") and _is_ours(c._fget(ref)):
            ours.append(ref)
        else:
            kept.append(link)
    if ours:
        report["result"] = kept
        if not kept:
            del report["result"]
    return ours


def void(c, refs: list[str]) -> None:
    """Void texts no report points to any more; OpenMRS keeps the row for audit. Best-effort: the
    report is already saved without them."""
    for ref in refs:
        try:
            c._fdelete(ref)
        except httpx.HTTPError as e:
            print(f"could not void the old signed text {ref}: {e!r}", flush=True)
