# CLAUDE.md — Communications Agent

**Owner:** Pranathi (lead) · **Skills:** `comms.dispatch` / `comms.checkAck` / `comms.escalate` · **Port:** 8106 · **Stage:** Communicate

## What this is
The existing LH Communications service, being grown into the real **CritCom** (Critical-Results
Communication) agent (#52). The orchestrator hands off at COMMUNICATE and drives the
notify → check-ack → escalate loop. Three skills:
- **`comms.dispatch`** — classify the finding (ACR), page the right provider, open an ack clock.
- **`comms.checkAck`** — poll the acknowledgement Task; reports status + `overdue` and, once
  acknowledged, the answer given on the ack page (`disposition`, #139).
- **`comms.escalate`** — escalate an unacknowledged critical result to the on-call provider.

## Contract
Per-skill schemas: `contracts/skills/comms.dispatch.schema.json`,
`comms.checkAck.schema.json`, `comms.escalate.schema.json` (each: top-level = output,
`$defs/input` = input). Card: `contracts/cards/communications.json`. The orchestrator acts on
`taskId` + `deadline` + escalate's `escalated` boolean; `acrCategory` is optional/informational.

## The two stores
Clinical context is READ from **fhir2** (`radagent_common.fhir_client`, read-only). The
notification and its ack are WRITTEN to the **comms ledger** (`radagent_common.comms_ledger`,
a separate HAPI FHIR server) — fhir2 implements neither `Communication` nor `PractitionerRole`.
See `comms_ledger.py` for the full reasoning.

`resolve_ordering_provider` carries `ServiceRequest.requester` **verbatim** and never dereferences
it: the order lives in fhir2 and the on-call directory in the ledger, so following that reference
across stores would be a guess about matching ids. Recording who we notified does not require
dialling them. The on-call provider IS dereferenced — `PractitionerRole` is ledger-native.

## The closed loop (#52 MR 3, real)
`comms.dispatch` classifies (ACR), and for a **critical** result writes a `Communication` ("we told
someone") + an ack `Task` ("did they answer"), returning `communicationId` / `taskId` / `deadline` /
`recipient`. A **routine** result posts to the EHR inbox and opens **no ack clock** — a timer on a
clean chest X-ray is how alert fatigue starts. A verification warning without a critical flag is Cat2
when it can change care (a critical word nobody flagged, a bleed on an anticoagulant, a side that
disagrees). A warning about the report itself (`ABOUT_THE_REPORT` in `classifier.py`: a missing
section, a draft line left in) is a routine result once a radiologist has released the hold, and Cat2
when nobody answered it (#230; the workflow sends `signoffOutcome`). `comms.checkAck` reads the Task;
`comms.escalate` marks it FAILED and opens a fresh loop on the on-call provider.

`comms.escalate` is safe to run twice (#199). It reads the Task first and leaves an acknowledged
one alone, paging nobody. The FAILED write is conditional on the version read (`If-Match`; a
conflict means read again and decide again). The Communication and Task it opens carry the overdue
Task's id (`http://critcom/escalation-of`), so a retried escalation returns them instead of paging
on-call a second time.

`comms.dispatch` is safe to run twice as well (#232). The workflow sends a `dispatchKey`, its run id
and the number of the dispatch in that run, and the Communication and the Task of a critical result
carry it (`http://critcom/dispatch-key`). When an answer is lost and the call is made again, the agent
finds that Communication and returns it with its Task: the same recipient, the same deadline, no
second message and no second model call. A call without a key writes a pair of its own each time.

FAILED alone does not say anyone was paged: with nobody on call, nobody was. So the escalation then
records on the FAILED Task what it did (#204): an `http://critcom/escalation-outcome` extension,
`paged` or `nobody-paged` (`radagent_common.comms_ledger`). The ack page says on-call has been paged
only when it reads `paged`. The write is best-effort and conditional like the FAILED one; a Task
without it, as every one failed before #204, makes the page say nothing about on-call.

After the orchestrator's last escalation nobody is paged any more. It then sends `failIfOverdue` with
`comms.checkAck`, and a missed Task is marked FAILED and `nobody-paged` by the check itself. A late
acknowledgement is still accepted and recorded as late, as on every FAILED Task (#128).

Ack windows: Cat1 = 60 min, Cat2 = 24 h (`CRITCOM_CAT{1,2}_ACK_TIMEOUT_MINUTES`).

**The agent never self-fires a timer.** It opens the clock and reports the deadline; the
orchestrator owns the durable wait and calls back (#52 MR 4).

## Specialty-routed on-call paging (#58)
Both on-call paths (dispatch's no-requester fallback and `comms.escalate`) derive a subspecialty
from `StudyContext.study` (modality + description) via `routing.py` and narrow the directory
search to it, so a critical intracranial finding pages neuro call — not whoever the directory
lists first. The mapping and the **out-of-specialty fallback dial** live in
`specialty-routing.yaml` beside the agent (CI-validated against
`contracts/specialty-routing.schema.json`; `SPECIALTY_ROUTING_PATH` overrides the path).
A keyword matches where a word starts or ends, never only inside one ("liver" is not read in
"delivery"), a multi-valued modality such as `MG\SR` matches on any of its values, a rule's
`excludeKeywords` are phrases its keywords are not read inside ("femoral head" for neuro), and a
matching rule with no usable `specialty` is skipped, not the end of the scan (#197). The dial:
`any-on-call` pages whoever is on call and stamps the Communication with an
`http://critcom/routing|out-of-specialty` category; `none` pages nobody — the miss is recorded
(`SKIPPED` / `escalated: false`) and the study archives, with **no automatic human backstop**
(the #29 ladder pages only at the post-sign verification hold and does not react to dispatch
outcomes). The two fail in opposite directions — the dial is a safety call (issue #58 item 3),
so change its default only with PI sign-off. An unmapped study searches unnarrowed (pre-#58
behaviour); the ordering-provider path never consults routing.

## v1 vs later
- **v1:** the ACR classifier is deterministic — it reads Impression's `criticalFlags` and
  Verification's status, not the narrative (`classifier.py`). No pager, SMS, email or in-app channel
  is connected, so a page on one answers `SKIPPED`, never `SENT` (#227): that is every #29 rung, the
  #139 follow-up reminder and a critical result's `oncall-pager`. What is real for a critical result
  is the FHIR record of it, which the RIS shows the physician (#161).
- **#79 (behind `EHR_INBOX_WRITE_ENABLED`, default off):** the `ehr-inbox` channel for a
  CRITICAL result is real — `tools.deliver_critical_result_to_chart` writes an Observation into
  fhir2 (dedicated authorship concept, ack-task-marker idempotency, best-effort: a failure is a
  `FAILED` channel result, never a raise that would keep the dispatch retrying). Routine
  results and #29 rung pass-throughs never write. The flag stays off until the PI write-path
  sign-off is recorded on #79; see `docs/ehr-inbox-notification.md`.
- **M3:** real pager/SMS delivery + the real Gemini ACR classifier behind the same `classify()`
  signature (the pattern `interpretation-assistant/registry.py` uses).

> ## Two gates. Do not double-page.
> **#29's ladder** = "the radiologist hasn't RESOLVED the verification hold on their signed
> report". Its fired rung arrives as an `escalation` input slice on `comms.dispatch`; the ladder
> already chose who/how and owns the cadence, so **no ack clock is opened** — a comms-side Task
> would double-clock the same human.
> **checkAck/escalate** = "the ordering physician didn't ACK a communicated critical result".

## Optional LLM prose (`composer.py`)
The deterministic layer **decides** (category, recipient, deadline, escalation — the #78
model-free-trigger thesis) and writes the message in the CritCom protocol format: the finding is the
label word for word, then the category and the action plan. The model only **writes** one sentence of
general background into it. Invariants, all pinned in `tests/test_composer.py`:
- `COMMS_LLM_COMPOSER` defaults **off** and is the only switch on either backend.
- **Two backends, one behaviour.** Unset `COMMS_LLM_BASE_URL` → the Gemini path
  (`COMMS_LLM_MODEL` defaults `gemini-3.5-flash-lite`, `GEMINI_API_KEY` required). The default is
  a pinned name and not the provider's `-latest` alias, so the wording of a notification changes
  only through a reviewed change. A pinned name retires: the provider stopped serving the
  retired `gemini-2.5-flash-lite` to new keys while its model list still showed it (#215), and
  its 404 message names the successor. Gemini is asked through `radagent_common.gemini` (the
  Interactions API), which sends `store: false` on every request, so neither the request nor the
  answer is stored or logged in our Google project. Never call it any other way. A
  `COMMS_LLM_BASE_URL` on Google's host goes there too, with `COMMS_LLM_API_KEY`, or
  `GEMINI_API_KEY` when that is unset. Any other `COMMS_LLM_BASE_URL` → an
  OpenAI-compatible `/chat/completions` endpoint; `COMMS_LLM_MODEL` is then required
  (half-set warns and falls back — it never silently reverts to Gemini) and `COMMS_LLM_API_KEY` is
  optional, since a local model wants none.
- Keys come from the operator's environment only — never a file, never a log line. `GEMINI_API_KEY`
  rides `x-goog-api-key`, `COMMS_LLM_API_KEY` rides `Authorization` (`x-goog-api-key` at Google);
  neither touches a URL.
- **Egress transport guard** (`COMMS_LLM_ALLOW_INSECURE`, same truthy set): `https` or a genuine
  loopback host is fine; plaintext to anything else is refused, because the finding label is
  cohort-derived. Note from a **container** nothing on the docker host is loopback, so a local
  model reached as `host.docker.internal` needs the opt-in — that is the real deployment case.
- **Fallback always**: flag off / no key / timeout (`COMMS_LLM_TIMEOUT_SECONDS`, default 5) /
  any error → the deterministic one-liner. The composer cannot fail or delay a page.
- **A fallback can be seen** (#215). Each one logs its reason and then a count:
  `composer fell back to the deterministic text (N of M attempts since start)`. Counts only, no
  finding and no prose. On the hosted stack the composer fell back on every dispatch from #75
  until #189 (a certificate failure) and looked like a composer that works, so read that line
  after a deploy. A 404 on the Gemini path gets its own reason, which names the model and
  `COMMS_LLM_MODEL`: that is how a retired or mistyped model shows.
- **The 5s bound is a paging decision, not a backend one** — so the model is chosen to fit the
  bound, never the bound widened to fit the model. Measured on an ollama host
  with the prompt before 0.13.0, all four replies accepted by the category check in every case:

  | model | cold (s) | warm p50 (s) | warm max (s) |
  |---|---|---|---|
  | `llama3.2:3b` | 5.2 | **2.8** | **3.1** |
  | `phi3` (3.8B) | 17.4 | 4.5 | 4.6 |
  | `qwen2.5:7b` | 10.3 | 5.0 | 5.4 |

  So a **3B-class model composes inside the bound with real headroom**, and a 7B one straddles
  it. Prose quality is not the discriminator here — every model's reply passed the
  contradicts-the-category check — so pick on latency.

  The **cold** column is a load, not an inference: ollama evicts an idle model (default ~5 min)
  and the next call pays to page it back in. So the first critical result after a quiet spell
  falls back to the deterministic one-liner even on the fastest model. That is the design working
  — nobody waits on a model — but it means a demo should warm the model at stack start (or pin it
  resident) rather than discover the cold path live. Note `phi3` costs more cold than `qwen2.5:7b`
  despite being half the size; size predicts warm latency, not load time.

  The same holds on the Gemini path. Measured on the demo host on 2026-12-19 with the prompt before
  0.13.0, 12 calls each at the 5 s bound, every reply that arrived accepted by the category check
  (#215). That
  was the older `generateContent` call. On the Interactions API the default is as fast: 8 of 8
  composed, p50 0.7 s, slowest 0.8 s (demo host, 2026-12-30, made-up findings):

  | model | composed | p50 (s) | slowest (s) |
  |---|---|---|---|
  | `gemini-3.5-flash-lite` (the default) | 12 of 12 | **0.7** | **0.8** |
  | `gemini-3.1-flash-lite` | 12 of 12 | 0.7 | 1.1 |
  | `gemini-3.5-flash` | 6 of 12, the rest timed out | 4.1 | 4.7 |

  A thinking model straddles the bound as the 7B local one does, so the default is a lite one.

  The default timeout stays **5**. Raising it is a safety change (a Cat1 page would wait that long
  on a model) and needs a PI call, not a config tweak.
- **Lean-reference prompt**: the finding label, nothing else. Never the report narrative,
  never patient/order identifiers — widening this sends PHI to an external API and needs a
  #30-style review first.
- Only the critical dispatch path composes; the #29 rung and routine results never consult it.
- **The model adds nothing about the patient.** Until 0.13.0 it wrote the whole message, and it
  restated the label "tension pneumothorax" as one "with mediastinal shift and cardiopulmonary
  compromise". Its sentence is now marked as general background, and `_why_refused` refuses one that
  is about the patient or the images, holds a digit or markdown, does not say what the finding can or
  may lead to, or calls it not urgent (the #77 consistency precedent). A refusal pages with the
  deterministic one-liner.
- **The message claims no channel.** No pager is connected (#227) and the chart entry is a switch of
  its own, so the text never says how the physician was told. Until 0.13.0 it said "via pager".
- The truthy set is byte-for-byte the family's (`{1,true,yes}` — !73 item 3). On the **Gemini**
  path `COMMS_LLM_MODEL` must be a plain model token (the 404 line prints it; anything else falls
  back); on the OpenAI-compatible path it is a body field, so names like `qwen2.5:7b` are legal
  and that constraint is deliberately **not** applied.
- Wired: 7 env pass-throughs on the compose `communications` service, all default-empty (off).
- The chart write (#79's ehr-inbox) always carries the deterministic LABEL, never the composed
  prose — the Observation stays minimal-content whatever the composer produced. An escalation
  does the same: the label is kept on the Communication (`http://critcom/finding-label`, #199),
  and the escalated page reads `[ESCALATED] <label>`, not prose written for the first recipient.
- The pages that name the finding show the label too (#241): the ack page, its receipt and
  "My critical results" read `finding_to_show` (`radagent_common.comms_ledger`), which gives the
  label, keeps an escalation's `[ESCALATED] ` mark and falls back to the message only when a
  Communication has no label. The composed prose is in markdown, and a page that printed it as the
  finding showed its headings and asterisks. So a new reader of a Communication takes the finding
  from `finding_to_show`, never from `payload[0]`.

## Versioning: when `AGENT_VERSION` must move (#129)
`AGENT_VERSION` in `handler.py` is stamped on every dispatch, ack check and escalation this agent
returns. It has to move whenever who gets paged, when, or what the ledger records can change for
the same finding. The gated surfaces are `tools.py`, `routing.py` and `specialty-routing.yaml` (#197).
`classifier.py` and `composer.py` change behaviour too and are not gated yet: bump by judgement
when you touch them. Bump the minor
(`0.x.0`) and the card `contracts/cards/communications.json` together (#124).

CI enforces it on merge requests (`scripts/check_agent_version_bumps.py`, the `agent-version-bumps`
job): a diff that touches a gated surface without moving the constant fails the pipeline. A
comment, docstring or test-only edit inside a surface is not a behaviour change; excuse it by
naming this agent in a commit message in the range, `[no-behaviour-change: communications]`. A bare
token excuses nothing, and a token never excuses an agent it does not name.

## Run / test
`cd agents/communications && python -m pytest -q`
Run as a server: `uvicorn server:asgi_app --port 8106`

## Do NOT touch
Other agents, `orchestrator/`, the shared envelope, the A2A factory (`radagent_common/a2a.py`).
