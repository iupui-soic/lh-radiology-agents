# M4 showcase run-book: the step-by-step demo script (#76)

The day-of script. Every step names the exact location (URL, screen, or command) and the
expected on-screen result. Arcs and rationale come from the #76 draft; backend beats were
live-verified in the #72 restart drill, the click path in the #73 browser drill, and the
viewer arc on the built !100 image.

Throughout, `https://demo.example.org` stands for `https://$DEMO_DOMAIN` — the single public
origin the #75 Caddy overlay serves. Nothing else is reachable off-box.

## 0. The location map

| What | Exact location | Auth |
|---|---|---|
| Reading worklist | `https://demo.example.org/reading` | proxy login (`DEMO_PROXY_USER`); the OpenMRS sign-in once the host sets `VIEWER_SIGN_IN=openmrs` (#163) |
| Viewer (reading mode) | `https://demo.example.org/read?...` — reached ONLY by clicking a worklist row | same origin, same login |
| RIS / OpenMRS login | `https://demo.example.org/openmrs/login.htm` | radiologist's own OpenMRS account |
| RIS order page (read-only) | `https://demo.example.org/openmrs/module/radiology/radiologyOrder.form?orderId=<uuid>` — reached via the viewer's **Report this study** action. Shows the order only: despite what this row used to claim, the pre-sign draft is **not** rendered here (verified 2026-08-20), so arc 2's "look, the AI already drafted" beat has to happen on the report form. It carries **no claim button** on this build (#109), and its "View Study" link points at a `localhost:8081` Weasis URL that is dead from any reviewer's browser: ignore it, the viewer is the `/read` route | OpenMRS session |
| RIS report form (claim, author, sign) | `…/radiologyReport.form?orderId=<uuid>` **is the claim**, and since o3 pin `o3-31e7000a` (#120) it is safe on every study: with no report yet it creates the draft and redirects to `?reportId=<n>`; with one already there (the AI pre-sign draft on ~45 of the cohort, or a radiologist's own) it lands on that report instead of the `cannot.create.already.claimed` crash page. Radiology → Reports lists every draft too (interpreter column blank until claimed; a draft has no report date, so the date filter never hides one), and each row's eye icon opens the form. Verify both before the session, see §1.7 | OpenMRS session |
| Patient chart (referring MD) | `https://demo.example.org/openmrs` → find patient → **Overview** tab: the **AI critical result notifications** box at the top lists every notification for the patient, newest first, with an **Acknowledge** link on each one minted under `/openmrs/ack/` (#136). It replaces the Most Recent Observations entry, which linked to the observation edit form, not to the ack page | physician's own OpenMRS account |
| Critical-result ack (phone) | `https://demo.example.org/openmrs/ack/<taskId>?sig=…` — the signed link inside the chart notification. Under `/openmrs` since #126, which is what lets it reuse the physician's session; links minted before that carry `/reading-api/ack/…` and still work, on the Basic path | physician's OpenMRS account (live session, else an HTTP Basic prompt) |
| Sign-off override (phone) | `https://demo.example.org/ingress/signoff/<workflowId>/override` — the link inside the escalation page | `SIGNOFF_OVERRIDE_TOKEN` |
| Jaeger (choreography visual) | presenter laptop: `ssh -L 16686:127.0.0.1:16686 <host account>@<host>` (the account that owns the checkout; there is no `demo` login) → `http://localhost:16686` | SSH only (loopback-bound on the host) |
| Temporal UI (backstage only) | tunnel `8088` the same way → `http://localhost:8088` | SSH only |
| Restage/seeder commands | SSH shell on the demo host, repo root | host account |

## 1. Prerequisites (verify the morning of; details in the #76 comment)

1. Stack up under the overlay:
   `SIGNOFF_OVERRIDE_TOKEN=… A2A_CALLBACK_TOKEN=… INTERNAL_API_TOKEN=… docker compose -f docker-compose.yml -f docker-compose.tls.yml up -d`
   (whatever chain you bring it up with is the chain EVERY later command must repeat, so write it
   down; §6a step 2 derives it back off the running project)
   (plus `--profile otel` for the Jaeger visual). Compose refuses dev-default secrets (`INTERNAL_API_TOKEN` is required by both `orchestrator` and `worklist-api`).
2. #68 cohort loaded (FHIR → DICOM → `link_radiology_studies.py`), referring physicians seeded (!97).
3. Flags on, each with its recorded sign-off: `ORTHANC_PRESIGN_WRITE_ENABLED=1`,
   `EHR_INBOX_WRITE_ENABLED=1`, `PATCH_PRESIGN_IMPRESSION`, `CRITCOM_ACK_HMAC_SECRET` set and
   `CRITCOM_ACK_BASE_URL=https://demo.example.org/openmrs`, LLM keys for impression/comms
   prose (both degrade to deterministic text if unset). `CRITCOM_ACK_HMAC_SECRET` must be the
   SAME value on `communications` (which signs the link) and `worklist-api` (which verifies it);
   both read it, and verification fails closed when it is empty. The base URL must end in
   `/openmrs` (#126): that is the path OpenMRS scopes `JSESSIONID` to, so it is what lets the
   ack reuse the physician's own session instead of prompting for a login and taking whatever
   identity the browser has saved. A `/reading-api` base URL still functions but reintroduces
   that failure; see arc 2 step 6.
3a. LLM hosting decision (#77, recorded 2026-08-11, corrected 2026-08-19 by the PI): the
   impression-prose model is an endpoint chosen by config, and two
   postures are authorized. (a) The Gemini API with Zero Data Retention enabled: the PI confirms
   PhysioNet approval under the responsible-use-of-online-services conditions is on file, so
   this is the posture the demo host runs. (b) A locally hosted open-weights model (Ollama or
   vLLM) on loopback or the compose-internal network, never a public bind. For (a) the code does
   its part: both agents ask Gemini through `radagent_common.gemini`, and every request says
   `store: false`. Without it the Interactions API keeps the request and the answer for 55 days. That
   field is not zero data retention by itself. Google also logs prompts for abuse monitoring on a paid
   project, and only its approval for our project turns that off. The PI confirmed on 2026-12-30 that
   the project of the demo host has it. A key from another project needs the same check first. The
   Logs page of AI Studio should list no request of ours: after 12 test calls on 2026-12-30 it listed
   none, and only the usage count had moved. The drafts on the demo host use `gemini-3.6-flash`
   (`IMPRESSION_LLM_MODEL` in the host's `.env`, PI decision 2026-12-30). Google has deprecated
   `gemini-3.5-flash` and answered requests for it with 3.6, so the newer name is set. Any OTHER cloud
   endpoint stays unauthorized until it has the same review, because the request body carries
   cohort report text and EHR context, which is MIMIC-CXR data under the PhysioNet DUA.
   `llm_draft.py` (!76) enforces the transport half at runtime: plaintext HTTP to a non-loopback
   host is refused, and `IMPRESSION_LLM_ALLOW_INSECURE=1` is sanctioned ONLY for the
   compose-internal hop on a single-box deployment, where the traffic never leaves the docker
   bridge. The model itself stays a config value (`IMPRESSION_LLM_BASE_URL` +
   `IMPRESSION_LLM_MODEL`), so upgrading it is an env change, not a code change; unset keys
   remain a legitimate mode and the deterministic template runs instead. A draft that asserts
   a critical finding the flags do not contain is refused when it was written without a report
   (pre-sign), and kept and logged with the study's workflow id when written from one, unless
   `IMPRESSION_LLM_REJECT_UNFLAGGED_CRITICAL=1` (#141, a PI call: the model may have read a
   finding the keyword scan missed).
4. Accounts: each radiologist has their own OpenMRS user; the referring-physician demo account
   password is known; the ack/override phone is on wifi that can reach the demo origin.
4a. Referring-physician access (#85) is bootstrapped, not hand-built: the
   `referring-role-bootstrap` one-shot (runs on every `up`) fills the module's zero-privilege
   `Radiology: Referring physician` role with the proven read-only set. The `dr.reyes` /
   `dr.okafor` / `dr.novak` logins (password: `MIMIC_REFERRER_PASSWORD`) come from the cohort
   ETL at load time; `BOOTSTRAP_DEMO_REFERRERS=1` makes the bootstrap provision and converge
   them too, but that half needs user-admin-capable creds on the bootstrap service (the host's
   least-privilege service account 403s; see the compose comment). Entry path for these logins
   is a `patientDashboard.form?patientId=<id>` DEEP LINK (the notification link in arc 2 is
   one): the legacy home page 500s for them (upstream errorhandler.jsp serialization bug), while
   the patient dashboard, its Radiology tab included, renders fine. Do not "fix" a referrer
   login by granting admin; re-run the bootstrap instead and check its log line
   (`role 'Radiology: Referring physician': N granted, ...`).
   The same one-shot points the order page's **Open images** link at the `/read` viewer
   (`radiology.imagesViewerUrl`, written only while empty) and, while the viewer asks for the
   shared proxy login, puts a note under it that the viewer asks for its own sign-in
   (`radiology.imagesViewerNote`, #162). It reads caddy's `VIEWER_SIGN_IN`, so the switch to the
   OpenMRS sign-in re-runs it with caddy and the note comes off (`docs/hosted-tls-overlay.md`).
   It writes them with SQL, and a running OpenMRS caches settings: a change shows once no order
   page has been opened for 100 s, or at once after `$COMPOSE restart openmrs` (a restart keeps
   the search index; only a recreate loses it). The bootstrap logs this whenever it changed one.
   On a stack that is already up, the settings only exist once the o3 pin carries #162's module
   change, so after that pin bump re-run the one-shot with
   `$COMPOSE up -d --no-deps --force-recreate referring-role-bootstrap`.
   Both need an o3 image with #162's module change; on an older one the log line says
   `images viewer: address not registered`.
5. OpenMRS seed captured once (`scripts/dump_openmrs_seed.sh`) so recovery never costs the
   16-minute boot.
5a. Radiology-module vendor assets (jQuery, moment, DataTables, TinyMCE, Font Awesome, the
   date-range picker) ship inside the omod since o3 pin `o3-31e7000a` (#115, lh-radiology!98),
   under `moduleResources/radiology/vendor/`, so every RIS page gets them from OpenMRS itself on
   any port and any origin. The two workarounds that covered for earlier builds, an nginx
   `location` plus a fetch stage in the OHIF image and the #75 overlay's Caddy handle over
   `docker/caddy/radiology-vendor`, are retired. `scripts/o3_boot_test.sh` probes the omod's own
   copies before every pin bump, which is the guard against a build that drops them again. If a
   report form dies on "jQuery is not defined", the pin is older than `o3-31e7000a` or the boot
   test was skipped.
5b. `ris-sign-bridge` is up (`docker compose ps ris-sign-bridge`): the module's sign emit is
   broken (ServiceNotFoundException, swallowed), so without the bridge a signed report never
   reaches fhir2/the poller and every read parks at the gate (workaround for #70; real fix o3).
5c. **18 of the 100 cohort narratives are missing their opening section, by decision, not by
   accident (#105 Class A, PI ruling 2026-09-01).** `report_text.FHIR2_CONCLUSION_MAX` is 1024
   because fhir2 rejects a longer `conclusion` outright (a 1058-char PUT returns 422), so the
   ETL seeds those 18 through `clamp_conclusion`, which drops the preamble and keeps the tail.
   Swept live on 2026-09-01: all 18 are over the cap, all 18 byte-match `clamp_conclusion`
   output, and all 18 still carry their IMPRESSION. Nothing is misbehaving.

   The 2026-09-01 ruling was to accept that cut. **The PI overrode it on 2026-11-30 (#168):
   report text over 1024 characters is carried in full.** For a signed report,
   `ris-sign-bridge` first stores the full text as a text Observation with a concept of its own
   (`docs/presign-concept.md`). The save that turns the report `final` points its `result` at
   it. Verification and the post-sign impression read that text. `conclusion` still holds
   the cut text behind its `[TRUNCATED BY ris-sign-bridge ...]` marker. The bridge log names the
   Observation ("and the full text is Observation/..."). If it says "fhir2 refused the full
   text" instead, the sign landed cut: run `presign-concept-bootstrap`, which provisions the
   concept, then restage and sign again. While fhir2 answers 5xx (OpenMRS restarting), the sign
   is not landed cut. The log says "the sign waits for it" and the bridge tries again every
   cycle, for about five minutes.

   The pre-sign draft of a chest film travels the same way, with a third concept: the
   orchestrator stores the whole sectioned draft and `ris-presign-bridge` opens the report form
   with it. When the form of a chest film shows the impression alone, fhir2 refused the text or
   answered 5xx three times, and the orchestrator log says so ("the full pre-sign draft for ...
   was not written"). The remedy is the same: run `presign-concept-bootstrap`, then restage.

   These 18 seeds are not re-seeded yet. If someone opens one and asks where the history went,
   the answer is that the column is capped at 1024 and the seed keeps the end of the report. Do
   not improvise a different answer, and do not treat it as a bug on the day. The remaining 2
   studies that differ from source are simply the ones already signed through the RIS.
5d. **The orchestrator is `healthy`** (`docker compose ps orchestrator`; #148). Its healthcheck
   reads the ingress `/healthz`, which turns 503 once the RIS poller has crashed or stopped
   (#48). With the poller gone a signed report is never picked up and the study waits at the
   sign-off gate, while every other check here still passes. `health: starting` is normal for up
   to two minutes after a boot or deploy. When the poller dies the ingress stops itself and
   the container restarts on its own (#169), so look for that rather than for `unhealthy`:
   `Restarting` in `docker compose ps orchestrator`, or a count that has gone up in
   `docker inspect -f '{{.RestartCount}}' $(docker compose ps -q orchestrator)`. The reason is
   in `docker compose logs orchestrator | grep -A20 "RIS poller"` (`crashed` with a traceback,
   or `exited` when it returned, each followed by `stopping the ingress so the container
   restarts`). One restart that comes back `healthy` needs nothing more: it takes about 2.5s
   from the log line to the ingress answering again (measured on #169), inside the Orthanc
   plugin's ~3.5s webhook retry (#47), so a study that goes stable meanwhile is still
   started. A count that keeps rising, with `Restarting` between, is a restart loop: a config
   error (an unopenable `INGRESS_STORE_PATH`, say) that crashes the poller on every boot, and
   the same grep names it. Fix the config and the next restart comes up healthy. Sign-offs
   made while it was down are not lost: the poll cursor is on the `ingress-store-data`
   volume, so the restarted poller picks them up. `unhealthy` that lasts is now the odd case
   (the ingress stopped answering, or answers 503, and the container did not restart, e.g. a
   shutdown held up by a request that never finishes): read the same grep and recover it with
   `docker compose restart orchestrator`.

6. Smoke: `https://demo.example.org/` → 401 without the proxy login (with `VIEWER_SIGN_IN=openmrs`,
   a page load is sent to the OpenMRS sign-in instead); `/reading` lists the
   cohort after login; one seeded `report_seeder.py finalize` releases a test study end to end.
7. **Check the AI drafts are reachable from the RIS.** Radiology → Reports, status filter
   **DRAFT**: the AI pre-sign drafts are listed with the interpreter column blank (unclaimed),
   and each row's eye icon opens `radiologyReport.form?reportId=<n>`. The `?orderId=` claim URL
   lands on the same draft. Both are the #120 fix, in the o3 image since `o3-31e7000a`. The
   list used to show 0 of 0 because a draft has no report date and the tab's default date range
   (last week) excluded it, not because of the NULL interpreter the issue first blamed. On an
   older pin the list is empty and the claim URL throws, so the ids have to come from the
   database instead, collected BEFORE the session and kept with the arc sheet:

   ```sql
   SELECT rr.report_id, o.accession_number
     FROM radiology_report rr JOIN orders o ON o.order_id = rr.order_id
    WHERE rr.voided = 0 AND rr.report_status = 'DRAFT'
    ORDER BY rr.report_id;
   ```

8. **The OpenMRS session expires.** It timed out inside a single rehearsal on 2026-08-20 and
   bounced the RIS tab to `login.htm` mid-arc. Log in fresh immediately before the session,
   keep the RIS tab active between arcs, and if a click lands on the login page, log back in
   and re-open the study rather than improvising in front of the audience.

## 2. Arc 1 — routine clear CXR (~3 min): the fast path

1. **Restage** (SSH shell, repo root): re-push one normal cohort study (or reset its workflow via
   the seeder). Say out loud: "nothing below is a typed URL; the pipeline drives the screens."
2. **Browser →** `https://demo.example.org/reading`. Expected: the study appears within one
   refresh cycle, tier **ROUTINE**, no AI badge.
3. **Click the row.** Expected: URL changes to `/read?...&hangingProtocolId=lhrad.cxr.two-view`,
   PA + lateral hang side by side automatically, right panel open, findings banner shows no
   COMPLETE finding.
4. **Report this study** (right panel / toolbar). Expected: popup lands on
   `/openmrs/module/radiology/radiologyOrder.form?orderId=<uuid>`, which shows the order.
   **There is no Claim Report button on this build (#109).** Arc 1's study is a normal one with
   no COMPLETE finding, so it has no AI draft and the claim works the documented way: change
   `radiologyOrder` to `radiologyReport` in that URL, keeping the same `orderId`. That creates
   the draft and redirects to `?reportId=<n>`. (Safe on every study since #120: where a draft
   already exists it opens that draft instead.) Author a normal report (FINDINGS + IMPRESSION sections), set
   **Results Interpreter** to yourself, then **Complete**, which is the sign. Expected: the page
   returns with "Report completed" and status **Completed**.
5. **Narrate the silence:** poller joins the final DiagnosticReport within one cycle,
   verification runs post-sign and PASSes, **no page goes out** — the alert-fatigue point.
6. **Jaeger** (`http://localhost:16686` over the tunnel): pick the study's trace, show the
   ingest → triage → worklist → sign → verify choreography as one waterfall.

## 3. Arc 2 — pneumothorax, the full closed loop (~7 min): the centerpiece

1. **Restage** a pneumothorax-positive cohort study whose order carries the J93*/J95.811 reason
   code. Expected on `/reading`: tier **STAT**, at the top.
   **Check this the morning of.** Tier STAT needs the order's reasonCode to reach triage, and
   until the #81 resolver fix is deployed it does not: the module never materialises the nested
   `conceptReferenceTerm` in a custom REST rep, so every reason code was dropped and the whole
   cohort topped out at URGENT/80 (found 2026-08-20; fix verified 10/10 studies then score
   100/STAT). On an unfixed build, say URGENT and move on rather than promising STAT.
   Be aware of what the row does NOT show either way: within a tier the list sorts by study
   date, not by finding, and the AI column is a bare margin multiplier with no pathology name —
   so the biggest badges on screen are effusions (8.1x, 7.8x) while a real pneumothorax can read
   1.2x. Do not invite the audience to spot the sick patient from the worklist.
2. **Before anyone reads**, open the **report form** for the study: Radiology → Reports, status
   **DRAFT**, the row's eye icon (or `radiologyReport.form?orderId=<uuid>`, which lands on the
   existing draft since #120). The pre-sign draft is there, stamped **Created By: AI
   Presign Bridge**, editable by the radiologist. Point at that stamp: the AI drafted before the human
   opened the study, and it can only ever overwrite its own draft.
   It is a whole report (#168): EXAMINATION, INDICATION, TECHNIQUE and COMPARISON from the order,
   the image headers and the chart, then FINDINGS with one line per region, then the IMPRESSION.
   In FINDINGS the pleura line says what screening reported. A region with no screening result
   has a normal sentence in `[[ ]]`, which nothing has checked against the images. Point at those
   too: the draft says which lines are unread. An IMPRESSION that a model wrote is in `[[ ]]` as
   well (#213), because a model can say more than the screening did, such as a size or a severity.
   **Not** the order page — it shows the order only, no draft (verified 2026-08-20).
3. **Worklist row click →** `/read?...`: PA + lateral hang, right panel already open, banner
   reads "Pneumothorax screening signal (not a read): positive at p=…" with zero clicks; show
   the CAD evidence overlay.
4. **Report this study →** the order page; change `radiologyOrder` to `radiologyReport` in
   the URL exactly as in arc 1. This study HAS an AI draft, so the claim URL lands on it (#120)
   rather than creating a second one or throwing: it is the same draft you opened in step 2.
   Under the editor, **Accept** each marked line, or change it in the report first. Then edit the
   impression → set **Results Interpreter** (autocomplete on your own name) → **Complete**, which
   is the sign. **Complete** is refused while a marked line is left. (The **Accept** buttons need
   the o3 image with #168's report form. On an older one, take the brackets off by hand: a signed
   report that still has one fails verification.)
5. **The page goes out.** Chart of the ordering patient (`/openmrs`, logged in as the referring
   physician): the **AI critical result notifications** box at the top of the Overview tab
   (o3 pin `o3-048ef7d6`, lh-radiology!100, #136) lists the entry — finding label + accession +
   ack task, with its date and an **Acknowledge** link — never the narrative. The box lists every
   notification for the patient, newest first. The Most Recent Observations widget no longer
   lists it: `presign-concept-bootstrap` takes the concept off `dashboard.overview.showConcepts`,
   because that widget wrapped the entry in the observation edit link (the #136 login loop).
   OpenMRS holds that setting in memory, so the removal shows only after the next openmrs
   restart. If the old entry still shows further down, the bootstrap or that restart has not
   happened on this host yet: click only the box.
6. **Phone on camera:** tap **Acknowledge** in the box. The link is
   `https://demo.example.org/openmrs/ack/<taskId>?sig=…`; the box only ever links an https URL
   on this host under `/openmrs/ack/`, so an old `/reading-api/ack/` entry is listed with no
   **Acknowledge** link (the box never prints the URL itself). Two taps, by design (!114):
   the link opens a **confirmation page** naming who the acknowledgement will be attributed
   to, and only a button on it attests. Each button is one answer to what has been done so far
   (**Seen, action pending**, **Patient contacted**, **Test or treatment ordered**,
   **Follow-up scheduled**, **Already known, no action needed**, **Other**; #139), recorded on the
   ledger Task's note beside who acknowledged. Every answer closes the clock the same way. Only
   the follow-up check reads the answer (#139 step 2, on only when `FOLLOWUP_CHECK_HOURS` is
   set): it does not run after **Already known, no action needed**. After
   **Seen, action pending** the page says not to count on a reminder and to record the follow-up
   in the chart. Opening the link never acknowledges anything, so a preloading browser, a
   restored tab or a scanner cannot attest on the physician's behalf. A second tap changes
   nothing, and its page says that tap recorded nothing.
   On an o3 image with the module's own acknowledge page (#222), the box opens
   `https://demo.example.org/openmrs/module/radiology/criticalResultAck.htm?task=<taskId>&sig=…`
   instead: the same steps, inside the RIS header and footer. `/openmrs/ack/` links go there too
   once the host sets `RIS_MODULE_PAGES=true` (`docs/hosted-tls-overlay.md`).
   - **Identity comes first, and how depends on the route.** The signature is checked before
     any credential is solicited, so a forged link 403s without ever prompting. Then, if the
     browser sends a live OpenMRS `JSESSIONID`, the page is one click with no login. It only
     sends that cookie when the ack URL rides under the cookie's `/openmrs` path. Since #126
     the ack IS routed there (`/openmrs/ack/*` in the Caddyfile, with
     `CRITCOM_ACK_BASE_URL=https://<host>/openmrs`), so **expect one click from an
     authenticated chart session, with no login prompt.**
   - **If you get a Basic prompt, stop and read the name on the confirmation page.** It means
     the cookie did not arrive (an old `/reading-api/ack/...` link minted before #126, a link
     opened outside the EHR, or an expired session), so identity has fallen back to HTTP
     Basic. Basic credentials come from the BROWSER's store, not from the person holding the
     phone, so a saved login for another clinician is offered silently. That is exactly what
     happened in the 2026-08-23 rehearsal: signed into the RIS as the ordering physician, the
     ack page offered a different physician entirely, one click from recording them as the
     acknowledger and cancelling the on-call escalation. The page names who it will attribute
     to. Read it before tapping.
7. **Close the loop verbally:** the ledger Task is COMPLETED with the acknowledger's identity on
   it, `comms.checkAck` reads COMPLETED, no escalation fires. (Backstage proof if asked:
   Temporal UI over the tunnel, the workflow's `ackStatus`.)

**Where the AI actually ran** (radiologists will ask): not in the viewer. The banner renders a
finding computed server-side by the interpretation-assistant agent — TorchXRayVision's
DenseNet-121, Pneumothorax head, CPU, weights baked into the agent image — the moment the study
was ingested, before anyone opened it. Say the caveats out loud: it is a screening signal, not a
diagnosis; it scores anything handed to it (the registry's study selection is the only guard);
and only a positive screen ever becomes a COMPLETE finding. Full detail: `docs/cad-inference.md`.

## 4. Arc 3 — sloppy dictation and the override (~4 min)

Pick a study with **no** COMPLETE finding for this arc: it then has no AI draft, so the form
opens empty and the sloppy dictation is entirely yours (a draft would already carry an
IMPRESSION section, which is the thing this arc leaves out).

1. **Restage** a cohort study; sign a report in the RIS **without an IMPRESSION section**
   (FINDINGS prose only, no IMPRESSION header).
2. Expected: verification **WARN** on rule `impression-section-present` ("Report has a findings
   section but no impression/conclusion"), the sign-off gate holds the workflow, the tier timer
   arms. Rehearsed live 2026-08-20, exactly as described.
3. **Do NOT wait for the escalation page. It will not arrive during the demo.** The ladder's
   first rung is 240 minutes for ROUTINE and 60 minutes even for STAT
   (`orchestrator/config/escalation-policy.yaml`); the rehearsal watched Temporal arm a 14400s
   timer. Narrate the ladder instead — show the policy on screen if you want, name who each rung
   is for and when — and do not say that the page arrives: no channel is connected yet, so a rung
   reaches nobody and says so (`SKIPPED`, #227). Then go straight to step 4, which needs no page:
   the override URL is deterministic.
4. **Phone on camera:** open
   `https://demo.example.org/ingress/signoff/<workflowId>/override` — the confirm page shows
   the held verdict (status + rule IDs; never report text). Enter name, reason, and the
   override token; **Release the gate** → the "study released" receipt renders, naming who
   released it and when. Narrate: authenticated, audited, who-and-why on the record.
   (If this 405s, the deployed build predates the #122 fix: the form was posting to the
   in-cluster path, which the overlay does not serve. Fixed 2026-08-20.)
5. **Say where it goes next.** Release does not re-verify: the study goes on to a comms dispatch
   with the verdict and the release on the record. A missing IMPRESSION section is about the report
   itself and a radiologist has released it, so the ordering physician gets the report and no
   critical result (`acrCategory None`), and the study archives (#230, Communications Agent 0.11.0).
   Not rehearsed on the host yet. With an older agent the dispatch is `acrCategory Cat2` and the
   study parks on a **~24 hour acknowledgement deadline**, as in the 2026-08-20 rehearsal: arc 3
   then ends at the receipt, so do not stand waiting for ARCHIVED.

## 5. Arc 4 — pre-read EHR value (~2 min, coda)

1. Pick the cohort patient with real MIMIC-IV labs/meds (creatinine, IV heparin).
2. Show the assembled context the agents used (the EHR packet for that study: labs, med flags,
   problems) next to the chart in `/openmrs`.
3. Land the lean-reference principle: only IDs crossed the agent wire; PHI stayed in fhir2.

## 6. Reset between takes / sessions

- **Capture the workflow result BEFORE you restage or terminate anything.** The evaluation
  numbers come from the result payload (`scripts/mimic/showcase_metrics.py`), and terminating a
  run to clean up throws that payload away: the arc 3 rehearsal on 2026-08-20 lost its
  `signoffGate` record exactly that way, so the tally showed zero authenticated overrides on a
  day one was performed. Dump each finished study first:

  ```bash
  docker exec <project>-temporal-1 temporal --address temporal:7233 \
    workflow show -w <workflowId> -r <runId> -o json > run.json
  ```

  then take the `WorkflowExecutionCompleted` result out of it into the session's results
  directory. A run that never completed (still at a gate, or terminated) has no payload at all.
- **Never** `docker compose down` the OpenMRS stack mid-day (documented wedge).
- **`docker compose run` on a one-shot RECREATES its `depends_on` services.** The bootstraps
  (`presign-concept-bootstrap`, `referring-role-bootstrap`) both depend on `openmrs` and
  `mariadb` being healthy, so `docker compose run --rm presign-concept-bootstrap` against a live
  stack restarts the stateful set even when the `-f` chain is correct. Hit live on 2026-08-20:
  the openmrs container was recreated and **the Lucene search index was destroyed**. Every
  name/identifier search in the RIS then returned nothing while the worklist, the viewer, the
  orders and the chart all still worked perfectly, which is what makes it dangerous. Use
  whichever of these fits:

  ```bash
  $COMPOSE run --rm --no-deps presign-concept-bootstrap   # do not touch the dependencies
  ```

  or run the script through a container that is already up (the `ris-sign-bridge` ETL toolbox has
  a python and the compose network). If you DO recreate openmrs, rebuild the index before anyone
  searches: **Administration -> Maintenance -> Search Index -> Rebuild Search Index** (it reports
  "Completed Rebuilding the Search Index" in about a minute), then verify with a real query,
  `patient?q=<subject_id>`, and not by assuming. See also the recreate note further down.
- **`docker compose start <service>` runs the one-shot that service waits for once more:**
  `ca-bundle` for the seven services that trust its bundle in the TLS overlay, and
  `comms-ledger-init` for `comms-ledger`. Both are safe to repeat and exit 0. `restart <service>`
  and `up -d --no-deps <service>` do not run them.
- Restage a study: `python scripts/mimic/report_seeder.py finalize <study_id>` for the
  flip-to-final rehearsal path; delete probe artifacts per the worked examples in the drills.
- **`restage` is what makes a study re-readable, and it must be run before a second RIS sign.**
  The radiology module refuses to create a report when the order already carries a COMPLETED
  one, and its check ignores the voided flag, so a study signed once is otherwise unsignable
  forever (the form returns `cannot.create.already.completed`). `restage` clears that status as
  well as voiding the row, and it also returns the row to the unread worklist (#108). Hit live
  on 2026-08-07 while re-running an arc on an already-signed study.
- **"Sign not received" on the worklist (#159)** means `ris-sign-bridge` refused a RIS sign, so
  the sign is in the RIS and not in the chart, and nothing downstream (verification, the ack,
  ARCHIVED) will happen for it. The row stays in the to-read block, even if it was archived, and
  the bridge log has the full line. The reason says which refusal:
  - *no impression* (`impression_missing`, #105 Class B): the signed body has no IMPRESSION but
    the seeded report does, and the bridge will not trade one for the other. Restage the study
    and have the radiologist sign again with an impression. If they really mean to sign without
    one, set `BRIDGE_ALLOW_IMPRESSION_LOSS=1` on the bridge instead.
  - *final report from a rehearsal* (`stale_final`, #102): a rehearsal `finalize` flipped the seed
    to final before the read. Restage the study and sign again, or set
    `BRIDGE_OVERWRITE_STALE_FINAL=1` to project the sign over the stale final.

  The bridge takes the message off the row once the sign lands or the report is voided (a
  restage voids it). If the worklist-api is down or answers with an error at that moment, the
  bridge tries again every 30 cycles (about five minutes) until it goes through (#192). A
  restage also clears it.
- **A study held on `draft-field-left` (#168)** was signed with a line the AI draft had filled in
  still in its `[[ ]]`, so nobody confirmed that part of the report. Restage it, and have the
  radiologist sign again with each of those lines checked and accepted. The override page would
  release the gate and leave the line in the signed report.
- Full reset (between sessions only): selective `docker volume rm <project>_mariadb-data` +
  seed reload; ledger and ingress volumes untouched.
- **After any `openmrs` container recreate, rebuild the Lucene search index** or every
  name/identifier search in the RIS (find patient, find provider) silently returns nothing,
  and an ETL re-run would duplicate the cohort (the REST q-search rides the same index).
  Live-hit 2026-08-07, and again 2026-08-20 via `docker compose run` (see the warning above).
  **Easiest fix, no SQL and no restart:** as `admin`, **Administration -> Maintenance -> Search
  Index -> Rebuild Search Index**; it answers "Completed Rebuilding the Search Index" in about a
  minute. That is the route used on 2026-08-20. Equivalent fix from the database:
  `DELETE FROM global_property WHERE property='search.indexVersion';`
  then restart the container; core rebuilds the index at boot (~1 min warm) and re-stamps the
  property. Verify: `patient?q=<subject_id>` returns the patient.

## 6a. Deploy window: updating the app services (#98)

The app services run CI-published images (#97), so a deploy is a pull, never a host build --
the drift class behind #83 cannot recur. Only in an announced window, never mid-review:

1. Announce the window; finish or reset any in-flight arc.
2. On the host (repo root). **Derive the `-f` chain, never type it from memory.** Every later
   compose command must carry the SAME chain the stack was started with: a command missing one
   overlay makes Compose see the affected service's config as changed, so it recreates it and
   anything depending on it, which is how the OpenMRS volume wedge happens. The chain is not the
   only way to trigger that recreate: `docker compose run` on a one-shot does it through
   `depends_on` even with the chain right, see §6. This doc used to hardcode a two-file chain
   while the demo host was actually running three (yml + tls + seed), so running it verbatim
   would have recreated mariadb and openmrs mid-deploy. Read the real
   chain off the running project and reuse it:

   ```bash
   docker compose ls        # CONFIG FILES column = the chain, in order
   COMPOSE="docker compose $(docker compose ls --format json \
     | python3 -c 'import sys,json; print(" ".join("-f "+f for f in json.load(sys.stdin)[0]["ConfigFiles"].split(",")))')"
   echo "$COMPOSE"          # eyeball it before it touches anything
   ```

   Before pulling, ensure `INTERNAL_API_TOKEN` is set to a real non-empty value in the host
   `.env` (both `orchestrator` and `worklist-api` require it, and the hosted TLS overlay refuses to
   start them without it).

   Then, with `APP` as the app-service list:

   ```bash
   git pull                                   # compose + configs only; images come from CI
   APP="orchestrator worklist-triage ehr-assistant interpretation-assistant \
        impression-generation report-verification communications worklist-api ohif \
        ris-sign-bridge ris-presign-bridge"
   $COMPOSE pull $APP
   $COMPOSE up -d --no-deps $APP
   ```
   Both bridges are named because both are app services on the pull path; they share one
   published image (`ris-sign-bridge`) and differ only in the command, so a deploy that
   lists one and forgets the other leaves half the RIS bridge on an old build.
   Under the TLS overlay, run the trust bundle's one-shot between the pull and the `up`, so the
   public roots the services trust follow the new image (#189,
   `docs/hosted-tls-overlay.md`). It uses the bridge image, which the pull above fetched.
   The services are the seven whose fhir2 hop is https through Caddy under the overlay:
   `orchestrator`, `ehr-assistant`, `impression-generation`, `report-verification`,
   `communications`, `ris-sign-bridge` and `ris-presign-bridge`. A new fhir2 caller joins this
   list and the overlay in the same change (`scripts/tests/test_tls_overlay_fhir2_hops.py`):

   ```bash
   $COMPOSE up -d --no-deps ca-bundle && $COMPOSE logs ca-bundle | tail -1
   ```
   `--no-deps` is load-bearing: the stateful set (openmrs, mariadb, orthanc and its volume,
   temporal's postgres, the comms ledger) is never touched by a deploy. The one exception is
   the orthanc recreate in step 3, and only when the pull changed its plugin or its config.
3. `ohif` no longer needs a routine restart after a deploy. Since #104 its nginx resolves
   `worklist-api`, `orthanc` and the orchestrator per request through Docker's embedded DNS
   (variable `proxy_pass` + `resolver` in `docker/ohif/default.conf`), so a recreated upstream
   is picked up within seconds. Before #104 a stale pinned IP cost four and a half hours of
   `/reading` 502 (2026-08-06) while every API-level check passed; the browser smoke in step 5
   is the guard that keeps that class of failure visible.

   **A file mounted from the checkout needs a recreate, never a restart.** Several configs
   are single-file bind mounts from the host's checkout. `git pull` writes a changed file as a
   new file, and a running container keeps the one it was started with, so `restart`,
   `nginx -s reload`, `caddy reload` and `caddy validate` all see the OLD file. When the pull
   in step 2 changed one of these, force-recreate the service that mounts it:

   - `docker/ohif/default.conf` or `docker/ohif/app-config.js`: `ohif`. Step 2 already
     recreated it if its image changed.
   - `docker/caddy/Caddyfile`: `caddy`.
   - `integrations/orthanc-plugin/orthanc_stable_study.py` or `docker/orthanc/orthanc.json`:
     `orthanc`.

   ```bash
   git diff --name-only ORIG_HEAD HEAD       # what the pull changed
   $COMPOSE up -d --no-deps --force-recreate <service>
   $COMPOSE exec -T <service> cat <path in the container> | cmp - <file in the checkout> && echo same
   ```

   Recreating `orthanc` is safe because its image is pinned by digest and its data lives in
   the `orthanc-db` volume, which the recreate keeps. On 2026-11-30 (main `08930d20`, the
   webhook retry from #47) it answered again after about 4 seconds with identical patient,
   study, series and instance counts. Viewer image loads fail for those seconds, so do it
   inside the window.
4. Pin what reviewers see: `APP_IMAGE_TAG=vX.Y.Z` (or a short SHA for an urgent fix) in the
   host env steers which published tag the pull fetches; unset means `main`. Pulls are
   anonymous -- the project registry is public, the host needs no token.
5. Smoke: `$COMPOSE ps orchestrator` shows `healthy` (§1.5d), then §1.6 (proxy 401,
   `/reading` lists the cohort, one seeder `finalize` releases a study end to end), then §2's
   arc 1 once, quickly. **Load `/reading` in a browser** -- an API
   check is not a substitute, see step 3.

   **Confirm the browser is running the build you just deployed**, not a cached one. Since #111
   the entry point is served `Cache-Control: no-cache`, so an ordinary reload is enough; this
   check is what tells you it worked. In the browser console on `/reading`:

   ```js
   [...document.querySelectorAll('script[src]')].map(s => s.src.split('/').pop())
   ```

   and compare the `app.bundle.<hash>.js` it names against the host's:

   ```bash
   $COMPOSE exec -T ohif \
     grep -oE 'app.bundle.[a-f0-9]+.js' /usr/share/nginx/html/index.html
   ```

   The two must match. If they do not, the browser is on a stale `index.html`: hard-reload
   once and re-check. Twice on 2026-08-07 (pre-#111) a correct deploy showed the OLD UI this
   way while every server-side check passed, which is how the whole class of problem hides.
6. Log the deploy (date, tag, operator) in the demo diary next to the rehearsal notes.

**Bumping the o3 image pin is a different animal from an app deploy.** It recreates `openmrs`,
so the RIS is down for the whole boot and the app services above ride out an unavailable fhir2
(the orchestrator's poller logs `sign-off detection is stalled` and recovers on its own). Budget
**about 4 minutes** on a pin at or after `o3-010548c5`, measured 195s to `session` 200 on the
demo host. Older pins cost ~25 minutes, because the reference demo-data generator ran on every
boot and built 50 demo patients before the server would answer (#101); if a recreate is still
taking twenty minutes, the pin predates that fix. `docker compose ... pull openmrs` first so the
image is local and the outage is just the boot, and take a DB dump before the recreate
(`scripts/dump_openmrs_seed.sh ~/backups/openmrs-predeploy-<date>.sql.gz`).

**Start from a green `boot-smoke` on the o3 commit the pin points at.** Every push to
lh-radiology's `o3` branch runs `boot-smoke` after `docker-build` (lh-radiology#88). It boots the
exact digest `docker-build` just pushed against an empty scratch MariaDB on lh-runner, waits for
`session` 200 (about 16 minutes, nearly all of it the empty-schema boot), and fails on the same
things the host test below prints: a `cancelling refresh` or `Context.shutdown` line, a core jar
it cannot read, or a missing REST, fhir2, radiology or vendor-asset handler. It is proven against
the failure it exists for: on 2026-09-10 a deliberate build on the drifted `4ca4a5ee` base
(lh-radiology `7ca6e6b`, reverted in `870e043`) failed it 102 seconds into the boot on
`cancelling refresh`, with `Context.shutdown` x8 and core 2.8.10-SNAPSHOT. Check it before
editing the pin in `docker-compose.yml`, from any machine, with no token:

```bash
SHA=<short-sha>                                  # the o3-<short-sha> tag you are about to pin
API=https://gitlab.com/api/v4/projects/2690513   # lh-radiology
P=$(curl -s "$API/repository/commits/$SHA" | python3 -c 'import sys,json; print(json.load(sys.stdin)["last_pipeline"]["id"])')
curl -s "$API/pipelines/$P/jobs" | python3 -c 'import sys,json; [print(j["name"], j["status"]) for j in json.load(sys.stdin)]'
```

The gate is a `boot-smoke success` line. A failed job, or no `boot-smoke` line at all, means no
pin bump. No commit before lh-radiology `7b05e8b` has a passing `boot-smoke`, so `o3-31e7000a`
was cleared by the host test alone; `o3-048ef7d6` (lh-radiology!100, pipeline 2968413834) is the
first pin that went through this gate. If the job ever fails on time alone while its
log shows a boot still making progress, that is contention on the shared runner, not drift: raise
`BOOT_TIMEOUT` in lh-radiology's `.gitlab-ci.yml` rather than distrusting the image. `boot-smoke`
does not replace the host test below. An empty database proves the image starts; the host test
proves it starts on the demo's own rows and rebuilds the Lucene index.

**Boot-test the exact tag before the recreate.** Added after 2026-09-03, when `o3-074c9b8d`
(built on a base tag that had moved on Docker Hub) deployed as a bare core: Tomcat answered
`/openmrs/` 200 while REST, fhir2 and the radiology module had no handlers, and the host was
rolled back after 13 minutes. `docker-build` and the unit tests were green; nothing had booted
the image. On the host, after the dump above:

```bash
scripts/o3_boot_test.sh registry.gitlab.com/librehealth/radiology/lh-radiology/o3:o3-<sha> \
    ~/backups/openmrs-predeploy-<date>.sql.gz
```

It starts a scratch MariaDB from the live `mariadb` image on its own network, loads the dump,
removes `search.indexVersion` so the Lucene rebuild runs too, boots the tag with the live
container's `OMRS_*` environment pointed at the scratch database, and waits for `session` 200
(about 3 minutes). It then prints the four things that matter: `cancelling refresh` and
`Context.shutdown` counts (any non-zero means startup aborted, whatever `/openmrs/` says), the
core jar version, and the handler probes (`ws/rest/v1/session`, `ws/fhir2/R4/metadata`,
`module/radiology/radiologyReport.form`, and the vendor assets under
`moduleResources/radiology/vendor/`). The `appointments` module logs one liquibase failure on
every pin so far and is tolerated by core 2.8.7; anything else in the module-error line is new.
Remove the scratch pair afterwards (`docker rm -f o3test o3test-db; docker network rm o3test-net`).

**After a pin bump, put the new tag in the registry's keep pattern.** lh-radiology's container
registry has a cleanup rule since 2026-12-12. Once a week it deletes `o3-*` and `<branch>-<sha>`
tags that are older than 90 days and not among the ten newest. The keep pattern names the tags
that stay whatever their age: `o3`, the tag main pins, the pin before it (the rollback), and each
tag a release pins (`o3-31e7000a` for v0.4.0, `o3-048ef7d6` for v0.4.1). A pinned tag that is
not in the pattern is safe for 90 days and can be deleted after that, and then no host can pull
it. Edit it under lh-radiology's Settings, Packages and registries, "Edit cleanup rules", in
"Keep tags matching": add the new tag, and drop a tag only when no release and no host uses it.
The rule does not touch the `toolkit` images or a tag that is only a branch name.

**A one-shot run from a piped script needs its stdin closed.** `docker compose run` reads
stdin, so in a script sent through `ssh host 'bash -s'` it swallows the rest of the script and
the lines after it never run. Add `</dev/null` to the `run` line (and to `exec -T`), or run the
steps that follow it as a second script.

## 7. Recording plan

One continuous 1920×1080 capture per arc, browser only, no dev tools; the phone on camera for
the ack tap (arc 2) and the override (arc 3). Film order: arc 1 condensed (30 s), arc 2 full,
arc 3, arc 4 as coda — ~12 min raw, cut to ~6 for the public version. Two seeder-driven dry
runs first, record the third.
