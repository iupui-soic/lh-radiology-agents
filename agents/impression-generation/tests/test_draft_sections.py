"""The pre-sign draft as a whole report (#168): what each section says, and where it comes from."""
from __future__ import annotations

import asyncio
import copy
import itertools
import json

import httpx
import pytest
import yaml
from pydantic import ValidationError

import draft_sections
import handler
import llm_draft
from draft_sections import TEMPLATE
from radagent_common.draft_fields import field, open_fields
from radagent_common.negation import find_asserted_terms, scannable_text
from radagent_common.report_sections import full_text
from radagent_common.validation import validate_skill_output

_ORDER = {"uuid": "ord-1", "concept": {"display": "Chest radiograph"},
          "orderReason": {"display": "Postprocedural pneumothorax",
                          "mappings": [{"display": "ICD-10: J95.811"}]},
          "orderReasonNonCoded": None}
_IMAGES = [{"RequestedTags": {"Modality": "DX", "ViewPosition": view,
                              "SOPClassUID": "1.2.840.10008.5.1.4.1.1.1.1"}} for view in ("PA", "LL")]
_PRIORS = {"priorStudies": [{"ref": "ImagingStudy/1", "modality": "CT", "date": "2025-05-01T10:00:00Z"},
                            {"ref": "ImagingStudy/2", "modality": "CR", "date": "2026-01-02"}]}
_WORDS = [result.word for result in TEMPLATE.screening.values()]


class _Network:
    """Answers the two lookups, and the model when `impression` is what it writes. Any other request
    fails the test."""

    def __init__(self, monkeypatch, order=_ORDER, images=_IMAGES, impression=None):
        self.asked = []
        self.prompts = []      # [system, user] of each question to the model
        self.answers = {"order/ord-1": order, "studies/abc123/instances": images}
        real = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient",
                            lambda **kw: real(**{**kw, "transport": httpx.MockTransport(self._answer)}))
        for name in ("IMPRESSION_LLM_BASE_URL", "IMPRESSION_LLM_MODEL", "IMPRESSION_LLM_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        # Loopback: plain http to any other host needs the opt-in docker-compose.yml gives this agent.
        monkeypatch.setenv("FHIR2_BASE_URL", "http://localhost:8080/openmrs/ws/fhir2/R4")
        if impression:
            draft = json.dumps({"impressionText": impression, "recommendations": ["Read it first."]})
            self.answers["v1/chat/completions"] = {"choices": [{"message": {"content": draft}}]}
            monkeypatch.setenv("IMPRESSION_LLM_BASE_URL", "http://localhost:8000/v1")
            monkeypatch.setenv("IMPRESSION_LLM_MODEL", "a-model")

    def _answer(self, request):
        path = request.url.path.partition("/rest/v1/")[2] or request.url.path.lstrip("/")
        self.asked.append(path)
        assert path in self.answers, f"nothing may read {path} before the report is signed"
        if path == "v1/chat/completions":
            self.prompts.append([m["content"] for m in json.loads(request.content)["messages"]])
        answer = self.answers[path]
        return httpx.Response(answer) if isinstance(answer, int) else httpx.Response(200, json=answer)


def _payload(*positive, modality="DX", order="ServiceRequest/ord-1", ehr=_PRIORS, **extra):
    """A chest film on which these tools reported a finding and the others none."""
    findings = [{"toolId": tool, "status": "COMPLETE" if tool in positive else "STUBBED",
                 "label": tool.removesuffix("-detect").capitalize() + "; screening signal only, not a read"}
                for tool in {**TEMPLATE.screening, **dict.fromkeys(positive)}]
    return {
        "studyContext": {
            "schemaVersion": "1.0.0", "workflowId": "wf_168",
            "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc123", "modality": modality,
                      "studyDescription": "CHEST (PA AND LAT)"},
            "patient": {"fhirPatientId": "Patient/1"},
            "order": {"priority": "routine", **({"fhirServiceRequestId": order} if order else {})},
            "meta": {"traceId": "trc_x", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
        },
        "aiFindings": {"findings": findings}, "ehrContext": ehr, **extra,
    }


def _generate(payload):
    out = asyncio.run(handler.handle("impression.generate", payload))
    validate_skill_output("impression.generate", out)
    return out


def test_the_draft_is_a_whole_report(monkeypatch):
    _Network(monkeypatch)
    out = _generate(_payload("pneumothorax-detect"))
    assert full_text(out["sections"], out["impressionText"]) == """\
EXAMINATION: Chest radiograph; CHEST (PA AND LAT).

INDICATION: Postprocedural pneumothorax.

TECHNIQUE: PA and lateral views.

COMPARISON: CR 2026-01-02, CT 2025-05-01.

FINDINGS:
[[No lines or tubes.]]
[[The lungs are clear.]]
Automated screening reports a pneumothorax; side not stated.
[[The heart and mediastinum are normal in size and contour.]]
[[No acute osseous abnormality.]]

IMPRESSION: Findings are consistent with pneumothorax. Urgent clinical correlation and appropriate \
follow-up recommended."""


def test_before_the_report_is_signed_only_the_order_and_the_image_headers_are_read(monkeypatch):
    """Above all not the study's own report: on the showcase cohort it is the source report."""
    network = _Network(monkeypatch)
    _generate(_payload("pneumothorax-detect"))
    assert sorted(network.asked) == ["order/ord-1", "studies/abc123/instances"]


_POSITIVE = [tools for n in range(1, 5) for tools in itertools.combinations(TEMPLATE.screening, n)]


@pytest.mark.parametrize("positive", _POSITIVE)
def test_the_draft_reports_what_screening_reported_and_leaves_the_rest_to_accept(monkeypatch, positive):
    """Read the way report verification will read it once it is signed."""
    _Network(monkeypatch)
    out = _generate(_payload(*positive))
    reported = [TEMPLATE.screening[tool].word for tool in positive]
    regions = {TEMPLATE.screening[tool].region for tool in positive}
    findings = out["sections"]["findings"]
    assert [line["region"] for line in findings] == list(TEMPLATE.regions)
    assert {line["region"] for line in findings if line["source"] == "ai-screening"} == regions
    text = full_text(out["sections"], "See above.")
    assert open_fields(text) == len(TEMPLATE.regions) - len(regions)
    assert sorted(find_asserted_terms(scannable_text(text), _WORDS)) == sorted(reported)
    assert not {"left", "right", "bilateral"} & draft_sections.words(text), "no tool gives a side"


@pytest.mark.parametrize("positive", _POSITIVE)
def test_the_impression_names_everything_screening_reported(monkeypatch, positive):
    """The FINDINGS lines name every result, and so does the impression the template writes: on its
    own, and in the whole draft the way report verification will read it once it is signed."""
    _Network(monkeypatch)
    out = _generate(_payload(*positive))
    reported = sorted(TEMPLATE.screening[tool].word for tool in positive)
    assert sorted(find_asserted_terms(out["impressionText"], _WORDS)) == reported
    whole = scannable_text(full_text(out["sections"], out["impressionText"]))
    assert sorted(find_asserted_terms(whole, _WORDS)) == reported


@pytest.mark.parametrize("payload", [
    _payload("pneumothorax-detect", modality="CT"),
    _payload("pneumothorax-detect", modality="CT\\DX"),
    _payload("pneumothorax-detect", modality="SR"),
    _payload("pneumothorax-detect", "nodule-detect"),           # a result the template has no line for
    _payload(),                                                 # nothing was found
    _payload("pneumothorax-detect", order=None),                # no order, so no report to draft
    _payload("pneumothorax-detect", report={"conclusion": "Small pneumothorax."}),       # signed
])
def test_any_other_study_gets_the_impression_alone(monkeypatch, payload):
    network = _Network(monkeypatch)
    out = _generate(payload)
    assert out["impressionText"] and "sections" not in out
    assert network.asked == []


@pytest.mark.parametrize("modality", ["CR", "DX", "DX\\SR", "CR,OT"])
def test_our_own_evidence_capture_does_not_make_it_another_kind_of_study(monkeypatch, modality):
    _Network(monkeypatch)
    assert "sections" in _generate(_payload("edema-detect", modality=modality))


# --- each header line ---------------------------------------------------------------------------

@pytest.mark.parametrize("views, text", [
    (["PA", "LL"], "PA and lateral views."),
    (["AP"], "AP view."),
    (["LATERAL", "PA", "AP"], "PA, AP and lateral views."),
    (["PA", "PA", "RL"], "PA and lateral views, 3 images."),
    (["PA", ""], "PA view, 2 images, view not given for 1."),
    (["", "SWIMMERS"], "2 images, view not given."),
    ([""], "1 image, view not given."),
    (["AP LLD", "LPO"], "decubitus and oblique views."),       # LLD is lying on a side, not a side
    ([], "Not available."),
])
def test_technique_says_only_what_the_headers_give(monkeypatch, views, text):
    images = [{"RequestedTags": {"Modality": "DX", "ViewPosition": view}} for view in views]
    _Network(monkeypatch, images=images)
    assert _generate(_payload("edema-detect"))["sections"]["technique"] == text


def _reason(display, *codes):
    return {"orderReason": {"display": display, "mappings": [{"display": f"ICD-10: {c}"} for c in codes]}}


@pytest.mark.parametrize("order, text", [
    (_reason("Human immunodeficiency virus [HIV] disease", "B20"), "Human immunodeficiency virus (HIV) disease."),
    (_reason("Radiology order reason Z99.991", "Z99.991"), "ICD-10 Z99.991."),
    ({"orderReason": None, "orderReasonNonCoded": "fell at home"}, "See the free text on the order."),
    ({"orderReason": None}, "None given."),
])
def test_indication_is_the_reason_on_the_order_or_says_why_not(monkeypatch, order, text):
    _Network(monkeypatch, order={**_ORDER, **order})
    assert _generate(_payload("edema-detect"))["sections"]["indication"] == text


def test_examination_is_named_once_when_the_order_and_the_images_agree(monkeypatch):
    _Network(monkeypatch, order={**_ORDER, "concept": {"display": "Chest (PA and lat)"}})
    assert _generate(_payload("edema-detect"))["sections"]["examination"] == "Chest (PA and lat)."


@pytest.mark.parametrize("ehr, text", [
    ({"priorStudies": []}, "None listed in the chart."),
    ({}, "Not available."),                                      # the chart was never read
    ({"priorStudies": [{"ref": f"ImagingStudy/{d}", "modality": "CR", "date": f"2026-01-0{d}"}
                       for d in range(1, 8)] + [{"ref": "ImagingStudy/x"}]},
     "CR 2026-01-07, CR 2026-01-06, CR 2026-01-05, CR 2026-01-04, CR 2026-01-03 and 3 earlier."),
])
def test_comparison_lists_the_newest_prior_studies(monkeypatch, ehr, text):
    _Network(monkeypatch)
    assert _generate(_payload("edema-detect", ehr=ehr))["sections"]["comparison"] == text


def test_a_source_that_is_down_costs_its_own_lines_and_not_the_draft(monkeypatch, caplog):
    _Network(monkeypatch, order=503, images=404)
    sections = _generate(_payload("edema-detect"))["sections"]
    assert sections["indication"] == sections["technique"] == "Not available."
    assert sections["examination"] == "CHEST (PA AND LAT)."      # the study still names it
    assert len(sections["findings"]) == len(TEMPLATE.regions)
    assert "the order could not be read" in caplog.text and "ord-1" not in caplog.text


def test_a_source_that_is_slow_does_not_hold_the_draft(monkeypatch):
    async def slow(self, order_uuid):
        await asyncio.sleep(1)
        return {"exam": "", "reason": "Too late", "reasonCodes": [], "reasonIsFreeText": False}

    _Network(monkeypatch)
    monkeypatch.setattr(draft_sections, "_LOOKUP_SECONDS", 0.01)
    monkeypatch.setattr(draft_sections.OpenmrsRestClient, "get_order_request", slow)
    assert _generate(_payload("edema-detect"))["sections"]["indication"] == "Not available."


# --- the PI's file ------------------------------------------------------------------------------

@pytest.mark.parametrize("path, value", [
    (("regions", "pleura"), "[[No pleural effusion.]]"),                # the code adds the brackets
    (("regions", "pleura"), "No pleural effusion"),                     # not a sentence
    (("screening", "edema-detect", "region"), "lung"),                  # no such region
    (("screening", "edema-detect", "line"), "Edema [see image]."),
    (("header", "no_indicaton"), "None."),                              # a key nothing reads
    (("impression_examples",), []),
])
def test_a_mistake_in_the_template_stops_the_agent_at_startup(path, value):
    text = (draft_sections.Path(draft_sections.__file__).parent / "draft_template.yaml").read_text("utf-8")
    template = yaml.safe_load(text)
    draft_sections._Template.model_validate(copy.deepcopy(template))
    *parents, last = path
    node = template
    for key in parents:
        node = node[key]
    node[last] = value
    with pytest.raises(ValidationError):
        draft_sections._Template.model_validate(template)


def test_the_examples_name_only_findings_the_check_on_a_draft_knows():
    """A finding copied out of an example is refused by its `word` (_check_presign in llm_draft.py)."""
    for example in TEMPLATE.impression_examples:
        named = [] if example.findings == "none" else example.findings.lower().split(", ")
        assert all(any(word in finding for word in _WORDS) for finding in named), example


# --- the impression, the one part a model writes ------------------------------------------------

_DETERMINISTIC = ("Findings are consistent with pneumothorax. "
                  "Urgent clinical correlation and appropriate follow-up recommended.")


def test_the_model_is_told_the_header_and_never_a_findings_line(monkeypatch):
    network = _Network(monkeypatch, impression="Pneumothorax on automated screening.")
    out = _generate(_payload("pneumothorax-detect"))
    assert out["impressionText"] == field("Pneumothorax on automated screening.")
    [[system, user]] = network.prompts
    assert """
The header of the draft report:
Examination: Chest radiograph; CHEST (PA AND LAT).
Indication: Postprocedural pneumothorax.
Technique: PA and lateral views.
Comparison: CR 2026-01-02, CT 2025-05-01.
""" in user
    for example in TEMPLATE.impression_examples:
        assert json.dumps(example.impression) in system
    for sentence in [*TEMPLATE.regions.values(), *(r.line for r in TEMPLATE.screening.values()), "[["]:
        assert sentence not in system + user


def test_the_model_is_not_given_a_reason_that_has_no_name(monkeypatch):
    """Given a bare code, a model makes up a name for it."""
    network = _Network(monkeypatch, impression="Pneumothorax on automated screening.",
                       order={**_ORDER, **_reason("Radiology order reason Z99.991", "Z99.991")})
    _generate(_payload("pneumothorax-detect"))
    [[system, user]] = network.prompts
    assert "Indication:" not in user and "Z99" not in system + user


def test_a_signed_report_gets_the_prompt_it_always_had(monkeypatch):
    network = _Network(monkeypatch, impression="Small pneumothorax.")
    out = _generate(_payload("pneumothorax-detect", report={"conclusion": "Small pneumothorax."}))
    [[system, user]] = network.prompts
    assert system == llm_draft._SYSTEM_PROMPT and "header of the draft" not in user
    assert out["impressionText"] == "Small pneumothorax.", "a signed report has nothing left to accept"


_FALL = {**_ORDER, "concept": {"display": "Right ribs and chest"}, **_reason("Fall", "W19")}


@pytest.mark.parametrize("impression", [
    "Pneumothorax on automated screening. The lungs are clear.",
    "Pneumothorax on automated screening. No pleural effusion.",
    "Pneumothorax on automated screening. Effusion is not seen.",
    "Pneumothorax on automated screening. The heart is normal in size.",
    "New pneumothorax on automated screening.",
    "Pneumothorax on automated screening, unchanged.",
    "Pneumothorax on automated screening, confirmed by the chest radiograph.",
    "Pneumothorax and consolidation on automated screening.",         # copied, or made up
    "Pneumothorax on automated screening. Compared with the CT, it is larger.",
    "Pneumothorax on automated screening after a fall.",              # the indication as a history
    "Pneumothorax on both PA and lateral views.",                     # nothing looked at both
    "Right pneumothorax on automated screening.",                     # a side only the header has
])
def test_prose_that_says_more_than_the_screening_did_is_not_used(monkeypatch, impression):
    network = _Network(monkeypatch, impression=impression, order=_FALL)
    out = _generate(_payload("pneumothorax-detect"))
    assert out["impressionText"] == _DETERMINISTIC and "sections" in out
    assert len(network.prompts) == 2, "the model was asked, and asked once more"


@pytest.mark.parametrize("tool, impression", [
    ("pneumothorax-detect", "Large pneumothorax on automated screening."),
    ("pneumothorax-detect", "Tension pneumothorax on automated screening."),
    ("edema-detect", "Severe pulmonary edema on automated screening."),
    ("edema-detect", "Pulmonary edema and cardiomegaly on automated screening."),
    ("consolidation-detect", "Consolidation on automated screening, consistent with pneumonia."),
    ("effusion-detect", "Massive pleural effusion on automated screening."),
    ("consolidation-detect", "Consolidation on automated screening, suspicious for malignancy."),
])
def test_prose_that_says_more_than_a_check_can_name_is_a_line_to_accept(monkeypatch, tool, impression):
    """#213: a size, a severity, a diagnosis or a finding no tool screens for gets past _check_presign,
    so the radiologist has to accept the impression as a line, like a FINDINGS line nothing read."""
    _Network(monkeypatch, impression=impression)
    out = _generate(_payload(tool))
    assert out["impressionText"] == field(impression)
    assert full_text(out["sections"], out["impressionText"]).endswith(f"\n\nIMPRESSION: {field(impression)}")


def test_prose_that_names_a_critical_finding_the_flags_lack_is_still_not_used(monkeypatch):
    """One of the wordings on #213: free air is a critical finding since #214, so the check of #141
    refuses it before the mark is reached."""
    network = _Network(monkeypatch,
                       impression="Pneumothorax on automated screening, and free air under the diaphragm.")
    out = _generate(_payload("pneumothorax-detect"))
    assert out["impressionText"] == _DETERMINISTIC
    assert len(network.prompts) == 2, "the model was asked, and asked once more"


@pytest.mark.parametrize("impression, line", [
    ("Pneumothorax on automated\nscreening.", "Pneumothorax on automated screening."),
    ("Pneumothorax [on automated screening.", "Pneumothorax (on automated screening."),
    ("Pneumothorax on automated screening].", "Pneumothorax on automated screening)."),
])
def test_the_impression_is_one_line_with_one_mark(monkeypatch, impression, line):
    """The impression is one line, as each FINDINGS line is. Only the marks are square brackets, as
    in draft_sections._sentence, because the report form reads two brackets in a row as a mark."""
    _Network(monkeypatch, impression=impression)
    out = _generate(_payload("pneumothorax-detect"))
    assert out["impressionText"] == field(line) and open_fields(out["impressionText"]) == 1


def test_an_impression_without_sections_is_a_line_to_accept_too(monkeypatch):
    """A study the template does not describe gets the impression alone, and _check_presign does not
    run on it at all."""
    _Network(monkeypatch, impression="Pneumothorax on automated screening.")
    out = _generate(_payload("pneumothorax-detect", modality="CT"))
    assert out["impressionText"] == field("Pneumothorax on automated screening.") and "sections" not in out


@pytest.mark.parametrize("impression", [
    "Pneumothorax on automated screening.",
    "Automated screening reports a pneumothorax, an abnormal finding to read with other findings first.",
])
def test_prose_that_says_what_the_screening_did_is_used(monkeypatch, impression):
    _Network(monkeypatch, impression=impression,
             order={**_ORDER, **_reason("Other abnormal findings with imaging", "R93")})
    assert _generate(_payload("pneumothorax-detect"))["impressionText"] == field(impression)


def test_a_word_the_indication_shares_with_a_reported_finding_is_not_a_repeat(monkeypatch):
    """The order asks about a pneumothorax, and screening reports one."""
    _Network(monkeypatch, impression="Pneumothorax on automated screening.")
    assert _generate(_payload("pneumothorax-detect"))["impressionText"] == field(
        "Pneumothorax on automated screening.")
