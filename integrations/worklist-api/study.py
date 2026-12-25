"""Read-only Study Page: GET /study/{workflow_id} (served under /openmrs/study/{workflow_id}, #160).

Combines:
- OpenMRS session authentication (`OpenmrsIdentity` + `Proof`),
- Non-PHI workflow timeline/triage from orchestrator's protected internal endpoint,
- Clinical patient/order context from `fhir2` / OpenMRS REST using the viewer's own session,
- `PriorityStore` fallback when orchestrator is unavailable.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
from datetime import date
from typing import Any, NamedTuple, Optional
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from radagent_common.openmrs_rest import rest_base_url

from ack import OpenmrsIdentity, Proof
from viewer_sign_in import sign_in_url

_log = logging.getLogger("worklist-api.study")

_WORKFLOW_ID_RE = re.compile(r"^[^\s/\\\x00-\x1f\x7f]{1,128}$")


def _valid_workflow_id(workflow_id: str) -> bool:
    return bool(_WORKFLOW_ID_RE.match(workflow_id)) and ".." not in workflow_id
_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

_EVENT_LABELS = {
    "received": "Study received",
    "ready_for_read": "Ready for reading",
    "report_signed": "Report signed",
    "verification_held": "Held for verification",
    "gate_released": "Gate released",
    "addendum_adopted": "Addendum adopted",
    "gate_abandoned": "Escalation timed out",
    "archived": "Archived",
}


class StudyClinicalContext(NamedTuple):
    patient_id: Optional[str]
    patient_name: Optional[str]
    patient_identifier: Optional[str]
    patient_age_sex: Optional[str]
    exam: Optional[str]
    accession: Optional[str]
    order_id: Optional[str]
    study_instance_uid: Optional[str]
    order_priority: Optional[str]
    order_reasons: list[str]


def _as_str(val: Any) -> Optional[str]:
    return val.strip() or None if isinstance(val, str) else None


def _as_list(val: Any) -> list[Any]:
    return val if isinstance(val, list) else []


def _ref_uuid(ref: Optional[str], expected_type: Optional[str] = None) -> str:
    if not ref or not isinstance(ref, str):
        return ""
    parts = ref.strip().split("/")
    if len(parts) == 2 and (expected_type is None or parts[0] == expected_type):
        return parts[1]
    return ""


def _patient_name_and_id(patient: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    name: Optional[str] = None
    for entry in _as_list(patient.get("name")):
        if not isinstance(entry, dict):
            continue
        text = _as_str(entry.get("text"))
        if text:
            name = text
            break
        parts = [*_as_list(entry.get("given")), entry.get("family")]
        joined = " ".join(s for p in parts if (s := _as_str(p)))
        if joined:
            name = joined
            break
    identifier: Optional[str] = None
    for ident in _as_list(patient.get("identifier")):
        if isinstance(ident, dict) and (val := _as_str(ident.get("value"))):
            identifier = val
            break
    return name, identifier


def _format_age_sex(birth_date: Optional[str], gender: Optional[str]) -> Optional[str]:
    bits: list[str] = []
    if birth_date and isinstance(birth_date, str):
        try:
            dob = date.fromisoformat(birth_date[:10])
            today = date.today()
            age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
            if age >= 0:
                bits.append(f"{age}y")
        except ValueError:
            pass
    if gender and isinstance(gender, str) and gender.strip():
        bits.append(gender.strip()[0].upper())
    return " ".join(bits) if bits else None


def _service_request_exam(sr: dict[str, Any]) -> Optional[str]:
    code = sr.get("code")
    if isinstance(code, dict):
        text = _as_str(code.get("text"))
        if text:
            return text
        for coding in _as_list(code.get("coding")):
            if isinstance(coding, dict) and (disp := _as_str(coding.get("display"))):
                return disp
    return None


def _render_banner(ctx: Optional[StudyClinicalContext]) -> str:
    if ctx is None:
        return ""
    lines: list[str] = []
    patient_bits = [b for b in (ctx.patient_name, ctx.patient_identifier, ctx.patient_age_sex) if b]
    if patient_bits:
        lines.append(f"<div><strong>{' · '.join(html.escape(b) for b in patient_bits)}</strong></div>")
    order_bits = [b for b in (ctx.exam, f"Acc: {ctx.accession}" if ctx.accession else None) if b]
    if order_bits:
        lines.append(f"<div>{' · '.join(html.escape(b) for b in order_bits)}</div>")
    if not lines:
        return ""
    return (
        "<div style=\"background:#f6f8fa; border:1px solid #d0d7de; border-radius:6px; "
        "padding:0.75em 1em; margin:0.75em 0;\">"
        + "".join(lines) + "</div>"
    )


def _render_links(
    ctx: Optional[StudyClinicalContext],
    fallback_study_uid: Optional[str] = None,
) -> str:
    links: list[tuple[str, str]] = []
    if ctx and ctx.order_id:
        links.append((f"/openmrs/module/radiology/radiologyOrder.form?orderId={quote(ctx.order_id, safe='')}", "Full report"))
    if ctx and ctx.patient_id:
        links.append((f"/openmrs/patientDashboard.form?patientId={quote(ctx.patient_id, safe='')}", "Patient chart"))
    uid = (ctx.study_instance_uid if ctx else None) or fallback_study_uid
    if uid:
        url = f"/read?StudyInstanceUIDs={quote(uid, safe='')}"
        if ctx and ctx.accession:
            url += f"&accession={quote(ctx.accession, safe='')}"
        links.append((url, "View images"))
    if not links:
        return ""
    anchors = " · ".join(
        f"<a href=\"{html.escape(u)}\">{html.escape(lbl)}</a>" for u, lbl in links
    )
    return f"<p style=\"margin:0.5em 0 0.75em;\">{anchors}</p>"


class OrchestratorTimelineClient:
    """Server-side client for GET /internal/workflows/{workflow_id}/timeline."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout: float = 5.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.base_url = (
            base_url or os.environ.get("ORCHESTRATOR_URL", "http://orchestrator:8090")
        ).rstrip("/")
        self._token = os.environ.get("INTERNAL_API_TOKEN", "") if token is None else token
        self._timeout = timeout
        self._transport = transport

    async def fetch(self, workflow_id: str) -> tuple[Optional[dict[str, Any]], str]:
        """Return (payload, status) where status is 'ok', 'not_found', or 'unavailable'."""
        if not self._token:
            return None, "unavailable"
        url = f"{self.base_url}/internal/workflows/{quote(workflow_id, safe='')}/timeline"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout,
                transport=self._transport,
            ) as client:
                r = await client.get(url, headers={"X-Internal-Token": self._token})
            if r.status_code == 200:
                body = r.json()
                return (body if isinstance(body, dict) else None), "ok"
            if r.status_code == 404:
                return None, "not_found"
            return None, "unavailable"
        except Exception:  # noqa: BLE001 -- degrade to PriorityStore fallback
            _log.debug("orchestrator timeline fetch failed for %s", workflow_id, exc_info=True)
            return None, "unavailable"


def _extract_order_reasons(sr_doc: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    for item in _as_list(sr_doc.get("reasonCode")):
        if not isinstance(item, dict):
            continue
        text = _as_str(item.get("text")) or ""
        if not text:
            for coding in _as_list(item.get("coding")):
                if isinstance(coding, dict):
                    text = _as_str(coding.get("display")) or _as_str(coding.get("code")) or ""
                    if text:
                        break
        if text:
            reasons.append(text)
    return reasons


def _extract_rest_order_reasons(rest_order_doc: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    reason_obj = rest_order_doc.get("orderReason")
    if isinstance(reason_obj, dict):
        coded = _as_str(reason_obj.get("display"))
        if coded:
            reasons.append(coded)
    non_coded = _as_str(rest_order_doc.get("orderReasonNonCoded"))
    if non_coded and non_coded not in reasons:
        reasons.append(non_coded)
    return reasons


class StudyContextReader:
    """Reads clinical banner and order priority from fhir2 / OpenMRS REST as the viewer."""

    def __init__(
        self,
        fhir_base_url: Optional[str] = None,
        rest_url: Optional[str] = None,
        timeout: float = 8.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.fhir_base_url = (
            fhir_base_url
            or os.environ.get("FHIR2_BASE_URL", "http://openmrs:8080/openmrs/ws/fhir2/R4")
        ).rstrip("/")
        self.rest_base_url = (rest_url or rest_base_url()).rstrip("/")
        self._timeout = timeout
        self._transport = transport

    async def _get_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        params: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        try:
            r = await client.get(url, params=params)
            return r.json() if r.status_code == 200 else None
        except Exception:  # noqa: BLE001 -- best-effort context read
            _log.debug("study context read failed for %s", url, exc_info=True)
            return None

    async def _resolve_via_imaging_study(
        self,
        client: httpx.AsyncClient,
        study_instance_uid: str,
    ) -> tuple[str, str]:
        for ident in (f"urn:dicom:uid|urn:oid:{study_instance_uid}", f"urn:dicom:uid|{study_instance_uid}"):
            study_bundle = await self._get_json(
                client,
                f"{self.fhir_base_url}/ImagingStudy",
                params={"identifier": ident},
            )
            if not isinstance(study_bundle, dict) or not isinstance(study_bundle.get("entry"), list):
                continue
            for entry in study_bundle["entry"]:
                if not isinstance(entry, dict):
                    continue
                res = entry.get("resource")
                if not isinstance(res, dict) or res.get("resourceType") != "ImagingStudy":
                    continue
                subj = res.get("subject")
                patient_id = _ref_uuid(
                    subj.get("reference") if isinstance(subj, dict) else None,
                    "Patient",
                )
                order_id = ""
                for ref in (res.get("basedOn") if isinstance(res.get("basedOn"), list) else []):
                    if isinstance(ref, dict):
                        order_id = _ref_uuid(ref.get("reference"), "ServiceRequest")
                        if order_id:
                            break
                if patient_id or order_id:
                    return patient_id, order_id
        return "", ""

    async def _resolve_via_radiology_order(
        self,
        client: httpx.AsyncClient,
        accession: str,
    ) -> tuple[str, str, Optional[str]]:
        body = await self._get_json(
            client,
            f"{self.rest_base_url}/radiologyorder",
            params={"accessionNumber": accession, "v": "custom:(uuid,urgency,patient:(uuid))"},
        )
        if not isinstance(body, dict) or not isinstance(body.get("results"), list) or not body["results"]:
            return "", "", None
        first = body["results"][0]
        if not isinstance(first, dict):
            return "", "", None
        order_id = first.get("uuid") if isinstance(first.get("uuid"), str) else ""
        patient_obj = first.get("patient")
        patient_id = (
            patient_obj.get("uuid")
            if isinstance(patient_obj, dict) and isinstance(patient_obj.get("uuid"), str)
            else ""
        )
        urgency_map = {"EMERGENCY": "stat", "STAT": "stat", "URGENT": "urgent", "ROUTINE": "routine"}
        raw_urg = first.get("urgency")
        urgency = urgency_map.get(raw_urg.upper()) if isinstance(raw_urg, str) else None
        return patient_id, order_id, urgency

    async def read(
        self,
        study_instance_uid: Optional[str],
        proof: Proof,
        *,
        accession: Optional[str] = None,
    ) -> Optional[StudyClinicalContext]:
        if not study_instance_uid and not accession:
            return None
        async with httpx.AsyncClient(
            timeout=self._timeout,
            cookies=proof.cookies or {},
            auth=proof.auth,
            transport=self._transport,
        ) as client:
            patient_id, order_id = ("", "")
            rest_urgency: Optional[str] = None
            if study_instance_uid:
                patient_id, order_id = await self._resolve_via_imaging_study(client, study_instance_uid)
            if not patient_id and not order_id and accession:
                patient_id, order_id, rest_urgency = await self._resolve_via_radiology_order(client, accession)
            if not patient_id and not order_id:
                return None

            patient_task = (
                self._get_json(client, f"{self.fhir_base_url}/Patient/{quote(patient_id, safe='')}")
                if patient_id
                else asyncio.sleep(0, result=None)
            )
            sr_task = (
                self._get_json(client, f"{self.fhir_base_url}/ServiceRequest/{quote(order_id, safe='')}")
                if order_id
                else asyncio.sleep(0, result=None)
            )
            rest_order_task = (
                self._get_json(
                    client,
                    f"{self.rest_base_url}/radiologyorder/{quote(order_id, safe='')}",
                    params={"v": "custom:(accessionNumber,concept:(display),orderReason:(display),orderReasonNonCoded)"},
                )
                if order_id
                else asyncio.sleep(0, result=None)
            )
            patient_doc, sr_doc, rest_order_doc = await asyncio.gather(
                patient_task, sr_task, rest_order_task
            )

        patient_name, patient_identifier = (
            _patient_name_and_id(patient_doc) if isinstance(patient_doc, dict) else (None, None)
        )
        patient_age_sex = (
            _format_age_sex(patient_doc.get("birthDate"), patient_doc.get("gender"))
            if isinstance(patient_doc, dict)
            else None
        )
        sr_exam = (
            _service_request_exam(sr_doc)
            if isinstance(sr_doc, dict)
            else None
        )
        concept_obj = rest_order_doc.get("concept") if isinstance(rest_order_doc, dict) else None
        rest_exam = (
            _as_str(concept_obj.get("display"))
            if isinstance(concept_obj, dict)
            else None
        )
        resolved_accession = (
            _as_str(rest_order_doc.get("accessionNumber"))
            if isinstance(rest_order_doc, dict)
            else None
        )
        order_priority = (
            _as_str(sr_doc.get("priority"))
            if isinstance(sr_doc, dict)
            else None
        ) or rest_urgency
        order_reasons = _extract_order_reasons(sr_doc) if isinstance(sr_doc, dict) else []
        if not order_reasons and isinstance(rest_order_doc, dict):
            order_reasons = _extract_rest_order_reasons(rest_order_doc)

        return StudyClinicalContext(
            patient_id=patient_id or None,
            patient_name=patient_name,
            patient_identifier=patient_identifier,
            patient_age_sex=patient_age_sex,
            exam=rest_exam or sr_exam,
            accession=resolved_accession or accession,
            order_id=order_id or None,
            study_instance_uid=study_instance_uid,
            order_priority=order_priority,
            order_reasons=order_reasons,
        )


def _render_priority_section(
    clinical: Optional[StudyClinicalContext],
    orch_data: Optional[dict[str, Any]],
    cached: Optional[dict[str, Any]],
) -> str:
    blocks: list[str] = []
    if clinical and (clinical.order_priority or clinical.order_reasons):
        prio = html.escape(clinical.order_priority) if clinical.order_priority else "Unspecified"
        reasons_html = ""
        if clinical.order_reasons:
            joined = "; ".join(html.escape(r) for r in clinical.order_reasons)
            reasons_html = f" — {joined}"
        blocks.append(f"<li><strong>Clinical order priority:</strong> {prio}{reasons_html}</li>")

    triage = (orch_data or {}).get("triage")
    triage_tier = _as_str(triage.get("priorityTier")) if isinstance(triage, dict) else None
    if triage_tier:
        tier = html.escape(triage_tier)
        blocks.append(f"<li><strong>AI triage priority:</strong> {tier}</li>")
    elif cached and cached.get("priorityTier"):
        tier = html.escape(str(cached["priorityTier"]))
        blocks.append(
            f"<li><strong>Cached AI triage priority:</strong> {tier} "
            f"<span style=\"color:#57606a;\">(from worklist cache)</span></li>"
        )

    if not blocks:
        return ""
    return "<h2>Priority</h2><ul>" + "".join(blocks) + "</ul>"


def _render_timeline_section(
    orch_data: Optional[dict[str, Any]],
    cached: Optional[dict[str, Any]],
) -> str:
    if orch_data is not None:
        events = orch_data.get("timeline") or []
        if not events:
            state = html.escape(str(orch_data.get("currentState") or "Unknown"))
            return f"<h2>Timeline</h2><p>Current workflow state: <strong>{state}</strong>.</p>"
        items: list[str] = []
        for entry in events:
            if not isinstance(entry, dict):
                continue
            ev = str(entry.get("event") or "")
            label = html.escape(_EVENT_LABELS.get(ev, ev.replace("_", " ").capitalize()))
            at = html.escape(str(entry.get("at") or ""))
            details: list[str] = []
            if _as_list(entry.get("ruleIds")):
                rules = ", ".join(html.escape(str(r)) for r in _as_list(entry.get("ruleIds")))
                details.append(f"rules: {rules}")
            if entry.get("mechanism"):
                details.append(f"mechanism: {html.escape(str(entry['mechanism']))}")
            if entry.get("actor"):
                details.append(
                    f"reported by: {html.escape(str(entry['actor']))} (unverified)"
                )
            detail_html = f" ({'; '.join(details)})" if details else ""
            time_html = f" <span style=\"color:#57606a;\">{at}</span>" if at else ""
            items.append(f"<li><strong>{label}</strong>{detail_html}{time_html}</li>")
        return "<h2>Timeline</h2><ul>" + "".join(items) + "</ul>"

    # Orchestrator unavailable / fallback to cached PriorityStore state
    notice = (
        "<p style=\"background:#fff8c5; border:1px solid #d4a72c; padding:0.5em 0.75em; "
        "border-radius:6px;\">Live workflow timeline is currently unavailable; showing cached "
        "worklist status only.</p>"
    )
    if cached:
        parts: list[str] = []
        if cached.get("step"):
            parts.append(f"<li>Last cached step: <strong>{html.escape(str(cached['step']))}</strong></li>")
        if cached.get("readState"):
            parts.append(f"<li>Last cached read state: <strong>{html.escape(str(cached['readState']))}</strong></li>")
        if _as_list(cached.get("ruleIds")):
            rules = ", ".join(html.escape(str(r)) for r in _as_list(cached.get("ruleIds")))
            parts.append(f"<li>Cached holding rules: {rules}</li>")
        body = "<ul>" + "".join(parts) + "</ul>" if parts else ""
        return f"<h2>Timeline</h2>{notice}{body}"
    return f"<h2>Timeline</h2>{notice}"


def _html_page(title: str, body_html: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset=\"utf-8\">"
        f"<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(title)}</title></head>"
        f"<body style=\"font-family: sans-serif; max-width: 42em; margin: 2.5em auto; "
        f"padding: 0 1em; line-height: 1.5;\">"
        f"<h1 style=\"font-size:1.3em;\">{html.escape(title)}</h1>"
        f"{body_html}</body></html>",
        status_code=status_code,
        headers=_SECURITY_HEADERS,
    )


def create_study_router(
    store,
    identity: OpenmrsIdentity,
    orchestrator_client: Optional[OrchestratorTimelineClient] = None,
    context_reader: Optional[StudyContextReader] = None,
    orthanc: Any = None,
) -> APIRouter:
    router = APIRouter()
    orch = orchestrator_client or OrchestratorTimelineClient()
    reader = context_reader or StudyContextReader()

    @router.get("/study/{workflow_id}")
    async def study_page(workflow_id: str, request: Request) -> Response:
        if not _valid_workflow_id(workflow_id):
            return _html_page(
                "Invalid workflow ID",
                "<p>The requested workflow identifier is invalid.</p>",
                status_code=422,
            )

        jsessionid = request.cookies.get("JSESSIONID", "")
        caller = await identity.whoami_session(jsessionid) if jsessionid else None
        if caller is None:
            target = f"/openmrs/study/{quote(workflow_id, safe='')}"
            return RedirectResponse(sign_in_url(target), status_code=303, headers=_SECURITY_HEADERS)

        proof = Proof(cookies={"JSESSIONID": jsessionid})
        cached = store.get_by_workflow_id(workflow_id)
        orch_data, orch_status = await orch.fetch(workflow_id)

        if orch_status == "not_found" and cached is None:
            return _html_page(
                "Study not found",
                f"<p>No study record was found for workflow <code>{html.escape(workflow_id)}</code>.</p>",
                status_code=404,
            )

        study_uid = (cached or {}).get("studyInstanceUID") or (orch_data or {}).get("studyInstanceUID")
        orthanc_accession: Optional[str] = None
        if orthanc is not None and workflow_id.startswith("wf_") and len(workflow_id) > 3:
            try:
                orthanc_study = await orthanc.get_study(quote(workflow_id[3:], safe=""))
                tags = orthanc_study.get("MainDicomTags") if isinstance(orthanc_study, dict) else None
                if isinstance(tags, dict):
                    raw_acc = tags.get("AccessionNumber")
                    if isinstance(raw_acc, str) and raw_acc.strip():
                        orthanc_accession = raw_acc.strip()
                    raw_uid = tags.get("StudyInstanceUID")
                    if not study_uid and isinstance(raw_uid, str) and raw_uid.strip():
                        study_uid = raw_uid.strip()
            except Exception:  # noqa: BLE001 -- best-effort Orthanc metadata lookup
                _log.debug("orthanc study lookup failed for %s", workflow_id, exc_info=True)

        clinical = await reader.read(study_uid, proof, accession=orthanc_accession)

        banner_html = _render_banner(clinical)
        links_html = _render_links(clinical, fallback_study_uid=study_uid)
        priority_html = _render_priority_section(clinical, orch_data, cached)
        timeline_html = _render_timeline_section(orch_data, cached)
        meta_html = f"<p style=\"color:#57606a; font-size:0.9em;\">Workflow: <code>{html.escape(workflow_id)}</code></p>"

        return _html_page(
            "Study overview",
            f"{banner_html}{links_html}{priority_html}{timeline_html}{meta_html}",
            status_code=200,
        )

    return router
