# Design proposal: an LLM picks extra EHR context per study, with the fixed packet as the floor (#138)

Status: a proposal, nothing built. Question from SIIM CAIMI26 (2026-10-26): can an LLM decide what
EHR data to pull for a study? This note answers #138's "done when": the allow-list, the contract
change, and the fallback. Section 10 lists the decisions that are the PI's.

## 1. What exists today

`agents/ehr-assistant/handler.py` builds one fixed packet for every study (`ehr.assembleContext`).
The workflow awaits it together with triage and interpretation, and only then publishes the triage
priority and the CAD findings and offers the pre-sign draft (`orchestrator/workflow.py`). The study
is already on the reading worklist from Orthanc while that runs, at the default ROUTINE / 50
(`integrations/worklist-api/main.py`).

| Slice | fhir2 read | Used by |
|---|---|---|
| `priorStudies` | `ImagingStudy?patient=` | the pre-sign draft's COMPARISON line (#168) |
| `relevantLabs` | `Observation?patient=&code=` creatinine + six eGFR LOINCs | `contrastFlags.egfr`, impression prompt |
| `activeProblems` | `Condition?patient=&clinical-status=active` | impression prompt |
| `allergies` | `AllergyIntolerance?patient=` | `contrastFlags.priorReaction` |
| `medicationFlags` | `MedicationRequest?patient=` matched to five RxNorm/text rules | `contrastFlags.onMetformin`, verification rule `anticoagulant-bleed-unaddressed` |

Every read is lean (codes, values, dates, a display name, never a record dump) and failure-isolated:
one slice failing does not fail the packet. The packet rides in the orchestrator's workflow state
(pass-forward) to impression and verification.

## 2. The constraints that shape everything

**The fixed packet is the floor.** Verification's `anticoagulant-bleed-unaddressed` rule reads
`medicationFlags.onAnticoagulant`. If a model chose the reads and skipped the medications, that rule
would stop firing with no error anywhere. So the fixed packet is computed exactly as today, first,
with no model involved, and the model can only **add** reads. It cannot remove, replace or reorder
a fixed slice.

**Extra context must not stand in for the radiologist's words.** The same rule decides "the report
already addressed anticoagulation" from the signed IMPRESSION and RECOMMENDATION, and `inr` is one
of its markers (`agents/report-verification/rules/custom/anticoagulant_bleed_unaddressed.py`,
`_addressed`). Since #179 it reads the signed report, not the generated impression, so an INR in the
post-sign impression prompt no longer silences it. One path is left: an extra read that reaches the
pre-sign draft (placement (a) in section 3). If the draft's impression repeats an INR and the
radiologist keeps that line, the signed report names the INR, and a bleed on an anticoagulated
patient passes verification as addressed. So before any extra read is shown to the model that writes
the pre-sign draft, one of these has to be true:

- coagulation results stay out of the pre-sign prompt, or
- the PI decides that a draft line the radiologist kept counts as the radiologist addressing it.

Either way a test pins it: bleed + `onAnticoagulant` + extras present must still WARN when the
signed report does not address the drug. And no rule may use an extra read: if a rule needs INR, INR
moves into the fixed packet first.

Two gaps that already exist in the floor, noted so this work does not build on them unaware: a
failed medication read comes back as five `false` flags, not as "unknown", so the rule is silent
after a fhir2 error; and a named problem such as "long-term anticoagulant use" in `activeProblems`
already reaches the pre-sign prompt, so the same path exists today without any extra read.

## 3. Where it runs

What a clinician can actually read matters here. The only generated text a radiologist sees is the
**pre-sign draft** (#26), generated right after the fan-out for a study with a COMPLETE finding and
offered into the RIS report form. Since #168 it is a whole report for a chest film, and its
COMPARISON line already comes from the fixed packet. The post-sign `IMPRESSION` step runs after
signing, and its prose is read only by verification. Three placements:

| Placement | Reaches | Cost |
|---|---|---|
| (a) after the priority and findings publish, before the pre-sign draft, with a bounded wait | the pre-sign draft, so the RIS report form | extra EHR values in the one authorised fhir2 write, beyond the prior studies it carries since #168: the #26 and #168 conditions need PI + lead re-confirmation for them |
| (b) parallel to the read, joined before post-sign `IMPRESSION` | nothing a person reads today; only verification's input | none on timing, but see section 2 |
| (c) inside `ehr.assembleContext` with a time budget | everything (a) reaches | delays the priority publish, so a STAT study sits at ROUTINE / 50 for as long as the model takes |

(b) is only worth building together with a reader-facing surface (the OHIF priors panel is not
registered today). (c) is not recommended. **PI**: (a) or (b).

Whichever is chosen, the orchestrator change is not a one-liner: a new activity on a path that
studies parked at `AWAITING_RADIOLOGIST` have already walked needs a `workflow.patched()` marker, a
bounded retry with the failure caught (the `_presign_impression` pattern), and a stated rule for
what happens when the sign arrives before the extras do.

## 4. The allow-list

The model never writes a query. It returns ids from a fixed list; each id maps to one read-only
fhir2 search with fixed parameters and a lean projection, all in code and reviewed like any rule.

Starter list:

| Read id | fhir2 search (LOINC) | Example study that needs it |
|---|---|---|
| `coagulation` | INR (6301-6, 34714-6), platelets (777-3, 26515-7) | head CT after a fall on an anticoagulant |
| `d-dimer` | D-dimer FEU (48065-7), DDU (48066-5) | CT pulmonary angiogram |
| `cardiac-markers` | troponin I (10839-9, hs 89579-7), troponin T (6598-7, hs 67151-1) | chest pain, CT coronary or aorta |
| `inflammatory-markers` | CRP (1988-5), WBC (6690-2, 26464-8), lactate (2524-7, blood 32693-4) | abdominal CT for sepsis or abscess |
| `renal-extended` | potassium (2823-3), BUN (3094-0) | contrast study with a borderline eGFR |
| `pregnancy` | hCG quantitative (21198-7), qualitative (2106-3) | abdomen or pelvis CT in a patient who could be pregnant |
| `vitals-latest` | heart rate (8867-4), systolic and diastolic BP (8480-6, 8462-4), SpO2 (59408-5), temperature (8310-5) | PE or pneumothorax workup |
| `recent-encounters` | `Encounter?patient=` in the 30 days before the study date | context for a follow-up study |

The codes are listed from general LOINC knowledge for this proposal and were not checked against
a LOINC release here. Check each one against loinc.org, and against the concepts this OpenMRS
actually maps (#84), before a read is built on it.

Rules for the list:

- Read-only searches only, through `radagent_common.fhir_client`, never free-form parameters.
  Adding an id is a code change with review, never configuration the model can reach.
- **Every value keeps its code and unit.** D-dimer FEU and DDU differ about two-fold, and a
  quantitative hCG is a number where a qualitative one is positive or negative.
- **Every read has a maximum age**, set per id by the PI and enforced in the handler, and the age is
  shown wherever the value is. Today's prompt formatter prints `display: value unit` with no date,
  so a two-year-old normal INR would read as current.
- **Every code gets a fixed, reviewed label in code.** The impression prompt drops entries without a
  display name (bare codes made the model invent diagnoses).
- `pregnancy` is sensitive. **PI**: include it at all, and whether it may reach any prompt.

What the client cannot do yet, so the list is not buildable as-is:

- `_lean_observation` reads `valueQuantity` and `valueString` only. A qualitative result
  (`valueCodeableConcept` / `valueBoolean`, the usual shape for 2106-3) loses its value.
- `search_observations` has no sort and no cap and follows every page. "Latest value" on an
  inpatient's vitals means paging all of them unless `_sort` / `_count` are proven on this fhir2.
- `Fhir2Client` has no Encounter read that returns content. `search_follow_up_since` (#139) lists
  Encounter references by `_lastUpdated`, which is when the record changed, not when the visit was.
  It needs a new method in the shared library, and `Encounter?date=` is unverified on a fhir2 that
  already rejects several standard parameters.
- A LOINC only matches when the OpenMRS concept carries that reference map (#84). Without it the
  read comes back empty, silently. Empty does not mean absent, and the result must say which.

## 5. How the model chooses

The model and the baseline table get the **same inputs**, or the comparison in section 9 means
nothing: modality, study description, order reason codes (ICD-10), and a few derived values from the
fixed packet as booleans or bands only (`onAnticoagulant`, an eGFR band; age band and sex if the PI
allows them). No direct identifiers by design; the study description is free text, so that cannot be
promised outside the cohort.

The model returns `{"picks": ["coagulation", "vitals-latest"]}`, at most 3 ids. The parser keeps only
ids on the allow-list, drops duplicates and caps the count. Same hosting-agnostic OpenAI-compatible
call as `agents/impression-generation/llm_draft.py`, with its own `EHR_LLM_BASE_URL` /
`EHR_LLM_MODEL` and the same plaintext-transport guard. The result records which model chose.

The shared decision client from #142 (`radagent_common.decision_client`, `choose("EHR", ...)`) is the
other way, and the example in `docs/decision-models.md` is this very choice. It never raises, and it
rejects an answer that names an id it was not offered. Its answer is one probability distribution,
made for picking one option, so taking up to three reads from it needs a threshold per id, which the
evaluation in section 9 would have to set. For cohort data only a local model qualifies for it today
(`docs/decision-models.md`, Hosting).

**The baseline is a reason-code table**, built first: reason-code families to read ids (I26 to
`d-dimer`, S06 with `onAnticoagulant` to `coagulation`). No model, auditable, and what the model has
to beat.

The whole skill sits behind a default-off switch, like every new PHI flow in this repo.

Hosting: the prompt carries cohort data (study description, reason codes), so run-book item 3a
(`docs/showcase-runbook.md`) applies: Gemini with zero data retention, or a local model. 3a was
written for the impression model; extending it to a second caller is a PI decision.

## 6. The contract change

Contract-first (golden rule 1): schema and code change in the same MR. For a separate skill the file
must be named `contracts/skills/ehr.extendContext.schema.json` (`paths.skill_schema` looks for
`<skill_id>.schema.json` first; any other name falls back to `ehr.schema.json` and every reply
fails validation). Sketch of the output:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "urn:lhrad:skill:ehr.extendContext:output:1.0.0",
  "title": "ehr.extendContext output",
  "type": "object",
  "additionalProperties": false,
  "required": ["schemaVersion", "workflowId", "selectedBy", "extraReads", "agentVersion", "assembledAt"],
  "properties": {
    "schemaVersion": {"type": "string", "pattern": "^[0-9]+\\.[0-9]+\\.[0-9]+$"},
    "workflowId": {"type": "string"},
    "selectedBy": {"enum": ["model", "rules", "none"]},
    "selectorModel": {"type": "string"},
    "extraReads": {
      "type": "array",
      "maxItems": 3,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["readId", "status", "results"],
        "properties": {
          "readId": {"enum": ["coagulation", "d-dimer", "cardiac-markers", "inflammatory-markers",
                              "renal-extended", "pregnancy", "vitals-latest", "recent-encounters"]},
          "status": {"enum": ["ok", "empty", "unmapped", "failed"]},
          "results": {
            "type": "array",
            "maxItems": 5,
            "items": {
              "type": "object",
              "additionalProperties": false,
              "required": ["code", "label", "date"],
              "properties": {
                "code": {"type": "string"},
                "label": {"type": "string"},
                "value": {"type": ["number", "string"]},
                "unit": {"type": "string"},
                "date": {"type": "string"}
              }
            }
          }
        }
      }
    },
    "agentVersion": {"type": "string"},
    "assembledAt": {"type": "string", "format": "date-time"}
  }
}
```

`readId` is an enum, so the contract itself pins the allow-list; result items are closed, so the
lean projection is enforced and no free text can ride along; a failed read sends `results: []` with
its `status`.

Also part of that MR, and easy to miss: the skill INPUT (`studyContext` plus the fixed packet passed
forward as `ehrContext`, so the skill never re-fetches medications); the skill on
`contracts/cards/ehr-assistant.json` with `AGENT_VERSION` and the card moving together; the handler's
skill dispatch; `mocks/mock_agent.py` and the walking skeleton. The extras travel to later skills
under their own payload key, never merged into `ehrContext`, so rules keep reading the fixed packet.

## 7. Fallback, stated once

| Situation | `selectedBy` | `extraReads` |
|---|---|---|
| Feature switch off, or the patient is unresolved | `none` | `[]`, no model call and no reads |
| Model unset, down, slow, or returns junk | `rules` | the reason-code table's picks |
| Model answers and picks nothing | `model` | `[]` |
| Model picks an id not on the list | `model` | that id is dropped, the rest run (the #142 client rejects the whole answer instead, so the row for junk applies) |
| One read fails in fhir2, or its LOINC is not mapped | as chosen | that entry has `status: failed` or `unmapped` and `results: []`; the others are kept |
| The whole skill fails | n/a | the workflow proceeds without extras, logged |

In every row the fixed packet is exactly what it is today.

## 8. Who uses the extra context

A person has to be able to read it for it to matter, which is the placement question in section 3.
Until the rule interaction in section 2 is resolved it goes into no prompt at all: step 1 of the build
only fetches and records.

## 9. How to evaluate it

Selection can be evaluated on the 100-study showcase cohort, locally (DUA): a clinician or the PI
lists which reads they would want per study, and the model's picks and the table's picks are scored
against that list (reads missed, reads added for nothing), with latency and failure rate.

Values cannot. No dataset in the plan carries these labs or vitals: the cohort ETL provisions only
two lab concepts, creatinine and eGFR (`scripts/mimic/bootstrap_radiology_concept.py`), and EMBED
ships no EHR resources. Checking how a draft uses the values needs the ETL extended (each new LOINC
needs a concept and a reference map, #84) or synthetic fixtures.

## 10. Open decisions (PI)

1. Placement: (a) before the pre-sign draft, or (b) parallel to the read with a reader-facing surface.
2. If (a): re-confirm the #26 and #168 write conditions for extra EHR values in the draft.
3. How the anticoagulant rule and an INR in the pre-sign prompt are kept apart (section 2).
4. The starter allow-list, the maximum age per read, and whether `pregnancy` is on it.
5. Which derived values, and whether age band and sex, the selector may see.
6. Model or table: build the table, and add the model only if it beats it.
7. Extending run-book 3a to a second LLM caller.
8. Ownership: the EHR Assistant is Parvati's workstream, step 4 below touches the impression agent,
   and the verification rules are the PI's. This note is a proposal for them to accept, change or
   decline.

## 11. Suggested build order

1. `ehr.extendContext` behind a default-off switch, with the reason-code table only: schema, card,
   orchestrator wiring with its patch marker. Fetch and record; no prompt use.
2. The client gaps in section 4 that the chosen reads need.
3. Evaluate the table's picks (section 9). Add the model selector only if it would beat the table.
4. Prompt use, only after decision 3 is made and pinned by its test.
