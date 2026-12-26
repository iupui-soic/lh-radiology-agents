"""The check before Complete (#164): what would hold this draft if it were signed as it is.

After a sign the workflow runs impression.generate on the report, then report.verify on the two
together. This runs the same two steps on a saved draft, with what the workflow holds for the study
(StudyWorkflow.verification_inputs), so the draft is told what the signed report would be told.
report.presignCheck is report.verify's own rule library: it reads the draft itself, by id, and answers
with rule ids and severities only.

It only advises. The ingress runs it while the workflow waits for the radiologist: it sends no
signal, writes nothing to fhir2, and Complete does not wait for it.
"""
from __future__ import annotations

from typing import Any

from radagent_common.client import call_agent_skill
from radagent_common.validation import validate_skill_output

from .state import agent_base_url


async def check_draft(draft_id: str, inputs: dict[str, Any]) -> dict[str, Any]:
    """The report.presignCheck result for the draft `draft_id` (DiagnosticReport/<id>).

    Raises when an agent gives no valid answer. Without the impression the rules on critical findings
    have nothing to look at, so going on without it could call a draft clean that would be held."""
    payload = {**inputs, "report": {"diagnosticReportId": draft_id}}
    impression = await _ask("impression-generation", "impression.generate", payload)
    return await _ask("report-verification", "report.presignCheck",
                      {**payload, "impression": impression})


async def _ask(agent: str, skill_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    result = await call_agent_skill(agent_base_url(agent), skill_id, payload)
    validate_skill_output(skill_id, result)
    return result
