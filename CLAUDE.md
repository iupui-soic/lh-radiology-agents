# CLAUDE.md — repo guide for Claude Code

You are working in the **LibreHealth Radiology multi-agent system** monorepo. Read this
file, then the `CLAUDE.md` in the directory you're touching. Diagrams are in
**`ARCHITECTURE.md`**; the authoritative contracts are in **`/contracts`**. The **backlog
(what's left to build) lives in GitLab issues**, grouped by the `M0–M3` milestones — not in
a doc in this repo.

## Golden rules (do not break these)
1. **Contract-first.** `/contracts/*.schema.json` and `/contracts/cards/*.json` are the
   source of truth. Change a payload shape and the schema in the **same change**. CI
   (`scripts/validate_contracts.py`) enforces it.
2. **Lean-reference, never PHI in messages.** A2A messages carry IDs + correlation only.
   Fetch clinical data from `fhir2` (`radagent_common.fhir_client`) and imaging metadata from
   Orthanc (`radagent_common.orthanc_client`). Derived results flow via the orchestrator's
   `WorkflowState` (pass-forward), not by re-fetching from source.
3. **Scope discipline.** Edit only the directory you own (see Ownership below). The
   orchestrator and the shared envelope are lead-reviewed.
4. **Handlers are pure.** An agent handler is `async def handle(skill_id, payload) -> dict`.
   It imports `radagent_common` and its own siblings — **never `a2a.*`** (all A2A plumbing is
   isolated in `radagent_common/a2a.py`). This keeps handler tests fast and SDK-agnostic.
5. **Determinism in workflows.** `orchestrator/workflow.py` has no I/O, no wall-clock, no
   randomness. All side effects go in `orchestrator/activities.py`.
6. **The RIS follows OpenMRS.** Anything a RIS user sees is built the OpenMRS way wherever one
   exists. This covers the sibling `lh-radiology` module (its `o3` branch) and every page of this
   repo that opens from the RIS (the acknowledge page and the inbox, which the Worklist API serves
   under `/openmrs`).
   - **Look first for what OpenMRS already has:** a built-in page, an extension point (the user
     bar, the gutter, "My Profile", the patient dashboard, the admin list), a portlet, a module
     filter, a privilege, a global property or a user property. Add to an existing page before
     adding a page.
   - **A page keeps the OpenMRS header and footer,** so the user can always get back to the RIS.
     It uses the user's own OpenMRS session and the module's message files.
   - **When the OpenMRS way does not fit, ask the developer for advice before building anything
     separate.** Say what OpenMRS offers, why it falls short, and what you propose in its place.
     Do not build the separate page or mechanism first and explain it afterwards.

   The acknowledge page and the inbox predate this rule and are bare pages with no header or
   footer. Do not copy that pattern.

## House stack
Python 3.11 · FastAPI · **a2a-sdk** (official, 1.0 — pinned in `pyproject.toml`) ·
**Temporal** (`temporalio`) · pydantic v2 · jsonschema · pyyaml.

## Repo map
```
contracts/        SOURCE OF TRUTH: studycontext + per-skill schemas + events + agent cards
libs/radagent-common/   shared lib: StudyContext, A2A factory, fhir2/orthanc clients, validation
orchestrator/     Temporal workflow (state machine) + activities + ingress (Orthanc rx, RIS poller)
agents/<name>/    one A2A agent each — standalone root (hyphenated dir, NOT a package)
integrations/     orthanc-plugin · worklist-api · ohif-extension (M2)
mocks/            walking skeleton + mock agent + synthetic fixtures
scripts/          validate_contracts.py (CI gate)
```

## Glossary
- **A2A** — agent-to-agent protocol; each agent serves a card at `/.well-known/...` and typed
  JSON skills. The orchestrator is the A2A client.
- **StudyContext** — the canonical lean envelope passed to every skill (IDs + correlation, no
  PHI). Schema: `contracts/studycontext.schema.json`.
- **DICOM MWL** — acquisition-side modality worklist (scanners). **Not** what we build.
- **Reading worklist** — the radiologist's list of studies to read; served by the **Worklist API**.
- **RIS** — the LH-Radiology reporting UI where the radiologist authors & signs.
- **fhir2** — OpenMRS FHIR R4 module; our EHR data API, used read-mostly.
- **Human-gated state** — a workflow state that blocks on a radiologist action (read, sign-off);
  Temporal durable timers + signals handle the wait.

## Ownership
| Owner | Workstream |
|-------|------------|
| **Pranathi** (lead) | contracts + shared libs; orchestrator + Temporal workflows; ingress (Orthanc rx + RIS poller); Report Verification engine; mock harness |
| **Parvati** (senior) | Worklist Triage; EHR Assistant; Orthanc plugin; Worklist API; OHIF viewer integration (worklist route, deep link, findings publish); o3 pre-sign concept provisioning; DICOM SC evidence writeback |
| **Neeraj** (junior) | Interpretation Assistant (registry + classifier); Impression Generation; mocks & fixtures |
| **Viraj** (junior) | the `intro` issue backlog: walking skeleton + fixtures, contributor docs & GitLab templates, small hardening tasks across agents |
| **Saptarshi** (PI) | Verification rules/config (YAML); cross-MR review; contract & schema sign-off; EMBED mammography mapping spike; M4 showcase stack (MIMIC ETL, ris-sign-bridge, TLS overlay, run-book) |

**Ask before work.** An issue with an assignee or an `owner::` label is taken. Any other issue
needs a yes from the lead or the PI on the issue before work starts. Until 3 of their MRs are
merged, a contributor keeps at most 2 open (see "Finding work" in `CONTRIBUTING.md`).

## Locked decisions (do not relitigate without lead sign-off)
- 5 agents in scope; the Communications Agent already exists (A2A + FastAPI) and is conformed
  to the `comms.dispatch` contract.
- Report **authored & signed in LH-Radiology RIS**; sign-off detected via fhir2 polling
  `DiagnosticReport?status=final&_lastUpdated=gt{cursor}` (M2: Atomfeed real-time upgrade).
- **Temporal** is the orchestration engine; one workflow instance per study.
- **AI models stubbed** in v1 behind the Interpretation tool registry (real tools M3).
- **Lean-reference + pass-forward** payloads (see Golden rule 2).
- **Radiologist assignment is owned by LH-Radiology** (specialty + case importance + call
  times); the Worklist API reads it read-only and never writes it.
- Worklist priority source of truth = orchestrator state; **no DICOM tag mutation**.
- Verification runs **post-sign** as a read-only safety-net. **Pre-sign impression assist is
  enabled (#26; PI + lead sign-off 2026-07-12):** the orchestrator may run `impression.generate`
  before the read and offer the result into the RIS as a `preliminary` DiagnosticReport. This is
  the **one authorized fhir2 write path**; fhir2 stays read-mostly otherwise. It carries three
  hard conditions: the write is **best-effort and advisory** (a failure never strands the read);
  it is **gated on at least one `COMPLETE` finding**, so it stays inert while the Interpretation
  tools are stubbed (never write a constant fallback impression into a chart); and the draft is
  **authorship-stamped** so it only ever updates its own draft, never a radiologist's. Contracts
  stay timing-agnostic, so the M2 pre-sign turn-on needs no contract change.
  **The draft may be a whole sectioned report (#168; lead sign-off 2026-12-02, PI 2026-12-04 and
  2026-12-08).** Its full text is one more resource on that same write path, not a second path: a
  text Observation with a concept of its own, referenced from the draft's `result`. The three
  conditions hold for it too. The orchestrator touches only an Observation that carries that concept
  and belongs to its own draft.

## Run / verify
```bash
pip install -e libs/radagent-common pytest pytest-asyncio   # one-time
python scripts/validate_contracts.py                        # contracts hold together?
python mocks/run_walking_skeleton.py                        # whole pipeline in-process, validated
cd agents/worklist-triage && python -m pytest -q            # an agent's tests (run from its dir)
cd agents/worklist-triage && uvicorn server:asgi_app --port 8101   # run an agent as A2A server
python -m orchestrator.worker                               # orchestrator (needs Temporal up)
uvicorn orchestrator.ingress:app --port 8090
```

## Status
**M4 complete (v0.4.0, released 2026-09-11; v0.4.1 maintenance release 2026-10-21); milestones M0-M4 closed.** M0 froze the contracts and
harness; M1 shipped the walking skeleton (agents on Temporal, Orthanc->start, RIS polling->report
pipeline); M2 (v0.2.0) shipped the Worklist API + OHIF data source, tier-dependent sign-off
escalation, A2A push-notifications, pre-sign impression assist, the verification rule library with
report-body parsing, and opt-in OpenTelemetry tracing. M3 (v0.3.0) hardened interpretation-registry
selection (real protocol aliases, ICD-10 family prefixes, bone-adjacency exclusions) and the fhir2
write path: the dedicated pre-sign draft concept (#55) is provisioned into o3 at stack startup by
`docker/openmrs/bootstrap_presign_concept.py`, and the plaintext-write transport guard is merged
(!57). **M4 (v0.4.0) shipped the MIMIC-CXR radiologist showcase:** a hosted demo where radiologists
and referring physicians work a ~100-study MIMIC-CXR cohort through the full pipeline. It covers
the cohort ETL (#68); four real CAD heads behind the pluggable `_PIXEL_TOOL_SPECS` table
(`pneumothorax-detect` #71, `effusion-detect`, `consolidation-detect`, `edema-detect`; every other
model stays stubbed behind the Interpretation tool registry); LLM-authored impression prose with
the deterministic template as fallback (#77); the Communications agent as a compose service (#69)
with referring-physician delivery and an identity-bound acknowledgement (#79, #85, #126, #127,
#128, #130); TLS and least-privilege hosting (#75); and CI-published images with pull-based host
deploys (#97, #98). A real RIS sign reaches the pipeline through `ris-sign-bridge` (d210810),
because the o3 module's own emit still fails (#82); that emit carries `basedOn` since lh-radiology
`2e107c00`, ready for the repair. OpenMRS ran `o3-048ef7d6` (lh-radiology!100: the Overview-tab
critical-results box with a real ack link, #136) on a digest-pinned base, and a pin bump waits for
a green `boot-smoke` on the o3 commit behind the tag (lh-radiology#88, run-book 6a). v0.4.1 pins
that image, takes the notification concept off the legacy overview widget (#136, !204) and retires
the Caddy and OHIF vendor-asset workarounds (!206). Since 2026-12-12 the pin is `o3-9288e36e`
(lh-radiology!101 to !105, !107 to !109 and follow-ups: a referring physician gets the signed
report, an images link and a critical-results count, a draft opens only for users who may edit
reports, RIS pages show afternoon times correctly on JDK 21, an order "On scheduled date" saves on
JDK 21, the chart's critical-results box shows which results are acknowledged (#156), and the
report form accepts each line of an AI draft on its own (#168); the demo host ran it from the
same day, after the host boot test). Since 2026-12-17 the pin is `o3-6e903a45` (lh-radiology!110,
#204: the home banner and the header count say a missed result was not acknowledged in time).
Since 2026-12-23 the pin is `o3-49597ddc` (#221: My Profile has a GPU model account section, where
a user saves the address and the key of their own Modal Server and can test them; the OpenMRS
server makes no call until an administrator lists allowed hosts).
Since 2026-12-26 the pin is `o3-cac4bec7` (lh-radiology!112 to !118, for #164, #227 and #223: the
report form marks an AI draft and fills in the signed-in user as Results Interpreter, a completed
report cannot be completed again, a radiologist sees how many reports they signed are on hold, and
the module can save drafts and signed reports in fhir2 itself, with both settings off as shipped;
with the draft setting on, the form shows before Complete what would put the report on hold). The
demo host runs it since the same day, after the host boot test, with `radiology.draftReportsToFhir2`
on and `radiology.signedReportsToFhir2` off, because `ris-sign-bridge` runs there.
Since 2026-12-27 the pin is `o3-1ba00818` (lh-radiology!119, for #222: "Acknowledge critical result"
and "My critical results" are pages of the module, inside the OpenMRS header and footer. They ask
the Worklist API for what to show, and the Worklist API keeps every check. With
`RIS_MODULE_PAGES=true` the Worklist API sends a browser that opens an older link on to them). The
demo host ran it from the same day, after the host boot test, with `RIS_MODULE_PAGES=true`.
Since 2026-12-30 the pin is `o3-0194f1d8` (lh-radiology!120, for #245: after the browser's Back
button the chart's critical-results box, the counts in the user bar and the home page banners ask
again, so a result that was just acknowledged no longer reads "Awaiting acknowledgement"). The demo
host runs it since the same day, after the host boot test. The change was tried before and after in
Chrome 159 on a scratch stack with made-up patients. On the host it was tried the same day as a
referring physician: after an acknowledgement and Back, the chart's box, its banner and the count in
the user bar were right. The study was ARCHIVED and is restaged.
From 2026-12-19 to 2026-12-23 the demo host's app services ran main `2529045b` (worklist-triage 0.4.0,
ehr-assistant 0.4.0, interpretation-assistant 0.9.0, impression-generation 0.13.0,
report-verification 0.11.0, communications 0.6.0), checked there by the handler probes and the
public smoke (deploy log on #182). On that build seven services reach fhir2 over https under the TLS
overlay and trust a bundle that the `ca-bundle` one-shot writes before the app services start
(#189), the notification composer's default model is one the provider serves inside the 5 second
limit (#215), the laterality rule reads only the sides a report asserts (#181), and an
acknowledgement wakes the workflow at once (#182). A critical result ran end to end there on
2026-12-19: a STAT study went from the seeded finalize to a Cat1 dispatch in 8 seconds with
verification PASS, it was acknowledged in a browser from the referring physician's account with a
disposition, and the study was ARCHIVED within a second of that. It is restaged and parked unread
again. The chart's critical-results box with the acknowledgement and its disposition (#156) and the
report form's Accept button per line of a sectioned draft (#168) were both seen in a browser on the
host on 2026-12-19. No study has been signed by hand in the RIS on that build: every finalize there
was seeded. From 2026-12-23 to 2026-12-26 the app services ran main `b1abd0d9` (impression-generation
0.14.0 and report-verification 0.12.0, the other versions unchanged). From 2026-12-26 to 2026-12-27
they ran main `30b05c14` (impression-generation 0.22.0, report-verification 0.17.0 and
communications 0.9.0, the other versions unchanged), checked there by a replay of all 740 recorded
workflow histories on the new workflow code, by the read-only smoke, and by a look in a browser as a
radiologist the same day: on an AI draft the report form shows the AI banner, the signed-in user as
Results Interpreter and the check before Complete. Nine studies were signed by hand in the RIS on
that build on 2026-12-27 and restaged afterwards. From 2026-12-27 to 2026-12-28 they ran main
`60d8435c` (impression-generation 0.23.0, report-verification 0.18.0 and communications 0.10.0, the
other versions unchanged), checked there by a replay of all 749 recorded workflow histories, by the
read-only smoke, and in a browser as a referring physician the same day (#222, #241): a critical
result was opened from the chart's critical-results box and acknowledged with one click on the
module's acknowledge page, the page, its receipt and "My critical results" showed the finding's
label with no markup, and the study was ARCHIVED a second later and is restaged. That result came
from a seeded finalize. Verification held it on `critical-comm-required`, as it now holds a seeded
report that names a critical finding and does not say it was communicated, and it went out after
the hold was released. No record says the check's answer after a Save Draft was seen on the host.
From 2026-12-28 to 2026-12-29 they ran main `76e05a0e` (communications 0.11.0, the other versions
unchanged), checked there by a replay of all 750 recorded workflow histories and by the read-only
smoke. On that build the orchestrator tries a failed `comms.dispatch` again at most 10 seconds later
(#232, !337). A verification warning about the report itself (a missing section, a draft line left
in) goes to the ordering physician as a routine result once a radiologist has released the hold, and
as Category 2 when nobody answered it (#230, !332). Both were checked in the running containers. No
hold was released on that build, and the outage of #232 was not measured again.
From 2026-12-29 to 2026-12-30 they ran main `676d683e` (interpretation-assistant 0.10.0,
impression-generation 0.30.0 and report-verification 0.27.0, the other versions unchanged), checked
there by a replay of all 750 recorded workflow histories, by the read-only smoke and by a seeded
finalize of one routine study, which was ARCHIVED in about 30 seconds with no verification issue and
is restaged. On that build exam names such as `US GB` and `CT KUB` get the tools of their region
(#240, !339). A finding that a report says is gone ("is no longer seen", "interval resolution of")
raises no critical flag, but only when every word of the clause is a known one and the sentence ends
with it (#78, !342). The follow-up check, which is still off, no longer counts a visit that only
ended or a cancelled order (#139, !340). On the 100 narratives of the cohort the new reading changes
no flag. No critical study was finalized and no hold has been released on that build, so arc 3 of the
run-book, which now ends in ARCHIVED, was not rehearsed there, and nothing was looked at in a browser.
On 2026-12-30 they ran main `41a0fecb` for about 25 minutes (interpretation-assistant 0.11.0,
impression-generation 0.33.0, report-verification 0.29.0 and communications 0.12.0, the other
versions unchanged). From that build on every Gemini call goes to the Interactions API with
`store: false` (!349). The PI saw no log of the test calls in AI Studio, only the usage count, and
confirmed zero data retention for that Google project. The drafts there use `gemini-3.6-flash`. The
scanner changes of !348 (#78, #145) and its exam names (#240) run there too. On the 100 reports of
the cohort those scanner changes move no critical flag and no verification result.
Since 2026-12-30 the app services run main `c392fc47` (communications 0.14.0, the other versions
unchanged), checked there by a replay of all 751 recorded workflow histories, by the read-only smoke,
by six made-up findings through the running composer and by a seeded finalize of one routine study,
which was ARCHIVED in about 33 seconds with no verification issue and is restaged. On that build our
code writes the critical-result message: the finding is the label word for word, and the text claims
no pager. The model adds one sentence, marked as general background, and it is refused when it speaks
of the patient (!350). No critical study was finalized and no hold has been released on that build,
so arc 3 of the run-book is not rehearsed there, and nothing was looked at in a browser.
The whole loop is proven live on the demo host and rehearsed (#76): CAD to pre-sign draft to a real
RIS sign to verification to ARCHIVED, then restaged.
**M5 (current) is the EMBED mammography flagship** (#31; mapping in
`docs/embed-mammography-mapping.md`), with real CAD tools beyond the four chest heads (#27).
Search `TODO(M3)` for open code markers; the full plan is the GitLab issue backlog.
