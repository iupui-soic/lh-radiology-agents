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
  ingress -->|read study description| pacs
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
  interp -->|read images and tags, optional evidence capture write| pacs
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

The boxes are workflow states. The worklist steps and human waits are described below.

```mermaid
stateDiagram-v2
  direction TB
  [*] --> RECEIVED: Orthanc OnStableStudy
  RECEIVED --> READY_FOR_READ: pre-read results ready
  READY_FOR_READ --> AWAITING_RADIOLOGIST
  AWAITING_RADIOLOGIST --> IMPRESSION: report finalized
  IMPRESSION --> VERIFY: impression generated
  VERIFY --> COMMUNICATE: verification clears
  VERIFY --> AWAITING_SIGNOFF: review required
  AWAITING_SIGNOFF --> VERIFY: corrected report
  AWAITING_SIGNOFF --> COMMUNICATE: hold released
  COMMUNICATE --> ARCHIVED: dispatch and any ack wait finish
  ARCHIVED --> [*]
```

- Within `READY_FOR_READ`, a successful optional pre-sign draft write publishes `AI_DRAFT_READY`.
- `AWAITING_RADIOLOGIST` waits for the finalized report. The workflow publishes `SIGNED`
  when the signal arrives, before generating the post-sign impression.
- `AWAITING_SIGNOFF` publishes `HELD` with rule IDs and escalates on rung timers while waiting
  for a correction or override. A correction regenerates the impression before re-verification.
  An override or an exhausted escalation ladder releases the hold into `COMMUNICATE`.
- Within `COMMUNICATE`, a critical result with an open acknowledgement task publishes
  `AWAITING_ACK` with its deadline and acknowledgement task. An acknowledgement on the Worklist API
  page wakes the wait through the ingress, and the workflow reads the task then rather than at the
  deadline. An overdue task can escalate and open a new deadline. The study archives after the
  wait ends, or directly after dispatch if no clock opened.
- The final read state published to the worklist is `ARCHIVED`.
- A study never waits for the worklist. A publish that gets no answer is kept, and the worker sends it
  again until the Worklist API takes it, so the list catches up after an outage.

## Sequence — happy path

This shows a newly started study that clears verification without a hold. The optional critical
result path shows acknowledgement by the first deadline. The state diagram covers corrections,
overrides, and escalation.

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
  participant PB as RIS pre-sign bridge
  participant SB as RIS sign bridge
  participant C as Communications
  participant Ref as Referrer
  participant L as Communications ledger
  participant FU as Follow-up workflow

  O->>I: OnStableStudy webhook
  I->>O: read study description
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
    PB->>F: poll for the AI-authored preliminary report
    PB->>F: project the draft into the RIS report table
  end

  Note over W: AWAITING_RADIOLOGIST — durable wait
  Rad->>WL: open the reading worklist
  Rad->>O: view images
  Rad->>F: author and sign the report
  SB->>F: read the completed RIS report row
  SB->>F: write the final DiagnosticReport

  I->>F: poll DiagnosticReport status=final since cursor
  F-->>I: finalized report
  I-->>W: signal report_finalized
  W->>WL: publish SIGNED

  Note over W: IMPRESSION
  W->>A: impression.generate
  A->>F: read signed report text by ID
  A-->>W: post-sign impression
  Note over W: VERIFY
  W->>A: report.verify
  A->>F: read signed report text by ID
  A-->>W: verification clears

  Note over W,C: COMMUNICATE
  W->>C: comms.dispatch
  alt critical result opens an acknowledgement clock
    C->>L: record communication and open acknowledgement Task
    opt chart notification enabled
      C->>F: write chart notification with acknowledgement link
    end
    C-->>W: ack Task and deadline
    W->>WL: publish AWAITING_ACK with deadline and ack Task
    par workflow waits
      W->>W: durable wait until the deadline or an acknowledgement
    and referrer acknowledges before the deadline
      Ref->>WL: acknowledge on the Worklist API page
      WL->>L: complete acknowledgement Task
      WL->>I: acknowledgement for the study's workflow
      I->>W: critical_result_acknowledged signal
    end
    W->>C: comms.checkAck when woken, or at the deadline
    C->>L: read acknowledgement Task
    C-->>W: acknowledged
  else routine result
    C-->>W: dispatch result without an acknowledgement clock
  end

  Note over W: ARCHIVED
  W->>WL: publish ARCHIVED read state
  opt acknowledged result and follow-up enabled
    W->>FU: start follow-up child workflow
  end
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
