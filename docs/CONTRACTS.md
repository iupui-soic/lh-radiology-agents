# Contracts Reference

Generated from `contracts/` schemas. Do not edit manually.

## Core Schemas

### StudyContext

Schema: `studycontext.schema.json`

Canonical lean envelope passed to every agent skill. Identifiers + correlation only; no clinical blobs.

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `workflowId` | `string` | yes | Temporal workflow id = correlation id |
| `study` | `object` | yes |  |
| `study.studyInstanceUID` | `string` | yes |  |
| `study.accessionNumber` | `string` | no |  |
| `study.orthancStudyId` | `string` | yes |  |
| `study.modality` | `string` | yes |  |
| `study.studyDescription` | `string` | no |  |
| `study.numberOfInstances` | `integer` | no |  |
| `patient` | `object` | yes |  |
| `patient.fhirPatientId` | `string` | yes |  |
| `patient.openmrsPatientUuid` | `string` | no |  |
| `patient.mrn` | `string` | no |  |
| `order` | `object` | yes |  |
| `order.fhirServiceRequestId` | `string` | no |  |
| `order.openmrsOrderUuid` | `string` | no |  |
| `order.priority` | `string` (enum: `stat \| urgent \| asap \| routine`) | no |  |
| `order.reasonCode` | `array<string>` | no |  |
| `assignment` | `object` | no | Radiologist assignment is OWNED BY LH-Radiology (specialty + case importance + call times). Read-only here. |
| `assignment.radiologistId` | `string \| null` | no |  |
| `assignment.assignedAt` | `string \| null` | no |  |
| `meta` | `object` | yes |  |
| `meta.traceId` | `string` | yes | W3C trace-context trace-id: 32 lowercase hex chars (#28). When OpenTelemetry is enabled this is the id of the study's distributed trace, so logs and spans correlate. |
| `meta.spanId` | `string` | no | W3C trace-context span-id: 16 lowercase hex chars (#28). |
| `meta.emittedAt` | `string` | yes |  |
| `meta.source` | `string` | yes |  |
| `meta.schemaRef` | `string` | no |  |

### EscalationPolicy

Schema: `escalation-policy.schema.json`

Sign-off escalation matrix (#29). Per priority tier, an ordered ladder of levels the orchestrator climbs while a signed report's verification hold sits unresolved (#29). Config/policy only -- roles, channels, timings; never PHI. The orchestrator owns the durable clock (Temporal) and maps each fired level onto a comms.dispatch; targetRole is resolved to a real recipient downstream (RIS on-call schedule / Communications Agent).

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `description` | `string` | no |  |
| `defaultTier` | `string` | yes | Tier key applied when a study's priorityTier is unknown or missing. Must be a key of `tiers` (enforced by validate_contracts.py). |
| `tiers` | `object` | yes | Escalation ladder keyed by priority tier (e.g. STAT, URGENT, ROUTINE). |
| `tiers.<key>.levels` | `array<object>` | yes | Rungs in ascending order. `level` and `afterMinutes` must both strictly increase; at most one level may set `repeat`, and it must be the last (all enforced by validate_contracts.py). |
| `tiers.<key>.levels[].level` | `integer` | yes | 1-based rung; strictly increasing within a tier. |
| `tiers.<key>.levels[].afterMinutes` | `integer` | yes | Minutes from gate entry (AWAITING_SIGNOFF) at which this rung fires. Strictly increasing within a tier. |
| `tiers.<key>.levels[].targetRole` | `string` (enum: `reading-radiologist \| on-call-radiologist \| senior-radiologist \| department-lead \| ordering-physician`) | yes | Who to reach at this rung. A role, not a person -- resolved to a recipient by the RIS on-call schedule / Communications Agent. |
| `tiers.<key>.levels[].channels` | `array<string>` (enum: `in-app \| email \| sms \| pager \| phone`) | yes | Delivery channels for this rung, requested via comms.dispatch. |
| `tiers.<key>.levels[].urgency` | `string` (enum: `routine \| urgent \| critical`) | yes |  |
| `tiers.<key>.levels[].repeat` | `boolean` | no | If true (final rung only), keep re-firing this rung until the sign-off lands. |
| `tiers.<key>.levels[].repeatEveryMinutes` | `integer` | no | Re-fire cadence when `repeat` is true; required in that case, ignored otherwise. |
| `tiers.<key>.levels[].repeatMaxPages` | `integer` | no | How many pages this rung sends in all when `repeat` is true, its first page included (#233). When the last one goes unanswered too, the gate releases the study and records that nobody answered. 50 is also the limit, because every page adds to the workflow's history. Ignored when `repeat` is not true. |

### SpecialtyRouting

Schema: `specialty-routing.schema.json`

Study -> subspecialty routing for critical-result on-call paging (#58). Rules are evaluated in order, first match wins; a matched study's on-call directory search is narrowed to that specialty, and outOfSpecialtyFallback decides the failure direction when nobody in it is on call. Config only -- modalities, keywords, specialty tokens; never PHI. Lives beside the Communications Agent (agents/communications/specialty-routing.yaml).

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `description` | `string` | no |  |
| `outOfSpecialtyFallback` | `string` (enum: `any-on-call \| none`) | yes | When a specialty is derived but nobody tagged for it is on call: `any-on-call` pages whoever is on call and stamps the Communication out-of-specialty; `none` pages nobody from the agent -- the dispatch reports the miss honestly (SKIPPED / escalated:false) and the workflow archives it, with NO further automatic paging (the #29 sign-off ladder pages only at the post-sign verification hold, before COMMUNICATE -- it does not react to dispatch outcomes). These fail in opposite directions -- a safety call, not an implementation detail. |
| `rules` | `array<object>` | yes | Evaluated in order; FIRST match wins. Each rule needs at least one of modalities/keywords non-empty -- a rule that can never match is a config error (enforced by validate_contracts.py). |
| `rules[].specialty` | `string` | yes | The specialty token the deployment tags its on-call PractitionerRoles with (ledger PractitionerRole.specialty coding code; pushed as the FHIR `specialty` search param). |
| `rules[].modalities` | `array<string>` | no | DICOM modality codes matched exactly, case-insensitive (e.g. MG). A multi-valued study modality (ModalitiesInStudy, e.g. MG\SR, or comma-joined) matches when any of its values is listed. |
| `rules[].keywords` | `array<string>` | no | Case-insensitive, matched against StudyContext.study.studyDescription where a word starts or ends: "mammo" matches "mammogram" and "cranial" matches "intracranial", but "liver" does not match "delivery". |
| `rules[].excludeKeywords` | `array<string>` | no | Phrases this rule's keywords are not read inside, matched the same way as keywords: the neuro rule excludes "femoral head" so that its "head" keyword does not route a hip study to neuro (#197). Exclusions only take matches away; they never make a rule match. |

## Skill Schemas

### comms.checkAck output (#52)

Schema: `skills/comms.checkAck.schema.json`

Poll the acknowledgement Task for a sent critical-result notification.

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `workflowId` | `string` | yes |  |
| `taskId` | `string` | yes |  |
| `ackStatus` | `string` (enum: `REQUESTED \| COMPLETED \| OVERDUE`) | yes |  |
| `deadline` | `string` | yes |  |
| `overdue` | `boolean` | yes |  |
| `disposition` | `string` | no | What the acknowledger answered on the ack page has been done so far, as the code recorded there (#139). Absent until the Task is acknowledged, and when it was acknowledged without an answer. |
| `agentVersion` | `string` | yes |  |
| `checkedAt` | `string` | yes |  |

### comms.dispatch output (CritCom Communications Agent, #52)

Schema: `skills/comms.dispatch.schema.json`

Classify the finding (ACR), page the right provider, open an acknowledgement clock. `acrCategory` is optional/informational (audit/RIS); the orchestrator acts on `taskId`+`deadline`. `channelResults` is the legacy #17 channel shape, kept optional through the CritCom transition (MR 3 switches dispatch to Communication/Task).

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `workflowId` | `string` | yes |  |
| `dispatchStatus` | `string` (enum: `SENT \| QUEUED \| FAILED \| PARTIAL \| SKIPPED`) | yes | SKIPPED = no page went out: no resolvable recipient, the routing policy declined to page out of specialty (#58), or an `escalation` page while no channel is connected (#227; the ladder that sent it goes on). Routine results are SENT (to the EHR inbox); the workflow treats SKIPPED as no-ack-clock and archives. |
| `acrCategory` | `string` (enum: `Cat1 \| Cat2 \| Cat3 \| None`) | no | ACR actionable-findings category. Informational (audit/RIS); optional. |
| `communicationId` | `string` | no | FHIR Communication id in the comms-ledger (when a page was sent). |
| `taskId` | `string` | no | FHIR Task id tracking the ack (when a page was sent). |
| `deadline` | `string` | no | Ack deadline; the orchestrator's ack timer fires here. |
| `recipient` | `string` | no | Practitioner reference the notification was sent to. |
| `channelResults` | `array<object>` | no | Legacy per-channel dispatch results (#17). `status` is SENT, FAILED, or SKIPPED for a channel that is not connected (#227). |
| `channelResults[].channel` | `string` | yes |  |
| `channelResults[].status` | `string` | yes |  |
| `agentVersion` | `string` | yes |  |
| `dispatchedAt` | `string` | yes |  |

### comms.escalate output (#52)

Schema: `skills/comms.escalate.schema.json`

Escalate an unacknowledged critical result to the on-call provider (new Communication + Task), or report there is no further escalation target.

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `workflowId` | `string` | yes |  |
| `escalated` | `boolean` | yes |  |
| `newCommunicationId` | `string` | no |  |
| `newTaskId` | `string` | no |  |
| `newDeadline` | `string` | no |  |
| `reason` | `string` | no | Why escalation did/didn't proceed (e.g. no on-call configured). |
| `agentVersion` | `string` | yes |  |
| `escalatedAt` | `string` | yes |  |

### ehr.assembleContext output

Schema: `skills/ehr.schema.json`

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `workflowId` | `string` | yes |  |
| `priorStudies` | `array<object>` | no |  |
| `priorStudies[].ref` | `string` | yes |  |
| `priorStudies[].modality` | `string` | no |  |
| `priorStudies[].date` | `string` | no |  |
| `priorStudies[].reportRef` | `string` | no |  |
| `relevantLabs` | `array<object>` | no |  |
| `relevantLabs[].code` | `string` | yes |  |
| `relevantLabs[].display` | `string` | no |  |
| `relevantLabs[].value` | `number \| string` | no |  |
| `relevantLabs[].unit` | `string` | no |  |
| `relevantLabs[].date` | `string` | no |  |
| `activeProblems` | `array<object>` | no |  |
| `activeProblems[].code` | `string` | yes |  |
| `activeProblems[].display` | `string` | no |  |
| `contrastFlags` | `object` | no |  |
| `contrastFlags.egfr` | `number \| null` | no |  |
| `contrastFlags.priorReaction` | `boolean` | no |  |
| `contrastFlags.onMetformin` | `boolean` | no |  |
| `medicationFlags` | `object` | no |  |
| `allergies` | `array<object>` | no |  |
| `allergies[].code` | `string` | yes |  |
| `allergies[].display` | `string` | no |  |
| `allergies[].criticality` | `string` | no |  |
| `agentVersion` | `string` | yes |  |
| `assembledAt` | `string` | yes |  |

### impression.generate output

Schema: `skills/impression.schema.json`

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `workflowId` | `string` | yes |  |
| `impressionText` | `string` | yes | Without a report (pre-sign), an impression the model wrote is one line in [[ ]] for the radiologist to accept (#213). The deterministic impression has no mark. |
| `sections` | `object` | no | Pre-sign only (#168): the rest of the draft report around impressionText. The header sections come from the order, the DICOM headers and the prior studies. FINDINGS has one line per region. Nothing here read the image except a line with source ai-screening. |
| `sections.examination` | `string` | yes |  |
| `sections.indication` | `string` | yes |  |
| `sections.technique` | `string` | yes |  |
| `sections.comparison` | `string` | yes |  |
| `sections.findings` | `array<object>` | yes |  |
| `sections.findings[].region` | `string` | yes |  |
| `sections.findings[].text` | `string` | yes |  |
| `sections.findings[].source` | `any` (enum: `template \| ai-screening`) | yes |  |
| `structuredFindings` | `array<object>` | no |  |
| `recommendations` | `array<object>` | no |  |
| `recommendations[].text` | `string` | yes |  |
| `recommendations[].code` | `string` | no |  |
| `criticalFlags` | `array<object>` | no |  |
| `criticalFlags[].label` | `string` | yes |  |
| `criticalFlags[].severity` | `string` | no |  |
| `agentVersion` | `string` | yes |  |
| `generatedAt` | `string` | yes |  |

### interpretation.runTools output

Schema: `skills/interpretation.schema.json`

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `workflowId` | `string` | yes |  |
| `toolsSelected` | `array<object>` | no |  |
| `toolsSelected[].toolId` | `string` | yes |  |
| `toolsSelected[].version` | `string` | no |  |
| `toolsSelected[].status` | `string` (enum: `STUBBED \| COMPLETE \| ERROR \| SKIPPED`) | yes |  |
| `findings` | `array<object>` | no |  |
| `findings[].toolId` | `string` | yes |  |
| `findings[].label` | `string` | no |  |
| `findings[].display` | `string` | no | The finding's clinical name, for display ("Pneumothorax", "Pleural effusion"). Set on pixel-tool findings; absent where a tool has no single finding name (referral rules, stubs). Added in 1.2.0 (#154). |
| `findings[].critical` | `boolean` | no | Whether a POSITIVE from this tool is a critical finding, for display and ordering in the viewer and the worklist only (#154). The alert path does not read it: impression-generation's criticalFlags still decide what is communicated. Kept equal to that agent's keyword table by mocks/tests/test_critical_display_drift.py. Set on pixel-tool findings; absent elsewhere. Added in 1.2.0. |
| `findings[].confidence` | `number \| null` | no |  |
| `findings[].rawScore` | `number \| null` | no | Raw model sigmoid for the head, recovered by inverting the weights' op-norm calibration (#86); null when no model ran or the weights carry no operating point. |
| `findings[].opThreshold` | `number \| null` | no | The head's raw-sigmoid operating point (what op-norm maps to calibrated 0.5); with rawScore this gives surfaces a real margin instead of a score that reads as a coin flip. Null when unknown. |
| `findings[].evidenceRef` | `string \| null` | no |  |
| `findings[].status` | `string` (enum: `STUBBED \| COMPLETE \| ERROR`) | yes |  |
| `overallStatus` | `string` (enum: `STUBBED \| COMPLETE \| PARTIAL \| ERROR`) | yes |  |
| `agentVersion` | `string` | yes |  |
| `ranAt` | `string` | yes |  |

### report.presignCheck output

Schema: `skills/report.presignCheck.schema.json`

Advisory pre-sign check (#164): the post-sign rule library run on a saved draft that the verifier read itself, by id. Carries rule ids and severities only, never report text or rule messages (a message can quote the report). It gates nothing: Complete stays available, and post-sign report.verify remains the safety net.

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `workflowId` | `string` | yes |  |
| `draftRead` | `boolean` | yes | false when the draft could not be fetched or has no text. Nothing was checked then, which is not the same as nothing found: statusIfSigned is absent and issues is empty. |
| `statusIfSigned` | `string` (enum: `PASS \| WARN \| FAIL`) | no | What post-sign report.verify would return for this draft with the same inputs. WARN or FAIL holds the study at the sign-off gate. |
| `issues` | `array<object>` | yes |  |
| `issues[].ruleId` | `string` | yes |  |
| `issues[].severity` | `string` (enum: `INFO \| WARN \| FAIL`) | yes |  |
| `agentVersion` | `string` | yes |  |
| `checkedAt` | `string` | yes |  |

### report.verify output

Schema: `skills/report.schema.json`

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `workflowId` | `string` | yes |  |
| `verificationStatus` | `string` (enum: `PASS \| WARN \| FAIL`) | yes |  |
| `requiresHumanReview` | `boolean` | yes |  |
| `issues` | `array<object>` | yes |  |
| `issues[].ruleId` | `string` | yes |  |
| `issues[].severity` | `string` (enum: `INFO \| WARN \| FAIL`) | yes |  |
| `issues[].message` | `string` | yes |  |
| `issues[].location` | `string` | no |  |
| `agentVersion` | `string` | yes |  |
| `verifiedAt` | `string` | yes |  |

### triage.score output

Schema: `skills/triage.schema.json`

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `workflowId` | `string` | yes |  |
| `priorityScore` | `integer` | yes |  |
| `priorityTier` | `string` (enum: `STAT \| URGENT \| ROUTINE`) | yes |  |
| `rationale` | `array<string>` | no |  |
| `agentVersion` | `string` | yes |  |
| `computedAt` | `string` | yes |  |

## Event Schemas

| Event | Event Type | Schema |
| --- | --- | --- |
| StudyOpenedEvent | `ohif.study.opened` | `events/ohif-opened.schema.json` |
| OrthancStableStudyEvent | `orthanc.study.stable` | `events/orthanc-stable.schema.json` |
| ReportFinalizedEvent | `ris.report.finalized` | `events/ris-finalized.schema.json` |

### StudyOpenedEvent

Schema: `events/ohif-opened.schema.json`

M2 — emitted by the OHIF extension when a radiologist opens a study.

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `eventType` | `const: "ohif.study.opened"` | yes |  |
| `studyInstanceUID` | `string` | yes |  |
| `radiologistId` | `string` | no |  |
| `openedAt` | `string` | yes |  |

### OrthancStableStudyEvent

Schema: `events/orthanc-stable.schema.json`

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `eventType` | `const: "orthanc.study.stable"` | yes |  |
| `orthancStudyId` | `string` | yes |  |
| `studyInstanceUID` | `string` | yes |  |
| `modality` | `string` | yes |  |
| `accessionNumber` | `string` | no |  |
| `occurredAt` | `string` | yes |  |

### ReportFinalizedEvent

Schema: `events/ris-finalized.schema.json`

| Name | Type | Required | Description |
| --- | --- | --- | --- |
| `schemaVersion` | `string` | yes |  |
| `eventType` | `const: "ris.report.finalized"` | yes |  |
| `diagnosticReportId` | `string` | yes |  |
| `serviceRequestRef` | `string` | no |  |
| `status` | `string` (enum: `preliminary \| final \| amended \| corrected`) | yes |  |
| `signedBy` | `string` | no |  |
| `signedAt` | `string` | no |  |
| `lastUpdatedCursor` | `string` | yes |  |

## Agent Cards

| Name | Skills | Card File |
| --- | --- | --- |
| Communications Agent | `comms.dispatch`, `comms.checkAck`, `comms.escalate` | `cards/communications.json` |
| EHR Assistant Agent | `ehr.assembleContext` | `cards/ehr-assistant.json` |
| Impression Generation Agent | `impression.generate` | `cards/impression-generation.json` |
| Interpretation Assistant Agent | `interpretation.runTools` | `cards/interpretation-assistant.json` |
| Report Verification Agent | `report.verify`, `report.presignCheck` | `cards/report-verification.json` |
| Worklist Triage Agent | `triage.score` | `cards/worklist-triage.json` |
