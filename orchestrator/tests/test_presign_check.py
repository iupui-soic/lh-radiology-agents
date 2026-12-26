"""The check before Complete (#164): GET /internal/reports/{report_id}/presign-check, and the two
steps behind it.

A draft has to be told what its signed report would be told. That report.presignCheck and
report.verify agree on the same inputs is pinned in the verifier's own tests; here, that a draft gets
the inputs a signed report gets.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
import pytest
from httpx import ASGITransport

pytest.importorskip("temporalio", reason="temporalio not installed")

from temporalio import activity  # noqa: E402
from temporalio.client import WorkflowQueryFailedError  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

import orchestrator.ingress as ingress  # noqa: E402
import orchestrator.presign_check as presign_check  # noqa: E402
from orchestrator.ingress_store import IngressStore  # noqa: E402
from orchestrator.state import TASK_QUEUE  # noqa: E402
from orchestrator.workflow import StudyWorkflow  # noqa: E402
from radagent_common.fhir_models import DiagnosticReport  # noqa: E402

TOKEN = "internal-test-secret"
DRAFT_ID = "3f0c6a52-0000-4000-8000-0000000000d1"
WF = "wf_presign_1"
DRAFT_TEXT = "Moderate right pneumothorax."

STUDY_CONTEXT = {
    "schemaVersion": "1.0.0",
    "workflowId": WF,
    "study": {"studyInstanceUID": "1.2.3.4.5", "orthancStudyId": "orthanc-1", "modality": "CR"},
    "patient": {"fhirPatientId": "Patient/p-1"},
    "order": {"fhirServiceRequestId": "ServiceRequest/sr-1"},
    "meta": {"traceId": "trace-1", "emittedAt": "2026-12-01T00:00:00Z", "source": "test"},
}
EHR = {"medicationFlags": {"onAnticoagulant": True}, "summary": "made-up chart context"}
AI = {"findings": [{"toolId": "pneumothorax-detect", "status": "COMPLETE", "label": "Pneumothorax"}]}
INPUTS = {"studyContext": STUDY_CONTEXT, "ehrContext": EHR, "aiFindings": AI}

IMPRESSION = {
    "schemaVersion": "1.1.0", "workflowId": WF,
    "impressionText": "Findings are consistent with pneumothorax.",
    "structuredFindings": [], "recommendations": [],
    "criticalFlags": [{"label": "pneumothorax", "severity": "critical"}],
    "agentVersion": "0.17.0", "generatedAt": "2026-12-01T00:01:00Z",
}
CHECKED = {
    "schemaVersion": "1.0.0", "workflowId": WF, "draftRead": True, "statusIfSigned": "FAIL",
    "issues": [{"ruleId": "critical-comm-required", "severity": "FAIL"},
               {"ruleId": "impression-section-present", "severity": "WARN"}],
    "agentVersion": "0.14.0", "checkedAt": "2026-12-01T00:01:01Z",
}


def _draft(**changes: Any) -> DiagnosticReport:
    return DiagnosticReport.model_validate({
        "id": DRAFT_ID, "status": "preliminary",
        "meta": {"lastUpdated": "2026-12-01T00:00:30+00:00"},
        "subject": {"reference": "Patient/p-1"},
        "basedOn": [{"reference": "ServiceRequest/sr-1"}],
        "conclusion": DRAFT_TEXT, **changes})


class _Agents:
    """Stands in for call_agent_skill. An answer that is an exception is raised."""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {"impression.generate": IMPRESSION,
                                        "report.presignCheck": CHECKED}
        self.calls: list[tuple[str, str, dict]] = []

    async def __call__(self, base_url: str, skill_id: str, payload: dict) -> dict:
        self.calls.append((base_url, skill_id, payload))
        answer = self.answers[skill_id]
        if isinstance(answer, Exception):
            raise answer
        return answer

    @property
    def asked(self) -> list[str]:
        return [skill_id for _, skill_id, _ in self.calls]


class _Rig:
    """The ingress with one draft in fhir2, its study in the index and a workflow that answers."""

    def __init__(self) -> None:
        self.agents = _Agents()
        self.draft: Any = _draft()
        self.inputs: Any = INPUTS
        self.reads: list[str] = []
        self.queried: list[tuple[str, Any]] = []

    async def get_diagnostic_report(self, report_id: str) -> Any:
        self.reads.append(report_id)
        if isinstance(self.draft, Exception):
            raise self.draft
        return self.draft

    async def temporal(self) -> "_Rig":
        return self

    def get_workflow_handle(self, workflow_id: str) -> Any:
        rig = self

        class Handle:
            async def query(self, q: Any) -> Any:
                rig.queried.append((workflow_id, q))
                if isinstance(rig.inputs, Exception):
                    raise rig.inputs
                return rig.inputs

        return Handle()

    def ask(self, report_id: str = DRAFT_ID, token: str | None = TOKEN) -> httpx.Response:
        async def go() -> httpx.Response:
            async with httpx.AsyncClient(transport=ASGITransport(app=ingress.app),
                                         base_url="http://t") as c:
                return await c.get(f"/internal/reports/{report_id}/presign-check",
                                   headers={} if token is None else {"X-Internal-Token": token})
        return asyncio.run(go())


@pytest.fixture()
def rig(monkeypatch, tmp_path) -> _Rig:
    rig = _Rig()
    store = IngressStore(str(tmp_path / "ingress.sqlite"))
    store.put_index("ServiceRequest/sr-1", WF)
    monkeypatch.setattr(ingress, "_STORE", store)
    monkeypatch.setattr(ingress, "INTERNAL_API_TOKEN", TOKEN)
    monkeypatch.setattr(ingress, "Fhir2Client", lambda: rig)
    monkeypatch.setattr(ingress, "_temporal", rig.temporal)
    monkeypatch.setattr(presign_check, "call_agent_skill", rig.agents)
    return rig


# --- the answer ----------------------------------------------------------------------------------

def test_a_draft_gets_the_rules_that_would_hold_its_signed_report(rig):
    r = rig.ask()
    assert r.status_code == 200
    # Ids, severities and a time. Nothing of the report, the chart or the AI findings.
    assert r.json() == {
        "draftRead": True,
        "issues": [{"ruleId": "critical-comm-required", "severity": "FAIL"},
                   {"ruleId": "impression-section-present", "severity": "WARN"}],
        "draftSavedAt": "2026-12-01T00:00:30+00:00",
    }
    assert rig.reads == [DRAFT_ID]
    assert rig.queried == [(WF, StudyWorkflow.verification_inputs)]


def test_the_agents_get_the_draft_by_id_and_never_its_text(rig):
    rig.ask()
    assert rig.agents.asked == ["impression.generate", "report.presignCheck"]
    for _, _, payload in rig.agents.calls:
        assert payload["report"] == {"diagnosticReportId": f"DiagnosticReport/{DRAFT_ID}"}
        assert DRAFT_TEXT not in json.dumps(payload)
    (impression_url, _, _), (verifier_url, _, checked) = rig.agents.calls
    assert "impression-generation" in impression_url and "report-verification" in verifier_url
    assert checked["impression"] == IMPRESSION


def test_a_draft_the_verifier_could_not_read_is_unread(rig):
    rig.agents.answers["report.presignCheck"] = {
        k: v for k, v in CHECKED.items() if k != "statusIfSigned"} | {"draftRead": False, "issues": []}
    body = rig.ask().json()
    assert body["draftRead"] is False and body["issues"] == []


@pytest.mark.parametrize("found", [None, _draft(status="final"), _draft(status="amended")],
                         ids=["not in fhir2", "signed", "corrected"])
def test_what_is_not_a_saved_draft_is_unread_and_no_agent_is_asked(rig, found):
    rig.draft = found
    r = rig.ask()
    assert r.status_code == 200
    assert r.json() == {"draftRead": False, "issues": [], "draftSavedAt": None}
    assert rig.agents.calls == [] and rig.queried == []


# --- what cannot be answered is an error, never a clean result --------------------------------------

@pytest.mark.parametrize("based_on", [[], [{"reference": "ServiceRequest/sr-other"}]],
                         ids=["no order", "an order no study is waiting for"])
def test_a_draft_no_study_is_waiting_for_is_404(rig, based_on):
    rig.draft = _draft(basedOn=based_on)
    assert rig.ask().status_code == 404
    assert rig.agents.calls == []


def test_a_study_whose_agents_have_not_answered_yet_is_409(rig):
    rig.inputs = None
    assert rig.ask().status_code == 409
    assert rig.agents.calls == []


@pytest.mark.parametrize("failure", [
    ("draft", httpx.ConnectError("no route to fhir2")),
    ("inputs", WorkflowQueryFailedError("unknown queryType verification_inputs")),
    ("inputs", RuntimeError("temporal down")),
], ids=["fhir2 down", "an older worker", "Temporal down"])
def test_a_source_that_does_not_answer_is_502(rig, failure):
    setattr(rig, *failure)
    assert rig.ask().status_code == 502
    assert rig.agents.calls == []


@pytest.mark.parametrize("skill_id", ["impression.generate", "report.presignCheck"])
@pytest.mark.parametrize("answer", [
    RuntimeError(f"refused: {DRAFT_TEXT}"),
    {"impressionText": DRAFT_TEXT, "issues": DRAFT_TEXT},
], ids=["fails", "breaks its contract"])
def test_a_step_that_fails_is_502_and_its_words_stay_out_of_the_log(rig, caplog, skill_id, answer):
    rig.agents.answers[skill_id] = answer
    with caplog.at_level(logging.DEBUG):
        r = rig.ask()
    assert r.status_code == 502
    # Without the impression the rules on critical findings see nothing, so the check stops there.
    assert rig.agents.asked[-1] == skill_id
    assert WF in caplog.text                      # an operator can find the study
    assert "pneumothorax" not in caplog.text + r.text


# --- who may ask -----------------------------------------------------------------------------------

@pytest.mark.parametrize("token", [None, "", "wrong"])
def test_without_the_internal_token_nothing_is_read(rig, token):
    assert rig.ask(token=token).status_code == 401
    assert rig.reads == []


def test_with_no_token_configured_the_route_is_closed(rig, monkeypatch):
    monkeypatch.setattr(ingress, "INTERNAL_API_TOKEN", "")
    assert rig.ask(token="").status_code == 503
    assert rig.reads == []


@pytest.mark.parametrize("report_id", ["%2E%2E", "a.b", "a%20b", "x" * 65, "a%0A"])
def test_an_id_that_could_leave_its_place_in_the_url_is_refused(rig, report_id):
    assert rig.ask(report_id=report_id).status_code == 422
    assert rig.reads == []


# --- the inputs are the ones a signed report gets ----------------------------------------------------

async def _same_study_checked_then_signed(agents: _Agents) -> dict[str, dict]:
    """One study: its draft is checked while it waits for the read, then its report is signed.
    Returns the payload each skill was given after the sign."""
    signed: dict[str, dict] = {}
    pre_read = asyncio.Event()

    @activity.defn(name="call_agent_skill_activity")
    async def call(agent: str, skill_id: str, payload: dict) -> dict:
        if skill_id == "interpretation.runTools":
            await pre_read.wait()
            return AI
        if skill_id == "ehr.assembleContext":
            return EHR
        if "report" in payload:
            signed[skill_id] = payload
        return {"impression.generate": IMPRESSION,
                "report.verify": {"verificationStatus": "PASS", "requiresHumanReview": False,
                                  "issues": []}}.get(skill_id, {"priorityTier": "ROUTINE"})

    @activity.defn(name="publish_priority_activity")
    async def publish_priority(*args: Any) -> None: ...

    @activity.defn(name="publish_findings_activity")
    async def publish_findings(*args: Any) -> None: ...

    @activity.defn(name="publish_state_activity")
    async def publish_state(*args: Any) -> None: ...

    @activity.defn(name="write_presign_impression_activity")
    async def write_presign(*args: Any) -> dict:
        return {"written": False}

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[StudyWorkflow],
                          activities=[call, publish_priority, publish_findings, publish_state,
                                      write_presign]):
            handle = await env.client.start_workflow(
                StudyWorkflow.run, STUDY_CONTEXT, id=WF, task_queue=TASK_QUEUE)
            assert await handle.query(StudyWorkflow.verification_inputs) is None
            pre_read.set()
            while (inputs := await handle.query(StudyWorkflow.verification_inputs)) is None:
                await asyncio.sleep(0.05)
            before = len([e async for e in handle.fetch_history_events()])
            await presign_check.check_draft(f"DiagnosticReport/{DRAFT_ID}", inputs)
            await handle.query(StudyWorkflow.verification_inputs)
            kinds = [e async for e in handle.fetch_history_events()][before:]
            assert not any(e.HasField("workflow_execution_signaled_event_attributes") for e in kinds)
            await handle.signal(StudyWorkflow.report_finalized, {
                "diagnosticReportId": f"DiagnosticReport/{DRAFT_ID}", "status": "final",
                "signedAt": "2026-12-01T01:02:03+00:00"})
            await handle.result()
    return signed


def test_a_draft_is_checked_on_what_its_signed_report_is_verified_on(monkeypatch):
    agents = _Agents()
    monkeypatch.setattr(presign_check, "call_agent_skill", agents)
    signed = asyncio.run(_same_study_checked_then_signed(agents))
    checked = {skill_id: payload for _, skill_id, payload in agents.calls}

    def besides_the_report(payload: dict) -> dict:
        return {k: v for k, v in payload.items() if k != "report"}

    assert besides_the_report(checked["impression.generate"]) \
        == besides_the_report(signed["impression.generate"]) == INPUTS
    assert besides_the_report(checked["report.presignCheck"]) \
        == besides_the_report(signed["report.verify"]) == {**INPUTS, "impression": IMPRESSION}
    assert checked["report.presignCheck"]["report"]["diagnosticReportId"] \
        == signed["report.verify"]["report"]["diagnosticReportId"]
