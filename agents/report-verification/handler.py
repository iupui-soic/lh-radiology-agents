"""Report Verification handler — engine owner: Pranathi; rules owner: Saptarshi.

report.verify
  Input  : { studyContext, report?, impression?, ehrContext?, aiFindings? }
  Output : contracts/skills/report.schema.json
report.presignCheck (#164, advisory)
  Input  : { studyContext, report: { diagnosticReportId }, impression?, ehrContext?, aiFindings? }
  Output : contracts/skills/report.presignCheck.schema.json

The finalized `report` is lean (IDs only, no narrative -- Golden rule 2). To let the PI rules fire
on real reports (#22) we fetch the report `conclusion` from fhir2 by its id -- the same one
clinical field Impression Generation is entitled to (#16) -- and parse it into `report.body`
(laterality, sections, BI-RADS, density) before running the rules. Best-effort: if fhir2 is
unreachable the body stays empty and body-dependent rules simply do not fire; the safety-net still
returns a valid result.

report.presignCheck runs the SAME rule library on a saved draft before Complete, so the report form
can say what would hold or fail the study once signed. It never gates anything: post-sign
report.verify stays the safety net. It takes the draft by id, never its text, and returns rule ids
and severities only, because a rule message can quote the report. A draft it cannot read comes back
as unread (`draftRead: false`), never as a PASS that would tell the radiologist nothing would hold.
"""
from __future__ import annotations
import logging
from pathlib import Path

from radagent_common.fhir_client import Fhir2Client
from radagent_common.tracing import now_iso
from rules.engine import enrich_report_body, load_rules, run_rules

AGENT_VERSION = "0.3.0"
_RULES_DIR = Path(__file__).resolve().parent / "rules"
# Loaded and validated ONCE, at import (#96): server.py imports this module, so a malformed rule
# file refuses to boot the agent with an error naming the file. Before this, run_rules re-read the
# directory and re-exec'd every custom check per report.verify call, and a bad rule raised per
# request instead, which Temporal's unbounded activity retry turned into a quietly parked study.
_RULES = load_rules(_RULES_DIR)
_log = logging.getLogger(__name__)

# Read-only fhir2 client for report-content lookup (#22). Lazily built so importing this module has
# no side effect; the harness/tests override `_FHIR` with a fake.
_FHIR: Fhir2Client | None = None


def _fhir() -> Fhir2Client:
    global _FHIR
    if _FHIR is None:
        _FHIR = Fhir2Client()
    return _FHIR


async def _report_narrative(report: dict) -> str:
    """The report narrative to verify against. An inline `conclusion` (test / pre-sign draft) wins;
    otherwise fetch it from fhir2 by diagnosticReportId. Best-effort: a miss or fhir2 error yields
    "" so the post-sign safety-net still runs (body-dependent rules just stay inert)."""
    inline = report.get("conclusion")
    if isinstance(inline, str) and inline.strip():
        return inline
    report_id = report.get("diagnosticReportId")
    if not report_id:
        return ""
    try:
        return await _fhir().get_report_conclusion(report_id) or ""
    except Exception:  # noqa: BLE001 - fhir2 down must not fail the safety-net
        _log.warning("fhir2 conclusion fetch failed for %s; verifying without report-body rules", report_id)
        return ""


def _rule_context(payload: dict) -> dict:
    """The rules' view of a request, built the same way for both skills so they cannot drift."""
    return {
        "report": payload.get("report") or {},
        "impression": payload.get("impression") or {},
        "ehrContext": payload.get("ehrContext") or {},
        "aiFindings": payload.get("aiFindings") or {},
    }


async def _verify(payload: dict) -> dict:
    ctx = payload["studyContext"]
    rule_ctx = _rule_context(payload)
    enrich_report_body(rule_ctx, await _report_narrative(rule_ctx["report"]))
    status, requires_review, issues = run_rules(rule_ctx, _RULES)
    return {
        "schemaVersion": "1.0.0",
        "workflowId": ctx["workflowId"],
        "verificationStatus": status,
        "requiresHumanReview": requires_review,
        "issues": issues,
        "agentVersion": AGENT_VERSION,
        "verifiedAt": now_iso(),
    }


async def _draft_narrative(draft_id: str) -> str:
    """The saved draft's text, read from fhir2 by id. Unlike _report_narrative, a miss is not
    softened into a run on an empty body: the caller reports the draft as unread (#164)."""
    try:
        return await _fhir().get_report_conclusion(draft_id) or ""
    except Exception:  # noqa: BLE001 - an unreadable draft is reported as unread, not raised
        _log.warning("fhir2 draft fetch failed for %s; pre-sign check reports it unread", draft_id)
        return ""


async def _presign_check(payload: dict) -> dict:
    ctx = payload["studyContext"]
    rule_ctx = _rule_context(payload)
    report = rule_ctx["report"]
    # Lean-reference (golden rule 2, #164): the draft is read here, by id. Report text in the
    # message, an inline conclusion or a pre-parsed body (which carries the raw narrative), is
    # refused rather than used.
    if "conclusion" in report or "body" in report:
        raise ValueError("report.presignCheck reads the draft by report.diagnosticReportId; "
                         "it does not take report text")
    draft_id = report.get("diagnosticReportId")
    if not draft_id:
        raise ValueError("report.presignCheck needs report.diagnosticReportId")
    out: dict = {"schemaVersion": "1.0.0", "workflowId": ctx["workflowId"]}
    narrative = await _draft_narrative(draft_id)
    if not narrative.strip():
        # Nothing was checked. An empty or unreadable draft must not come back as PASS: the form
        # would tell the radiologist nothing would hold the study when the check never ran.
        out.update(draftRead=False, issues=[])
    else:
        enrich_report_body(rule_ctx, narrative)
        status, _requires_review, issues = run_rules(rule_ctx, _RULES)
        out.update(draftRead=True, statusIfSigned=status,
                   issues=[{"ruleId": i["ruleId"], "severity": i["severity"]} for i in issues])
    out.update(agentVersion=AGENT_VERSION, checkedAt=now_iso())
    return out


_SKILLS = {"report.verify": _verify, "report.presignCheck": _presign_check}


async def handle(skill_id: str, payload: dict) -> dict:
    skill = _SKILLS.get(skill_id)
    if skill is None:
        raise ValueError(f"unexpected skill {skill_id}")
    return await skill(payload)
