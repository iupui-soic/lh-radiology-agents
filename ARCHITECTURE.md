# ARCHITECTURE

Diagrams for the LH-Radiology multi-agent system. Contracts: `/contracts`. Decisions + glossary: `CLAUDE.md`. Backlog: GitLab issues.

## Components

Clinicians enter through Caddy in the TLS deployment. An Orthanc webhook starts the study
workflow through ingress. The worker calls the six agents through unary A2A requests.
Ingress and the worker run in the same orchestrator service.

```mermaid
flowchart LR
  subgraph group1["Clinical access"]
    rad[Radiologist]
    ref[Referrer]
    edge[Caddy]
    viewer[OHIF]
  end

  subgraph group2["Study orchestration"]
    ingress[Orchestrator ingress]
    temporal[Temporal]
    worker[StudyWorkflow worker]
    pg[(Temporal PostgreSQL)]
  end

  subgraph group3["A2A agents"]
    triage[Worklist Triage]
    ehr[EHR Assistant]
    interp[Interpretation Assistant]
    impr[Impression Generation]
    verify[Report Verification]
    comms[Communications]
  end

  subgraph group4["Worklist and clinical records"]
    wl[Worklist API]
    pacs[(Orthanc PACS)]
    ris[OpenMRS RIS and fhir2]
    ledger[(Communications ledger)]
  end

  subgraph group5["RIS report exchange"]
    presign[ris-presign-bridge]
    sign[ris-sign-bridge]
    db[(MariaDB)]
  end

  rad -->|open viewer or sign report| edge
  ref -->|open inbox or acknowledge| edge
  edge -->|viewer| viewer
  edge -->|RIS and fhir2| ris
  edge -->|inbox, acknowledgement, viewer sign-in| wl
  edge -->|sign-off override| ingress
  viewer -->|worklist and findings| wl
  viewer -->|DICOMweb| pacs
  viewer -->|study opened| ingress
  wl -->|query studies| pacs
  wl -->|session identity and chart context| ris
  wl -->|read inbox tasks and record acknowledgements| ledger
  pacs -->|OnStableStudy webhook| ingress
  ingress -->|start and signal workflows| temporal
  worker -->|poll and complete tasks| temporal
  temporal -->|store workflow history| pg
  worker -->|priority, findings and state| wl
  worker -->|score| triage
  worker -->|assemble context| ehr
  worker -->|run tools| interp
  worker -->|generate impression| impr
  worker -->|verify report| verify
  worker -->|dispatch, check ack, escalate| comms
  ehr -->|read clinical context| ris
  impr -->|read report text| ris
  verify -->|read report text| ris
  interp -->|read imaging metadata and evidence| pacs
  comms -->|write chart notification| ris
  comms -->|record audit events and manage ack tasks| ledger
  worker -->|write preliminary DiagnosticReport| ris
  presign -->|poll AI-authored preliminary reports| ris
  presign -->|write draft into RIS report table| db
  ris -->|read and write RIS tables| db
  sign -->|poll completed RIS reports| db
  sign -->|write final DiagnosticReport| ris
  sign -->|show a refused sign| wl
  ingress -->|resolve orders and poll final or corrected reports| ris
```

In the TLS overlay, the orchestrator, EHR Assistant, and Communications fhir2 calls go through
Caddy. The Compose stack also includes bootstrap and seed jobs, Temporal UI, and Jaeger for
setup and operations.

## State machine (one workflow instance per study)

Published worklist steps are marked on the transitions where they are emitted.
`ARCHIVED` is published as the final read state.

```mermaid
stateDiagram-v2
  state "Critical result acknowledgement wait" as CRITICAL_ACK
  [*] --> RECEIVED: Orthanc OnStableStudy
  RECEIVED --> READY_FOR_READ: triage, context and interpretation fan-out
  READY_FOR_READ --> AWAITING_RADIOLOGIST: ready for the radiologist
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

  note right of READY_FOR_READ: Optional pre-sign draft within READY_FOR_READ. Publish AI_DRAFT_READY after a successful write.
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
  participant Ref as Referrer
  participant L as Communications ledger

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

  opt eligible AI findings and a successful pre-sign write
    W->>A: impression.generate
    A-->>W: draft impression text
    W->>F: write preliminary DiagnosticReport, authorship-stamped
    W->>WL: publish AI_DRAFT_READY
  end

  Note over W: AWAITING_RADIOLOGIST — durable wait
  Rad->>WL: open the reading worklist
  Rad->>O: view images
  Rad->>F: author and sign the report

  I->>F: poll DiagnosticReport status=final since cursor
  F-->>I: finalized report
  I-->>W: signal report_finalized
  W->>WL: publish SIGNED

  Note over W: IMPRESSION
  W->>A: impression.generate
  Note over W: VERIFY
  W->>A: report.verify
  A-->>W: PASS

  Note over W,C: COMMUNICATE
  W->>C: comms.dispatch
  opt critical result opens an acknowledgement clock
    C->>L: record communication and open acknowledgement Task
    opt chart notification enabled
      C->>F: write chart notification with acknowledgement link
    end
    C-->>W: ack Task and deadline
    W->>WL: publish AWAITING_ACK with deadline
    Note over W: Durable sleep until the deadline
    Ref->>WL: acknowledge on the Worklist API page
    WL->>L: complete acknowledgement Task
    W->>C: comms.checkAck at the deadline
    C->>L: read acknowledgement Task
    C-->>W: acknowledged
  end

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
