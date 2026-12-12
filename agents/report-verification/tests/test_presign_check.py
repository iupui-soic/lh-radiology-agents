"""report.presignCheck (#164): the post-sign rule library, run before Complete on a draft read by id.

Parity is the point. On the fixture reports, given the same inputs, the check names exactly the
rules and severities post-sign report.verify would, and predicts its status. It never takes report
text, never returns it, and a draft it could not read is reported as unread, never as PASS.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

import handler
from handler import handle
from radagent_common.validation import ContractError, validate_skill_output

FIXTURES = Path(__file__).resolve().parents[3] / "mocks" / "fixtures"
REPORTS = {d["id"]: d for d in (json.loads(p.read_text())
                                for p in sorted(FIXTURES.glob("diagnosticreport.*.final.json")))}
# The fixture reports never name a bleed, a laterality clash, a findings-only body or a bad
# BI-RADS code, so on their own they would leave the EHR packet and several rules unexercised: a
# check that dropped ehrContext would still look in parity. These short drafts (the same synthetic
# phrasings test_handler.py uses) make every input that a rule reads reach one.
TARGETED = {
    "draft-hemothorax": "FINDINGS: Moderate right hemothorax.",
    "draft-laterality": "Nodule seen in the right upper lobe.",
    "draft-findings-only": "FINDINGS: Stable chest. No acute process.\nTECHNIQUE: PA and lateral.",
    "draft-birads": "IMPRESSION: BI-RADS 4 suspicious mass, left breast.",
    "draft-birads-range": "BI-RADS 7. Breast density C.",
    "draft-field-left": "FINDINGS: [[No pleural effusion or pneumothorax.]]\nIMPRESSION: Normal chest.",
}
DRAFTS = {**{rid: d["conclusion"] for rid, d in REPORTS.items()}, **TARGETED}

SAMPLE_CONTEXT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_test",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc", "modality": "CT"},
    "patient": {"fhirPatientId": "Patient/1"}, "order": {},
    "meta": {"traceId": "t", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
}

_CRITICAL = {"impressionText": "Critical finding.",
             "criticalFlags": [{"label": "pneumothorax", "severity": "critical"}],
             "recommendations": []}
# Input packs crossed with every fixture report. Between them they walk PASS, WARN and FAIL (pinned
# by test_the_parity_matrix_reaches_every_status_and_every_input_a_rule_reads), so parity is checked
# where the rules actually fire.
PACKS = {
    "report only": {},
    "routine impression": {"impression": {"impressionText": "See report.", "criticalFlags": [],
                                          "recommendations": [{"text": "Routine follow-up."}]}},
    "critical impression": {"impression": _CRITICAL},
    "anticoagulated patient": {"impression": {"impressionText": "See report.", "criticalFlags": [],
                                              "recommendations": [{"text": "Routine follow-up."}]},
                               "ehrContext": {"medicationFlags": {"onAnticoagulant": True}}},
    "left nodule impression": {"impression": {"impressionText": "Left upper lobe nodule.",
                                              "criticalFlags": [], "recommendations": []}},
}


class _FixtureFhir:
    """Serves get_report_conclusion from the fixture reports in place of fhir2, as the walking
    skeleton's _DemoFhir does."""

    def __init__(self, conclusions: dict):
        self._conclusions = conclusions

    async def get_report_conclusion(self, report_id):
        return self._conclusions.get(report_id)


class _DownFhir:
    async def get_report_conclusion(self, report_id):
        raise RuntimeError("fhir2 unreachable")


@pytest.fixture(autouse=True)
def _fixture_fhir(monkeypatch):
    monkeypatch.setattr(handler, "_FHIR", _FixtureFhir(DRAFTS))


def _payload(report_id: str, pack: dict) -> dict:
    # A fresh copy per call: the rules enrich report/impression in place, and a report dict that
    # report.verify had already parsed would carry a `body` the pre-sign check rightly refuses.
    payload = copy.deepcopy(pack)
    payload.update(studyContext=SAMPLE_CONTEXT, report={"diagnosticReportId": report_id})
    return payload


async def _both(report_id: str, pack: dict) -> tuple[dict, dict]:
    verified = await handle("report.verify", _payload(report_id, pack))
    checked = await handle("report.presignCheck", _payload(report_id, pack))
    validate_skill_output("report.verify", verified)
    validate_skill_output("report.presignCheck", checked)
    return verified, checked


def test_every_fixture_report_is_in_play():
    """One report per scenario, each under its own id and with a conclusion. The count is read
    from the fixtures folder, so a new scenario joins the matrix without a change here."""
    scenarios = list(FIXTURES.glob("studycontext.*.json"))
    assert len(REPORTS) == len(scenarios) >= 5
    assert all(d.get("conclusion") for d in REPORTS.values())


@pytest.mark.parametrize("pack", sorted(PACKS))
@pytest.mark.parametrize("report_id", sorted(DRAFTS))
async def test_names_the_same_rules_as_post_sign_verification(report_id, pack):
    verified, checked = await _both(report_id, PACKS[pack])
    assert checked["draftRead"] is True
    assert checked["statusIfSigned"] == verified["verificationStatus"]
    assert checked["issues"] == [{"ruleId": i["ruleId"], "severity": i["severity"]}
                                 for i in verified["issues"]]


async def test_the_parity_matrix_reaches_every_status_and_every_input_a_rule_reads():
    """Parity only means something where rules fire. Across the matrix every status appears, and so
    does a rule driven by each input a rule reads: the body's sections, the impression text and its
    flags, the impression-vs-body laterality, the parsed BI-RADS code, and the EHR packet. No rule
    reads aiFindings today."""
    statuses, rules = set(), set()
    for report_id in DRAFTS:
        for pack in PACKS.values():
            _, checked = await _both(report_id, pack)
            statuses.add(checked["statusIfSigned"])
            rules |= {i["ruleId"] for i in checked["issues"]}
    assert {"PASS", "WARN", "FAIL"} <= statuses
    assert {"impression-section-present", "empty-impression", "critical-comm-required",
            "critical-finding-unflagged", "laterality-consistency", "mammo-birads-code-valid",
            "anticoagulant-bleed-unaddressed", "draft-field-left"} <= rules, rules


@pytest.mark.parametrize("report_id", sorted(REPORTS))
async def test_the_result_never_carries_the_draft_text(report_id):
    _, checked = await _both(report_id, PACKS["critical impression"])
    blob = json.dumps(checked).lower()
    for piece in re.split(r"[.\n]", REPORTS[report_id]["conclusion"]):
        piece = piece.strip().lower()
        if len(piece) > 12:
            assert piece not in blob


@pytest.mark.parametrize("report", [
    {"diagnosticReportId": "report-cxr-001", "conclusion": "Large left pneumothorax."},
    {"diagnosticReportId": "report-cxr-001", "body": {"present": True, "text": "Large left pneumothorax."}},
], ids=["inline conclusion", "pre-parsed body"])
async def test_report_text_in_the_request_is_refused(report):
    with pytest.raises(ValueError, match="does not take report text"):
        await handle("report.presignCheck", {"studyContext": SAMPLE_CONTEXT, "report": report})


async def test_a_draft_id_is_required():
    with pytest.raises(ValueError, match="needs report.diagnosticReportId"):
        await handle("report.presignCheck", {"studyContext": SAMPLE_CONTEXT, "report": {}})


@pytest.mark.parametrize("fhir", [_DownFhir(), _FixtureFhir({}), _FixtureFhir({"report-cxr-001": "   "})],
                         ids=["fhir2 down", "no such draft", "blank draft"])
async def test_an_unreadable_draft_is_unread_never_pass(monkeypatch, fhir):
    """With a critical impression, report.verify on an empty body still FAILs; the check must not
    turn 'could not read the draft' into a verdict either way."""
    monkeypatch.setattr(handler, "_FHIR", fhir)
    out = await handle("report.presignCheck", {"studyContext": SAMPLE_CONTEXT,
                                               "report": {"diagnosticReportId": "report-cxr-001"},
                                               "impression": _CRITICAL})
    validate_skill_output("report.presignCheck", out)
    assert out["draftRead"] is False
    assert "statusIfSigned" not in out
    assert out["issues"] == []


def _output(**fields) -> dict:
    out = {"schemaVersion": "1.0.0", "workflowId": "wf_test", "agentVersion": handler.AGENT_VERSION,
           "checkedAt": "2026-11-28T00:00:00Z"}
    out.update(fields)
    return out


@pytest.mark.parametrize("bad", [
    _output(draftRead=False, statusIfSigned="PASS", issues=[]),
    _output(draftRead=False, issues=[{"ruleId": "empty-impression", "severity": "WARN"}]),
    _output(draftRead=True, issues=[]),
    _output(draftRead=True, statusIfSigned="WARN",
            issues=[{"ruleId": "laterality-consistency", "severity": "WARN", "message": "says left"}]),
], ids=["unread with a status", "unread with issues", "read without a status", "issue with a message"])
def test_the_contract_rejects(bad):
    with pytest.raises(ContractError):
        validate_skill_output("report.presignCheck", bad)
