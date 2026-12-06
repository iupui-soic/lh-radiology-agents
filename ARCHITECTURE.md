# ARCHITECTURE

Diagrams for the LH-Radiology multi-agent system. Contracts: `/contracts`. Decisions + glossary: `CLAUDE.md`. Backlog: GitLab issues.

## Components

The TLS overlay adds Caddy and routes the orchestrator, EHR Assistant, and Communications fhir2
calls through it. The workflow and ingress run in the `orchestrator` service.

```mermaid
flowchart LR
  RAD[Radiologist]
  REF[Referrer]
  CADDY[Caddy TLS front door]

  subgraph Imaging["Imaging and RIS"]
    OHIF[ohif]
    ORTHANC[(orthanc PACS)]
    RIS[openmrs RIS and fhir2]
    MARIA[(mariadb)]
    SIGN[ris-sign-bridge]
    PRESIGN[ris-presign-bridge]
  end

  subgraph Core["Workflow and worklist"]
    INGRESS[orchestrator ingress]
    WORKER[orchestrator worker / StudyWorkflow]
    TEMP[temporal]
    PG[(temporal-postgresql)]
    WL[worklist-api]
  end

  subgraph Agents["A2A agents"]
    TRI[worklist-triage]
    EHR[ehr-assistant]
    INTERP[interpretation-assistant]
    IMPR[impression-generation]
    VERIFY[report-verification]
    COMMS[communications]
  end
  LEDGER[(comms-ledger)]

  RAD -->|open viewer or sign report| CADDY
  REF -->|open inbox or acknowledgement page| CADDY
  CADDY -->|viewer| OHIF
  CADDY -->|RIS and fhir2| RIS
  CADDY -->|inbox and acknowledgement| WL
  CADDY -->|sign-off override| INGRESS
  OHIF -->|worklist and findings via viewer proxy| WL
  OHIF -->|DICOMweb via viewer proxy| ORTHANC
  OHIF -->|orchestrator API via viewer proxy| INGRESS
  WL -->|query studies| ORTHANC
  WL -->|session identity and chart context| RIS
  WL -->|read inbox tasks and record acknowledgements| LEDGER
  RIS -->|read and write RIS tables| MARIA
  SIGN -->|poll completed RIS reports| MARIA
  SIGN -->|write final DiagnosticReport| RIS
  PRESIGN -->|poll AI-authored preliminary DiagnosticReports| RIS
  PRESIGN -->|write draft into RIS report table| MARIA
  ORTHANC -->|OnStableStudy webhook| INGRESS
  INGRESS -->|resolve orders and poll finalized or corrected reports| RIS
  INGRESS -->|start and signal workflows| TEMP
  WORKER -->|poll and complete workflow tasks| TEMP
  TEMP -->|persist workflow history| PG
  WORKER -->|publish priority, findings and state| WL
  WORKER -->|write preliminary DiagnosticReport| RIS
  INTERP -->|push skill completion| INGRESS
  WORKER -->|score| TRI
  WORKER -->|assemble context| EHR
  WORKER -->|run tools| INTERP
  WORKER -->|generate impression| IMPR
  WORKER -->|verify report| VERIFY
  WORKER -->|dispatch, check acknowledgement, escalate| COMMS
  EHR -->|read clinical context| RIS
  INTERP -->|read imaging metadata and evidence| ORTHANC
  COMMS -->|write chart notification| RIS
  COMMS -->|write audit events and manage acknowledgement tasks| LEDGER
```

Stateful dependencies in the study path are shown alongside the callers. The Compose stack also
includes bootstrap and seed jobs, Temporal UI and Jaeger for setup and operations.

## State machine (one workflow instance per study)

Published worklist steps are marked on the transitions where they are emitted.
`ARCHIVED` is published as the final read state.

```mermaid
stateDiagram-v2
  state "Optional pre-sign draft" as PRESIGN_DRAFT
  state "Critical result acknowledgement wait" as CRITICAL_ACK
  [*] --> RECEIVED: Orthanc OnStableStudy
  RECEIVED --> READY_FOR_READ: triage, context and interpretation fan-out
  READY_FOR_READ --> PRESIGN_DRAFT: pre-sign attempt for eligible AI findings
  READY_FOR_READ --> AWAITING_RADIOLOGIST: no pre-sign draft
  PRESIGN_DRAFT --> AWAITING_RADIOLOGIST: publish AI_DRAFT_READY on successful write, otherwise continue
  AWAITING_RADIOLOGIST --> IMPRESSION: report_finalized, publish SIGNED
  IMPRESSION --> VERIFY: impression.generate completes
  VERIFY --> COMMUNICATE: PASS or no human review required
  VERIFY --> AWAITING_SIGNOFF: human review required, publish HELD with rule IDs
  AWAITING_SIGNOFF --> AWAITING_SIGNOFF: timer fires and pages next escalation rung
  AWAITING_SIGNOFF --> VERIFY: corrected report, regenerate impression then re-verify
  AWAITING_SIGNOFF --> COMMUNICATE: radiologist override or ladder exhausted
  COMMUNICATE --> ARCHIVED: no acknowledgement clock opened
  COMMUNICATE --> CRITICAL_ACK: clock opened, publish AWAITING_ACK with deadline
  CRITICAL_ACK --> CRITICAL_ACK: deadline expires, escalate and publish new deadline if opened
  CRITICAL_ACK --> ARCHIVED: acknowledged or acknowledgement loop ends
  ARCHIVED --> [*]

  note right of AWAITING_RADIOLOGIST: Human wait for a finalized report
  note right of AWAITING_SIGNOFF: Human wait for correction or override
  note right of CRITICAL_ACK: Human wait for referrer acknowledgement within COMMUNICATE
```

## Sequence — happy path

```mermaid
sequenceDiagram
  autonumber
  participant O as Orthanc PACS
  participant I as Ingress
  participant W as StudyWorkflow
  participant A as A2A agents
  participant WL as Worklist API
  participant Rad as Radiologist
  participant F as RIS and fhir2
  participant C as Communications

  O->>I: OnStableStudy webhook
  I->>F: resolve patient and order by accession number
  I->>W: start workflow, one instance per study

  Note over W,A: RECEIVED — parallel pre-read fan-out
  par
    W->>A: triage.score
  and
    W->>A: ehr.assembleContext
  and
    W->>A: interpretation.runTools
  end

  Note over W,WL: READY_FOR_READ
  W->>WL: publish priority tier and score
  W->>WL: publish AI findings

  opt at least one COMPLETE finding
    W->>A: impression.generate
    A-->>W: draft impression text
    W->>F: write preliminary DiagnosticReport, authorship-stamped
  end

  Note over W: AWAITING_RADIOLOGIST — durable wait
  Rad->>WL: open the reading worklist
  Rad->>O: view images
  Rad->>F: author and sign the report

  I->>F: poll DiagnosticReport status=final since cursor
  F-->>I: finalized report
  I-->>W: signal report_finalized

  Note over W: IMPRESSION
  W->>A: impression.generate
  Note over W: VERIFY
  W->>A: report.verify
  A-->>W: PASS

  Note over W,C: COMMUNICATE
  W->>C: comms.dispatch
  C->>F: notification into the chart
  C-->>W: ack Task and deadline
  W->>C: comms.checkAck
  C-->>W: acknowledged

  Note over W: ARCHIVED
  W->>WL: publish read state
```

## Trigger map
Summary: **Orthanc** Python plugin → ingress webhook starts the workflow;
the **RIS poller** (`fhir2 DiagnosticReport?status=final&_lastUpdated=gt{cursor}`) signals the
waiting workflow; **OHIF** reads the **Worklist API** for the priority-ordered reading list
(M2: emits `StudyOpenedEvent` for pre-sign assist).

## Deployment (dev)
`docker-compose.yml` brings up Orthanc, OHIF, OpenMRS + MariaDB, and the Temporal stack
(server + Postgres + UI). Orchestrator (ingress + worker) and the six agents run as services
in M1 (Dockerfiles added then). Temporal hosting is self-hosted for dev; Temporal Cloud is a
prod option. Image tags in compose are starting points — pin them per environment.
