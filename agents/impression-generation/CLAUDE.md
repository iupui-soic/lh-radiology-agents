# CLAUDE.md — Impression Generation Agent

**Owner:** Chaitra · **Skill:** `impression.generate` · **Port:** 8104 · **Stage:** Report

## You own
`handler.py`, `draft_sections.py`, `llm_draft.py`, `server.py`, `tests/`, card
`contracts/cards/impression-generation.json`. `draft_template.yaml` is the PI's.

## Contract
Return shape: `contracts/skills/impression.schema.json` (`impressionText`, optional `sections`,
`structuredFindings[]`, `recommendations[]`, `criticalFlags[]`).

## Timing (IMPORTANT)
The skill is **timing-agnostic**. v1 runs **post-sign** as a safety-net / structuring step;
M2 turns on **pre-sign assist** with the same I/O. Don't bake a timing assumption into the
output — just consume the inputs you're given.

## v1 vs later
- **v1:** deterministic stub draft.
- **#77 (config-gated):** `impressionText`/`recommendations` prose is LLM-authored (`llm_draft.py`)
  when `IMPRESSION_LLM_BASE_URL`/`IMPRESSION_LLM_MODEL` are set. The hosting choice is a config
  value: a local model is asked in the OpenAI chat-completions shape, and a base URL on Google's host
  goes to the Gemini Interactions API through `radagent_common.gemini`, which sends `store: false` on
  every request. Never call Gemini any other way. Unset (the default) or ANY
  failure/timeout/misconfiguration falls back to the deterministic template.
- **#141:** a draft whose `impressionText` asserts a critical finding the flags do not contain is
  refused when it was written without a report (pre-sign). Written from a report it is kept and
  logged with the workflow id, unless `IMPRESSION_LLM_REJECT_UNFLAGGED_CRITICAL=1` (a PI decision:
  the model may have read a finding the keyword scan missed). The check uses the flag scan's own
  table, both the keyword and the label spelling, so it shares that table's blind spots.
- `criticalFlags` (and `structuredFindings`) stay a deterministic derivation always — never
  influenced by the LLM path; see #78. Report Verification keys on `criticalFlags`.
- **#168:** without a report, a chest radiograph with a COMPLETE finding also gets `sections`, the
  rest of the draft report (`draft_sections.py`). No model writes them. EXAMINATION, INDICATION,
  TECHNIQUE and COMPARISON come from the order, the DICOM headers and `ehrContext`, and an empty
  source says so. FINDINGS has one line per region: the screening result, or a sentence in `[[ ]]`
  that the radiologist has to accept, because nothing read the image there. The wording is in
  `draft_template.yaml`, which the PI owns and the agent checks at startup. The model still writes
  only the impression. It is given the header and the examples in that file, never a FINDINGS line,
  and `_check_presign` refuses prose that says more than the screening did. Nothing on this path may
  read the study's own report (`tests/test_draft_sections.py` fails on any other request).
- **#213:** without a report, the impression the model wrote is one line in `[[ ]]`, which the
  radiologist has to accept like a FINDINGS line nothing read. `_check_presign` refuses what it can
  name, and a size, a severity or a diagnosis gets past it; without `sections` it does not run at
  all. The deterministic impression and the impression of a signed report carry no mark.
- **#178:** `_CRITICAL_KEYWORDS` needs one line per spelling, because the shared matcher reads a
  word and its plural and nothing longer ("infarct" does not read "infarction"). Spellings of one
  finding share a label and raise one flag. `tests/test_critical_vocabulary.py` pins the spellings.
  `scripts/decisions/tests/test_critical_vocabularies_agree.py`, outside both agents, compares the
  table with Report Verification's `_CRITICAL_TERMS`: a word only that agent knows must be added
  here or listed in that test as a deliberate difference (today `perforation` and `torsion`).
- **#140 (off by default, a PI decision):** with `IMPRESSION_SIGNED_NEGATION_CLEARS_AI_FLAG=1`, a
  critical flag that only an AI label raised is cleared post-sign when the signed report plainly
  says the finding is absent. The check has the OPPOSITE bias to the flag scan: doubt keeps the
  flag. It clears only pneumothorax (`_CLEARABLE`), only on a sentence it recognises word for word
  ("No pneumothorax.", "No pleural effusion or pneumothorax is seen."), only in FINDINGS /
  IMPRESSION / CONCLUSION (or a report with no headers), and only when the finding is named nowhere
  else. A qualifier ("no large", "no left"), a hedge or limitation, another name for it ("PTX",
  "pleural line"), a mention in any other section, or a report at the fhir2 1024-character cap all
  keep the flag. The cleared finding stays in `structuredFindings` with `severity: "discordant"`
  and is logged with the workflow id; nothing displays it yet. Unset keeps the AI flag, as today.
  Adding a finding to `_CLEARABLE` means reviewing its vocabulary first ("No mass effect" is not
  "No mass").

## Data deps
Inputs are passed in (`report`, `ehrContext`, `aiFindings`). Pre-sign it reads the order
(`openmrs_rest`) and the image headers (`orthanc_client`); both are best-effort.

## Versioning: when `AGENT_VERSION` must move (#129)
`AGENT_VERSION` in `handler.py` is stamped on every draft this agent returns. It has to move
whenever the prose or the flags can come out differently for the same inputs. Gated surfaces for
this agent: `llm_draft.py` (prompt, guards, parser), `draft_sections.py` with `draft_template.yaml`
(the sections), and the shared `radagent_common/negation.py` (the `criticalFlags` scan) and
`radagent_common/draft_fields.py` (the field mark). The deterministic template and the
`criticalFlags` derivation live in `handler.py`, which the gate cannot watch because the constant
lives there too: bump by judgement when you change either. Bump the minor (`0.x.0`) and the card
`contracts/cards/impression-generation.json` together (#124).

CI enforces it on merge requests (`scripts/check_agent_version_bumps.py`, the `agent-version-bumps`
job): a diff that touches a gated surface without moving the constant fails the pipeline. A
comment, docstring or test-only edit inside a surface is not a behaviour change; excuse it by
naming this agent in a commit message in the range, `[no-behaviour-change: impression-generation]`. A bare
token excuses nothing, and a token never excuses an agent it does not name.

## Run / test
`cd agents/impression-generation && python -m pytest -q`

## Do NOT touch
Other agents, `orchestrator/`, shared envelope, the A2A factory.
