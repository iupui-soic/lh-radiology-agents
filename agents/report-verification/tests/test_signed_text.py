"""A signed report longer than fhir2's `conclusion` is verified whole (#168).

The report takes the real path here: ris-sign-bridge writes it, `Fhir2Client` reads it back, and
report.verify runs the rules on it. Only the fhir2 server between them is a stand-in.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import httpx
import pytest

import handler
from handler import handle
from radagent_common.fhir_client import Fhir2Client
from radagent_common.validation import validate_skill_output

MIMIC = str(Path(__file__).resolve().parents[3] / "scripts" / "mimic")
sys.path.append(MIMIC)
import ris_sign_bridge as bridge  # noqa: E402
sys.path.remove(MIMIC)

CONTEXT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_test",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc", "modality": "CR"},
    "patient": {"fhirPatientId": "Patient/pat-1"}, "order": {},
    "meta": {"traceId": "t", "emittedAt": "2026-12-12T00:00:00Z", "source": "test"},
}
NORMAL = "The heart is normal in size and the bones are intact. " * 25


class _Fhir2:
    """What the deployed fhir2 4.1.0 does with these two resources (checked live on 2026-12-12)."""

    def __init__(self, concepts=("5c2e9d5a-1aa7-5cfd-930c-264a0c7118ab",)):
        self.concepts = concepts
        self.rows = {"DiagnosticReport/dr-1": {"resourceType": "DiagnosticReport", "id": "dr-1",
                                               "status": "preliminary"}}

    def get(self, path, params=None):
        if path == "Observation":
            return {"entry": [{"resource": r} for k, r in self.rows.items() if k.startswith(path)]}
        return json.loads(json.dumps(self.rows[path]))

    def post(self, res, body):
        if body["code"]["coding"][0]["code"] not in self.concepts:
            self._refuse(422)
        rid = f"o-{len(self.rows)}"
        self.rows[f"{res}/{rid}"] = json.loads(json.dumps({**body, "id": rid}))
        return self.rows[f"{res}/{rid}"]

    def put(self, res, rid, body):
        if len(body.get("conclusion") or "") > 1024:
            self._refuse(422)
        self.rows[f"{res}/{rid}"] = json.loads(json.dumps(body))
        return body

    @staticmethod
    def _refuse(status):
        request = httpx.Request("POST", "http://fhir2")
        raise httpx.HTTPStatusError("refused", request=request,
                                    response=httpx.Response(status, request=request))


def _sign(monkeypatch, server, html):
    """Sign `html` in the RIS and let the bridge carry it to `server`."""
    class _Client:
        _fget, _fpost, _fput = staticmethod(server.get), staticmethod(server.post), staticmethod(server.put)

        def order_for_accession(self, accession):
            return {"patient_uuid": "pat-1", "order_uuid": "o"}

        def find_seeded_report(self, patient, order):
            return "dr-1"
    monkeypatch.setattr(bridge, "completed_reports", lambda conn: [
        (7, html, "s1", "Jake", "Doctor", "prov-1", datetime(2026, 12, 12, 10, 0))])
    monkeypatch.setattr(bridge, "FULL_TEXT_RETRY_SECONDS", 0)
    bridge.bridge_cycle(None, _Client(), set(), {})
    return server.rows["DiagnosticReport/dr-1"]


def _verify(monkeypatch, server):
    """report.verify on what `server` holds, and the report body its rules were given."""
    client, seen = Fhir2Client(), {}

    async def get(path, params=None):
        return server.get(path, params)
    client._get = get
    monkeypatch.setattr(handler, "_FHIR", client)
    run = handler.run_rules
    monkeypatch.setattr(handler, "run_rules",
                        lambda ctx, rules: seen.update(ctx["report"]["body"]) or run(ctx, rules))
    out = asyncio.run(handle("report.verify", {
        "studyContext": CONTEXT, "report": {"diagnosticReportId": "dr-1"},
        "impression": {"impressionText": "See report.", "criticalFlags": [], "recommendations": []}}))
    validate_skill_output("report.verify", out)
    return out, seen


def test_the_findings_the_cut_would_drop_are_read_and_checked(monkeypatch):
    html = (f"<p>INDICATION: Chest pain.</p>\r\n<p>FINDINGS:<br />Large left pneumothorax.<br />{NORMAL}</p>"
            "\r\n<p>IMPRESSION: See the findings.</p>")
    server = _Fhir2()
    report = _sign(monkeypatch, server, html)
    assert "pneumothorax" not in report["conclusion"], "the cut must really drop the finding"
    out, body = _verify(monkeypatch, server)
    assert body["sections"]["findings"].startswith("Large left pneumothorax.\nThe heart is normal")
    assert "[TRUNCATED" not in body["text"]
    assert [i["ruleId"] for i in out["issues"]] == ["critical-finding-unflagged"]


def test_a_draft_field_in_the_cut_part_still_fails_the_report(monkeypatch):
    html = (f"<p>FINDINGS:<br />[[No pleural effusion or pneumothorax.]]<br />{NORMAL}</p>"
            "<p>IMPRESSION: Normal chest.</p>")
    server = _Fhir2()
    assert "[[" not in _sign(monkeypatch, server, html)["conclusion"]
    out, _ = _verify(monkeypatch, server)
    assert out["verificationStatus"] == "FAIL" and out["requiresHumanReview"] is True
    (issue,) = out["issues"]
    assert (issue["ruleId"], issue["severity"]) == ("draft-field-left", "FAIL")
    assert "effusion" not in issue["message"], "a rule message never quotes the report"


def test_a_stack_without_the_concept_verifies_the_cut_report_as_before(monkeypatch):
    server = _Fhir2(concepts=())
    report = _sign(monkeypatch, server, f"<p>FINDINGS: {NORMAL}</p><p>IMPRESSION: Normal chest.</p>")
    assert report["status"] == "final" and "result" not in report
    out, body = _verify(monkeypatch, server)
    assert body["text"].startswith("[TRUNCATED") and body["sections"]["impression"] == "Normal chest."
    assert out["verificationStatus"] == "PASS"


@pytest.mark.parametrize("text, count", [
    ("FINDINGS: [[No pleural effusion.]]\nIMPRESSION: Normal chest.", "1 pre-filled draft line in"),
    ("FINDINGS: [[No lines.]]\n[[Clear lungs.]]\nIMPRESSION: Normal chest.", "2 pre-filled draft lines in"),
    ("FINDINGS: Small effusion.]]\nIMPRESSION: Small effusion.", "1 pre-filled draft line in"),
])
def test_a_field_left_in_any_report_fails_it(text, count):
    out = asyncio.run(handle("report.verify", {
        "studyContext": CONTEXT, "report": {"conclusion": text},
        "impression": {"impressionText": "See report.", "criticalFlags": [], "recommendations": []}}))
    validate_skill_output("report.verify", out)
    assert out["verificationStatus"] == "FAIL"
    assert [i["ruleId"] for i in out["issues"]] == ["draft-field-left"] and count in out["issues"][0]["message"]
