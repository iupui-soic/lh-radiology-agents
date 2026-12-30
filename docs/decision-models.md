# Decision models (#142)

A decision model does not write text. It is given a case and a fixed table of options and returns
a probability for every option in one forward pass. Several steps in this pipeline are
choose-among-options problems, and the spikes #143 to #146 each try one. This page records what the
models are, whether we may send them our data, how the shared client in
`libs/radagent-common/radagent_common/decision_client.py` talks to them, and how to try one offline
against the code we have.

Facts below were checked on 2026-11-26 against the vendors' own pages (sources at the end).
Benchmark numbers are vendor- or lab-reported, not ours.

## The models

| | Mammoth-1 ("Mammoth 27B") | Microsoft-Decision-1.1 | MANTA-27B |
|---|---|---|---|
| Maker | Base Labs (Baseten) | Microsoft | Gevaert Lab, Stanford |
| Status | released October 2026 | GA in Microsoft Foundry; Decision-1 was the earlier public preview (from 2026-10-09) | on Hugging Face, November 2026 |
| Base model | Qwen3.5-27B | Gemma 4 26B A4B (Decision-1: Qwen3.5-9B) | Qwen3.8-27B, vision-language |
| Weights | open, `baselabs/mammoth-1` | not published; Foundry only | open, `gevaertlab/MANTA-27B` |
| Licence | MIT for Baseten's changes, Apache 2.0 base | Foundry terms | Apache 2.0, Apache 2.0 base |
| Context | 16,384 tokens; longer requests are refused | 32,768 tokens (stated for Decision-1) | up to 4,096 prompt tokens; longer cases are cut and flagged |
| Self-hosting | one CUDA GPU and Baseten's pinned runtime; memory measured below | not possible | about 60 GB of GPU memory |
| Medical status | no medical claims | not designed as "the sole automated decision-maker in consequential decisions about people" | "a research model, not a medical device" |

Limits worth knowing: Microsoft notes that "scores can change based on how you phrase or order
questions and options", and its Decision-1 judge "isn't deterministic" (about 2 in 100 verdicts
changed on a rerun). Community 4-bit quantizations of Mammoth-1 are reported to move probabilities by
up to about 0.05.

## One request shape

All three take the same request; Baseten and Microsoft both name the endpoint `systemone`:

```json
{"model": "<model id or Foundry deployment name>",
 "state": "<the case, text or JSON>",
 "questions": {"decision": {"type": "choice",
                            "instructions": "<the question>",
                            "criteria": {"<option id>": "<one-line purpose>"}}}}
```

The other question types are `noul` (yes or no) and `score` (an ordered scale). The answer is
`answers.<question name>`, with the chosen option and a probability per option. The client reads
`answers.decision.probabilities` and returns None for any other shape. Elephant-1 and Mammoth-1 answer
that way on Baseten's own runtime (checked 2026-12-02, see "Running one ourselves"). Baseten's hosted
endpoint and Microsoft's have not been called, so check each with one made-up case before relying on it.

| Vendor | Endpoint | Key header (`*_DECISION_AUTH_SCHEME`) |
|---|---|---|
| Baseten (Mammoth-1) | `https://inference.baseten.co/v1/systemone`, model `decision-models/baseten-mammoth-27b-latest` | `Authorization: Api-Key <key>` (`baseten`) |
| Microsoft Foundry | `<foundry resource endpoint>/providers/microsoft/v1/systemone`, model = your deployment name | `api-key: <key>` (`azure`), or a bearer token |
| MANTA-27B | none: a local Python package (`Manta.from_pretrained(...).predict(...)`) | n/a |

## Hosting: what may receive our data

Run-book 3a authorizes exactly two postures for cohort text: the Gemini API with zero data retention
(PhysioNet approval on file), and a local open-weights model on loopback or the compose network.
"Any OTHER cloud endpoint stays unauthorized until it has the same review."

**Where the GPU is (PI decision, 2026-12-23, #221).** The project runs no GPU server. A model that
needs a GPU runs on Modal, in each person's own Modal account and with that person's own key, and only
when that person asks for it. The steps that run when a study arrives keep their CPU tools and their
deterministic paths. "Running one on Modal" below says how. The decision does not change what may
receive cohort data.

- **Cohort data (MIMIC): no-go today.**
  - Local: Elephant-1, Mammoth-1 and MANTA-27B are open weights and would qualify, on a machine that may
    hold the cohort and has a large enough GPU (the first two are measured below; MANTA's card says about
    60 GB). Such a machine would make this a go with no new review. The project runs no such machine.
  - Modal: unauthorized. It has not had the review, and the data would go to an account the project does
    not control. Its pages say that a Modal Server stores no request or response, that the independent
    audit named on its zero-data-retention page covers its Model APIs, and that HIPAA is offered on the
    Enterprise plan, with user code and Images out of its scope. The decision is the PI's, and it is an
    open point on #221.
  - Baseten documents "zero data retention for model inputs and outputs on synchronous inference",
    no training on customer content, and HIPAA support with a BAA. That makes it a candidate for the
    same review Gemini had. Until the PI completes it, it is unauthorized.
  - Microsoft: the pages we read do not state data retention, abuse monitoring or BAA coverage for
    the Decision models. Unauthorized until Microsoft's terms say otherwise. `DataZoneStandard`
    deployments keep processing within one data zone.
- **Data with no patient content** (made-up test cases, a public list of exam names): any of the
  three may be used, and so may a model that a person runs in their own Modal account.

## Running one ourselves

Elephant-1 (`baselabs/elephant-1`, 9B) is Mammoth-1's smaller sibling, with the same licence, request and
runtime. Both were run on 2026-12-02 on one 48 GB NVIDIA card, with the made-up exam names below:

| | Elephant-1 | Mammoth-1 |
|---|---|---|
| Download | 18.8 GB | 54.7 GB |
| GPU memory in use | 21 GiB | 44 GiB, with 48 of its 64 layers on the card and the rest in main memory; it does not fit whole |
| One answer | 0.13 s | 1.4 s, split that way |

Asked everything a second time, both gave the same probabilities.

The model card's `setup.sh` installs the runtime (OneJev's `qev`, pinned, with Baseten's patch). Serve the
downloaded folder to this machine only, then use `http://127.0.0.1:8000/v1/systemone`:

```python
import uvicorn
from qev.engine import DecisionEngine
from qev.server import create_app

engine = DecisionEngine("elephant-1", device="cuda:0")
uvicorn.run(create_app(engine, model_name="baselabs/elephant-1"), host="127.0.0.1", port=8000)
```

Do not use the runtime's own `qev serve` for this. It listens on every network interface unless told
otherwise, and for these two models it starts its image engine, not the one their model cards use.

Since 2026-12-23 the project runs no GPU server for this (#221): see the next section.

## Running one on Modal

Since 2026-12-23 this is how a model that needs a GPU runs (#221), for data with no patient content.
The facts are from Modal's pages, read on 2026-12-23 (sources at the end). We have not run any of it
yet. The app file is `scripts/decisions/modal_apps/elephant1.py`. It is written from those pages and the
model card, it loads against the released Modal client (1.7.1), and nobody has deployed it. The first
deploy is #145's.

```bash
pip install modal
modal setup                                          # signs this machine in to your own account
modal deploy scripts/decisions/modal_apps/elephant1.py    # the first build downloads 18.8 GB
python scripts/decisions/modal_apps/elephant1.py          # prints the address, ending in /v1/systemone
```

- **Your own account.** Each person deploys the model in their own Modal account and pays for their
  own calls. The project holds no shared key.
- **Deploy it as a Modal Server** (`@app.server()`), not as a web function (`@modal.asgi_app`,
  `@modal.web_server`, `@modal.fastapi_endpoint`). Modal has no retention setting to turn on. What it
  keeps of a request depends on this choice:

  | Deployed as | What Modal keeps of the request and the answer |
  |---|---|
  | Server | nothing: "never written to disk and pass through Modal only as in-flight network traffic" |
  | Web function | inputs and outputs "Up to 7 days, then deleted" |

- **Log nothing from a request.** Whatever the container writes to stdout or stderr is kept as logs for
  the plan's retention (1 day on Starter, 30 days on Team), for a Server too. The app must not print the
  case, the question or the answer. It must not write them to a Volume either: files there stay until
  someone deletes them.
- **Leave the auth on.** A Server refuses a call that carries no proxy token (401), unless it sets
  `unauthenticated=True`. Do not set it. A proxy token is a token id and a token secret, made in the
  account's settings.
- **Serve the same app.** Build it with `create_app` as above. Inside the Modal container it listens on
  `0.0.0.0:8000`, because Modal's proxy stands in front of it. `qev serve` is still the wrong start: it
  runs its image engine for these two models.
- **What the app file does about each of these.** It is a Server and never sets `unauthenticated`. Its
  serving process points stdout and stderr at `/dev/null` once the model is loaded, so nothing from a
  request can reach Modal's logs whatever the runtime prints. A failed start is still logged, because
  loading comes first. The weights are part of the image, pinned to one commit of the model
  repository, so the app has no Volume. `scripts/decisions/tests/test_modal_elephant1.py` checks each
  point, and it runs the serving process on the test machine with a stand-in runtime that prints every
  request.
- **The first call of a session is refused.** A Server does not queue. Modal's page: "When a Server has
  no active containers, requests will be rejected with a 503 Service Unavailable status". That call
  starts a container, and loading the weights takes minutes. So send one made-up case, wait, and send
  it again until it answers, before a run that counts. The shared client does not retry a 503. The app
  file keeps a container for five minutes after its last call, and it never runs more than one.
- **Point the client at it.** `<PREFIX>_DECISION_URL` is the https address Modal gives the Server,
  ending in `/v1/systemone`. `<PREFIX>_DECISION_API_KEY` is `<token id>.<token secret>`, and the default
  `bearer` scheme sends it the way Modal reads it. Send one made-up case before anything else.
- **A key is a secret.** It goes in no commit, issue, merge request or log.
- **Only with `--public`.** `scripts/decisions/evaluate.py` sends cases to a model that is not on this
  machine only when `--public` says they hold no patient content. That is the rule above, kept by the
  command.

In the product the key does not come from the environment (#221). A signed-in user saves the address of
their own Server and their own key in the "GPU model account" section of My Profile in the RIS. They
are two OpenMRS user properties of that user. The lh-radiology module holds the section.

The first request a user can make is that section's "Test my server" box. With the box ticked, saving
the profile sends one made-up question, about no patient, from the OpenMRS server to that user's
address with that user's key, and the section shows what came back: the model's answer, or that the
Server is still starting (503), refused the key, or was not found.

- **Off until an administrator turns it on.** The module makes no call until the setting
  `radiology.modelAccountAllowedHosts` lists host name endings, and then only to an https address whose
  host is one of them or ends in a dot and one of them. It ships empty. Modal's pages do not say which
  domain a Server's address is on, so take the ending from the first Server that is really deployed.
- **A redirect is not followed,** so an allowed host cannot send a key on to another one.
- **No request carries a study yet.** A model result for a study is not built, and cohort data on Modal
  is still not authorized.

## The shared client

```python
from radagent_common.decision_client import choose, pick

probabilities = await choose("EHR", state=case_text, question="Which extra reads would help?",
                             options={"d-dimer": "D-dimer for suspected PE", "inr": "INR before a procedure"})
choice = pick(probabilities, threshold=0.7)   # None means abstain: keep the deterministic answer
```

- **Off unless configured, per caller.** The first argument is the caller's env prefix. With prefix
  `EHR` the client reads `EHR_DECISION_URL` (the full `systemone` endpoint) and `EHR_DECISION_MODEL`;
  neither set means off. Optional: `EHR_DECISION_API_KEY`, `EHR_DECISION_AUTH_SCHEME` (`bearer`,
  the default, `baseten` or `azure`), `EHR_DECISION_TIMEOUT_SECONDS` (default 10) and
  `EHR_DECISION_ALLOW_INSECURE`.
- **Never raises.** Off, misconfigured, unreachable, slow, an HTTP error, or an answer that is not a
  probability distribution over the offered ids: all return None, so the caller keeps its
  deterministic path.
- **Only the caller's ids.** An answer that names an option the caller did not offer is rejected
  whole. Offered ids the answer leaves out count as 0, and the probabilities must sum to 1 within
  0.02.
- **Logs** carry the prefix, counts, the caller's option ids and probabilities, and exception type
  names. Never the case text, the question, or an exception message.
- **Transport guard.** Plaintext `http` to a non-loopback host is refused unless
  `*_DECISION_ALLOW_INSECURE` is set, as for the impression LLM. Run-book 3a still decides which
  hosts may receive cohort text at all.
- **Or one endpoint for one call (#221).** `choose(..., endpoint=Endpoint(url, model, api_key),
  allowed_hosts=...)` calls that address with that key and does not read the environment, so a
  refused endpoint never falls back to the deployment's model or key. It is for a signed-in user's
  own model, and it is stricter: https only, with no loopback exception and no waiver, and a key is
  required. The key is in no log line and not in the object's `repr()`. Nothing calls it this way
  yet.
  - **`allowed_hosts` is required.** A user typed the address, so the caller passes the host name
    endings this deployment may call. With no list nothing is sent, and a host that is not on it is
    refused. The list reads the way the RIS module reads `radiology.modelAccountAllowedHosts`, so
    one value serves both. The list says which hosts may be called. It does not say which may
    receive cohort text: run-book 3a decides that, and Modal is unauthorized for it (see "Hosting"
    above).
  - **The address must be plain:** no user name, password, `#` part or backslash, and a host that
    is a plain host name (letters, digits and hyphens, with dots between). A redirect is not
    followed.
  - **The answer is bounded,** because the server is the user's too. The timeout covers the whole
    call and is at most 10 seconds, whatever the `Endpoint` asks for. An answer over 64 KB or a
    compressed one is refused without reading the rest.
- Not called from `orchestrator/workflow.py` (golden rule 5), and no `a2a` import (golden rule 4).
- `pick(probabilities, threshold)` returns the top id when it reaches the threshold, and abstains on
  a tie or when there is no answer. Each spike picks its own threshold from data.

## Trying a model offline

`scripts/decisions/evaluate.py` asks a model about a list of cases and compares it with the baseline,
the deterministic code that makes the same decision today. Nothing a deployment does changes.

```bash
pip install -e libs/radagent-common

# The baseline alone, on 44 made-up exam names (#144). No model needed.
# sample_exam_names_shorthand.csv has 62 more, in the shorthand departments type.
python scripts/decisions/evaluate.py tool_selection scripts/decisions/sample_exam_names.csv --public

# The same cases with a model, and the per-case results kept.
export INTERPRETATION_DECISION_URL=http://127.0.0.1:8000/v1/systemone
export INTERPRETATION_DECISION_MODEL=baselabs/mammoth-1
python scripts/decisions/evaluate.py tool_selection scripts/decisions/sample_exam_names.csv --public \
    --out ~/decision-results
```

The rules are right on every name in both lists since #240, so on these a model can only tie with them.
Comparing the two needs other names.

**Where the cases may go.** They count as cohort data unless `--public` says they hold no patient
content. Cohort data only goes to a model on this machine, never through a proxy, and the command
refuses anything else before it asks. An SSH tunnel to another machine looks like this machine; the
rule in run-book 3a is about where the model runs. The printed report holds counts only, so it can go
into an issue as it is. The files under `--out` name the cases by id, so keep them out of every git
checkout. What the model was shown is not written anywhere.

**Reading the report.**

- *Baseline*: how often today's code gives exactly the label, where the cases have labels. Without
  labels it only lists what the code answers.
- *The threshold table*: at each threshold, how many cases the model picks an answer for, how many it
  abstains on, and how often a pick agrees with the baseline, with a 95% interval. *Studies that
  differ, per 100* counts a study once however many of its cases differ, out of every study, the ones
  the model abstained on or failed included.
- *Agreeing is not being right.* With labels the table also says how often the model and the baseline
  are right on the same cases, and the last line says who is right where they differ.
- *Calibration*: of the answers given about 0.8, were about 80 in 100 right? Expected calibration
  error and Brier score are 0 for a perfect model. Against the baseline, which is what it uses when
  there are no labels, this measures agreement only.
- *Failed* calls are not abstentions. A model that answers nothing gives no report and exit status 1.
- A threshold chosen on a cohort of 100 and then quoted on the same 100 looks better than it is.
  Quote the interval, or hold some cases back.

`--out` writes a JSON file with every case's probabilities and a `-differences.csv` to read by hand:
the cases where the model leaves the baseline or the baseline misses the label, surest answer first.

**Adding a decision.** One module in `scripts/decisions/` with a `DECISION` and a `cases(source)`.
`tool_selection.py` is the worked example. For a question like #145's, with five readings of a report
that are compared as two:

```python
from harness import Case, Decision

DECISION = Decision(
    name="negation", prefix="NEGATION",
    question="Does this report say the patient has the finding?",
    options={"asserted": "The report says the finding is present",
             "negated": "The report says the finding is absent",
             "not_mentioned": "The report does not mention the finding",
             "uncertain": "The report says it is possible or cannot be excluded",
             "query": "The finding is only asked about"},
    outcomes={"asserted": "flag", "uncertain": "flag",
              "negated": "no flag", "not_mentioned": "no flag", "query": "no flag"})

def cases(source):
    return [Case(id=..., state=..., baseline=frozenset({"flag"}), label=frozenset({"no flag"})), ...]
```

- Compute `baseline` by calling the code as it runs, never a copy of it.
- `label` is the right answer where one is known. Leave it out where it is not.
- `study` groups several cases of one study. `max_picks` is for a decision that takes more than one
  option (#143). Answers are sets, so an empty one means "none".
- Cohort studies come from `scripts/mimic/manifest.py` `load_manifest(path)`.


## Negation scanner evaluation (#145)

This offline evaluation compares a decision model with the
existing critical-finding scanners used by impression-generation
and report-verification.

The evaluation uses the shared decision client and evaluation
harness. It does not modify production scanner logic, criticalFlags,
or workflow behavior.

### Synthetic evaluation dataset

`scripts/decisions/sample_negation_cases.csv` contains 115 synthetic
report-finding pairs covering five target findings:

- Pneumothorax: 35
- Pulmonary embolism: 20
- Aortic dissection: 20
- Intracranial hemorrhage: 20
- Cerebral infarction: 20

The original 100-case challenge set was refined and expanded
with 15 chest X-ray examples, including PTX, r/o PTX, and
cannot exclude pneumothorax.

The reference labels are provisional and have not undergone
independent clinical adjudication.

| Reference label | Cases | Safety outcome |
| --- | ---: | --- |
| asserted | 41 | flag |
| negated | 29 | no flag |
| not_mentioned | 11 | no flag |
| uncertain | 18 | flag |
| query | 16 | no flag |

### Running the evaluation

From the repository root:

```bash
pip install -e libs/radagent-common

python scripts/decisions/evaluate.py negation \
    scripts/decisions/sample_negation_cases.csv --public

python scripts/decisions/evaluate.py negation_verification \
    scripts/decisions/sample_negation_cases.csv --public
```

The first command evaluates the impression-generation scanner.
The second evaluates the report-verification scanner.

Both use the existing shared negation functions and their
respective production vocabularies. Neither agent offers its scan
as a function, so the modules put the two shared calls together
themselves. `test_negation_matches_production.py` holds that to the
code as it runs: every case goes through `impression.generate` and
the `critical-finding-unflagged` rule, and the baseline has to say
the same.

Without NEGATION_DECISION_URL and NEGATION_DECISION_MODEL,
the evaluator reports the deterministic baseline only.

Only synthetic text is permitted by these evaluation modules.
Do not use cohort reports or patient data.

### Deterministic baseline results

Results from the revised 115-case synthetic dataset:

| Metric | Impression-generation | Report-verification |
| --- | ---: | ---: |
| True positives | 33 | 33 |
| True negatives | 56 | 56 |
| False positives | 0 | 0 |
| False negatives | 26 | 26 |
| Accuracy | 77.39% | 77.39% |
| Sensitivity | 55.93% | 55.93% |
| Specificity | 100.00% | 100.00% |

The two scanners give the same answer on every case since
impression-generation 0.7.0, which reads `infarction` and
`haemorrhage` (#178). Version 0.6.0 was right on 79 of the 115.
Version 0.30.0 was right on 84. Its five false positives were one
sentence, "Obtained to exclude ..." after the first sentence of a
TECHNIQUE section, which 0.31.0 no longer reads as a finding (#145).

The dataset deliberately includes abbreviation, synonym,
negation, uncertainty, diagnostic query, historical mention,
and section-boundary challenges.

These results characterize scanner behavior on synthetic
examples, not clinical performance on the showcase cohort.
The two baselines evaluate the scanner components rather than
the complete production agents.

### Reading the combined scoring table (#226)

When model answers are available, both negation reports compare three strategies
on the same labelled cases. **Rules only** uses the scanner. **Model only** flags
when the summed probability of asserted and uncertain exceeds the sum of the
other three options. **Both together** flags when either does. A failed call or
tie adds no model flag, so the combined result follows the rules for that case.

Findings caught are flagged cases among the 59 reference positives. False alarms
are flagged cases among the 56 reference negatives. Each cell gives the count,
rate and 95% Wilson interval. A dash means there were no cases in that group.
Compare the combined row with the rules row to see how many additional findings
would be caught and how many extra false alarms would result. This offline
comparison never changes production flags.

### Decision-model comparison

The model receives the original report text and target finding,
without the reference label or scanner prediction.

The five classification probabilities are aggregated into two
safety outcomes before applying the harness's thresholds.

A discordance is an accepted model safety outcome that differs
from the deterministic scanner outcome.

The study-level discordance rate is:

100 * number of unique studies with at least one discordance
    / number of eligible studies

Each study is counted once. Studies with failed calls or
abstentions remain in the denominator. Agreement, failed calls,
and abstentions should be interpreted alongside this rate.

The harness retains raw option probabilities for subsequent
five-class semantic analysis.

### Tests

```bash
python -m pytest scripts/decisions/tests/test_negation_evaluation.py -v

python -m pytest scripts/decisions/tests -v

python -m pytest \
    libs/radagent-common/tests/test_negation.py \
    libs/radagent-common/tests/test_decision_client.py -v
```

The #145 integration tests cover classification options,
safety mapping, dataset integrity, baseline reproducibility,
answer-key isolation, probability aggregation, study-level
discordance, and invalid input rejection.

### Limitations and next steps

No live decision-model endpoint was configured during this
evaluation. Model accuracy, calibration, and observed
scanner-model discordance are therefore not yet available.

The synthetic dataset is enriched for challenging language
and is not representative of clinical finding prevalence.

The next evaluation should assess whether a decision model
recovers abbreviation and unusual-phrasing misses without
incorrectly flagging diagnostic queries.

A recommendation on deploying a discordance signal requires
actual model results, clinically reviewed reference labels,
an authorized cohort evaluation, and PI review.


## Sources

- Baseten Labs, Mammoth-1 and Elephant-1: https://labs.baseten.co/articles/mammoth-1-and-elephant-1-frontier-decision-models
- Baseten model library, mammoth-1: https://www.baseten.co/library/mammoth-1/
- Mammoth-1 model card: https://huggingface.co/baselabs/mammoth-1
- Elephant-1 model card: https://huggingface.co/baselabs/elephant-1
- OneJev, the runtime: https://github.com/OmniJev/OneJev
- Baseten security and data retention: https://www.baseten.co/security/
- Microsoft Learn, using Microsoft-Decision: https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-microsoft-decision
- Microsoft Foundry at Ignite 2026: https://devblogs.microsoft.com/foundry/whats-new-in-microsoft-foundry-ignite-2026/
- Microsoft-Decision-1 as a judge: https://techcommunity.microsoft.com/blog/azure-ai-foundry-blog/microsoft-decision-1-as-a-judge-in-foundry-evaluations/4572676
- Foundry model card, Microsoft-Decision-1: https://ai.azure.com/catalog/models/Microsoft-Decision-1
- MANTA-27B model card: https://huggingface.co/gevaertlab/MANTA-27B
- Modal, security and data retention: https://modal.com/docs/guide/security
- Modal, zero data retention and its audit: https://modal.com/zdr
- Modal Servers: https://modal.com/docs/guide/servers
- Modal web functions: https://modal.com/docs/guide/webhooks
- Modal proxy tokens: https://modal.com/docs/guide/webhook-proxy-auth
- Modal pricing, for log retention by plan: https://modal.com/pricing
