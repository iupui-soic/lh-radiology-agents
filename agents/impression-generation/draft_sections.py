"""The pre-sign draft as a whole report (#168): the sections around the impression.

No model writes any of this. The header sections come from the order, the DICOM headers and the prior
studies, and a section whose source is empty says so. FINDINGS has one line per region: what a
positive screening result says, or a sentence in [[ ]] for the radiologist to check and accept,
because nothing read the image there. The wording is the PI's, in draft_template.yaml.

Nothing here reads the study's own report. On the showcase cohort that is the source report the
radiologist is about to write.
"""
from __future__ import annotations
import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from radagent_common.draft_fields import field
from radagent_common.openmrs_rest import OpenmrsRestClient
from radagent_common.orthanc_client import OrthancClient

_log = logging.getLogger(__name__)

# A header line is not worth a long wait in front of the radiologist's read.
_LOOKUP_SECONDS = 5.0
_PRIORS_SHOWN = 5
# Words the header may share with any impression.
_COMMON_WORDS = frozenset({"with", "from", "other", "abnormal", "finding", "findings", "imaging",
                           "image", "images"})

_Sentence = Annotated[str, Field(pattern=r"^[^\[\]]+\.$")]   # a full stop, and no square brackets


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Screening(_Model):
    region: str
    line: _Sentence
    word: str = Field(pattern=r"^[a-z]+$")


class _Header(_Model):
    not_available: _Sentence
    no_indication: _Sentence
    free_text_indication: _Sentence
    no_comparison: _Sentence


class _Example(_Model):
    findings: str
    impression: _Sentence
    recommendations: list[_Sentence]


class _Template(_Model):
    regions: dict[str, _Sentence] = Field(min_length=1)
    screening: dict[str, _Screening]
    header: _Header
    impression_examples: list[_Example] = Field(min_length=2, max_length=3)

    @model_validator(mode="after")
    def _every_result_has_its_region(self) -> "_Template":
        for tool, result in self.screening.items():
            if result.region not in self.regions:
                raise ValueError(f"{tool} names the region {result.region!r}, which has no line")
        return self


TEMPLATE = _Template.model_validate(
    yaml.safe_load(Path(__file__).with_name("draft_template.yaml").read_text(encoding="utf-8")))


@dataclass(frozen=True)
class DraftReport:
    """The sections, and what the model that writes the impression is told and held to."""
    sections: dict[str, Any]        # `sections` in contracts/skills/impression.schema.json
    header: str                     # the header facts for the prompt; never a FINDINGS line
    unreported: frozenset[str]      # the findings no tool reported
    header_words: frozenset[str]    # what the indication and the technique say and nothing else does


async def build(ctx: dict, ehr_context: dict, reported_by: set[str]) -> DraftReport | None:
    """The report around the impression, or None for a study the template does not describe (one that
    is not a radiograph, or with a positive result the template has no line for) and for one without
    an order, which has no report to draft.

    `reported_by` holds the tools with a COMPLETE finding, which is always a positive one."""
    study = ctx["study"]
    order_uuid = (ctx.get("order") or {}).get("fhirServiceRequestId", "").removeprefix("ServiceRequest/")
    if not (order_uuid and _is_a_radiograph(study.get("modality") or "")
            and reported_by and reported_by <= TEMPLATE.screening.keys()):
        return None
    order, views = await asyncio.gather(
        _look_up("order", lambda: OpenmrsRestClient().get_order_request(order_uuid)),
        _look_up("image headers", lambda: OrthancClient().get_study_views(study["orthancStudyId"])),
    )
    examination = _examination(order, study.get("studyDescription") or "")
    technique = _technique(views or [])
    comparison = _comparison(ehr_context)
    named_reason = (order or {}).get("reason") or ""
    # A reason with no name is left out of the prompt: given a bare code, a model makes a name up
    # for it (see _summarize_ehr_context in llm_draft.py).
    header = [f"Examination: {examination}", f"Technique: {technique}", f"Comparison: {comparison}"]
    if named_reason:
        header.insert(1, f"Indication: {_sentence(named_reason)}")
    findings = [_finding(region, unread, reported_by) for region, unread in TEMPLATE.regions.items()]
    return DraftReport(
        sections={
            "examination": examination,
            "indication": _indication(order),
            "technique": technique,
            "comparison": comparison,
            "findings": findings,
        },
        header="\n".join(header),
        unreported=frozenset(result.word for tool, result in TEMPLATE.screening.items()
                             if tool not in reported_by),
        header_words=words(named_reason, technique) - _COMMON_WORDS - words(
            examination, *(line["text"] for line in findings if line["source"] == "ai-screening")),
    )


async def _look_up(what: str, ask: Callable[[], Awaitable[Any]]) -> Any:
    """The answer, or None. A draft without this header line is better than no draft."""
    try:
        return await asyncio.wait_for(ask(), _LOOKUP_SECONDS)
    except Exception as e:  # noqa: BLE001 - every failure here means the same: the line says so
        _log.warning("pre-sign draft: the %s could not be read: %s", what, type(e).__name__)
        return None


def _is_a_radiograph(modality: str) -> bool:
    """`modality` is Orthanc's ModalitiesInStudy, such as "CR" or "DX\\SR". The template describes a
    chest radiograph, so a study that holds a CT as well is not for it."""
    images = {m.strip() for m in re.split(r"[\\,]", modality.upper())} - {"OT", "SR", "PR", "KO", ""}
    return bool(images) and images <= {"CR", "DX"}


def _sentence(text: str) -> str:
    """One line with a full stop. Square brackets become round ones: only a line to accept has them,
    and ICD-10 names such as "Human immunodeficiency virus [HIV] disease" do too."""
    return " ".join(text.replace("[", "(").replace("]", ")").split()).rstrip(" .;,") + "."


def words(*texts: str) -> frozenset[str]:
    """The words of four letters and more."""
    return frozenset(re.findall(r"[a-z]{4,}", " ".join(texts).lower()))


def _examination(order: dict | None, description: str) -> str:
    names = [name for name in ((order or {}).get("exam") or "", description) if name.strip()]
    if len(names) == 2 and names[0].strip().lower() == names[1].strip().lower():
        names.pop()
    return _sentence("; ".join(names)) if names else TEMPLATE.header.not_available


def _indication(order: dict | None) -> str:
    if order is None:
        return TEMPLATE.header.not_available
    parts = []
    if order["reason"]:
        parts.append(_sentence(order["reason"]))
    elif order["reasonCodes"]:
        parts.append(_sentence("ICD-10 " + ", ".join(order["reasonCodes"])))
    if order["reasonIsFreeText"]:
        parts.append(TEMPLATE.header.free_text_indication)
    return " ".join(parts) or TEMPLATE.header.no_indication


def _view(position: str) -> str:
    """A DICOM ViewPosition in words, or "" for one this does not know. Never a side: "LL" is a
    lateral view of both lungs, and verification reads "left" anywhere in the text as a side."""
    if position.endswith(("LLD", "RLD")) or "DECUB" in position:
        return "decubitus"
    if position in ("LL", "RL") or "LATERAL" in position:
        return "lateral"
    if position in ("LAO", "RAO", "LPO", "RPO", "LLO", "RLO"):
        return "oblique"
    first = position.split(" ")[0]
    return first if first in ("PA", "AP") else ""


def _technique(positions: list[str]) -> str:
    """The views, such as "PA and lateral views.", with the number of images where it says more."""
    if not positions:
        return TEMPLATE.header.not_available
    views = [_view(p) for p in positions]
    images = f"{len(views)} image" + ("s" if len(views) > 1 else "")
    named = [v for v in ("PA", "AP", "lateral", "decubitus", "oblique") if v in views]
    if not named:
        return f"{images}, view not given."
    text = " and ".join(filter(None, [", ".join(named[:-1]), named[-1]])) + " view" + ("s" if named[1:] else "")
    if len(named) < len(views):
        text += f", {images}"
    if unnamed := views.count(""):
        text += f", view not given for {unnamed}"
    return text + "."


def _comparison(ehr_context: dict) -> str:
    """The prior studies, newest first: "CR 2026-01-02, CT 2025-05-01."."""
    if not ehr_context:
        return TEMPLATE.header.not_available
    newest = sorted(ehr_context.get("priorStudies") or [], key=lambda p: p.get("date") or "", reverse=True)
    if not newest:
        return TEMPLATE.header.no_comparison
    shown = [" ".join(filter(None, [p.get("modality") or "Study", (p.get("date") or "")[:10]]))
             for p in newest[:_PRIORS_SHOWN]]
    earlier = len(newest) - len(shown)
    return _sentence(", ".join(shown) + (f" and {earlier} earlier" if earlier else ""))


def _finding(region: str, unread: str, reported_by: set[str]) -> dict[str, str]:
    reported = [result.line for tool, result in TEMPLATE.screening.items()
                if tool in reported_by and result.region == region]
    return {"region": region, "text": " ".join(reported) or field(unread),
            "source": "ai-screening" if reported else "template"}
