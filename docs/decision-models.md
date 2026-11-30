# Decision models (#142)

A decision model does not write text. It is given a case and a fixed table of options and returns
a probability for every option in one forward pass. Several steps in this pipeline are
choose-among-options problems, and the spikes #143 to #146 each try one. This page records what the
models are, whether we may send them our data, and how the shared client in
`libs/radagent-common/radagent_common/decision_client.py` talks to them.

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
| Self-hosting | one CUDA GPU and Baseten's pinned runtime; no memory figure given | not possible | about 60 GB of GPU memory |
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
`answers.<question name>`, with the chosen option and a probability per option. The exact nesting of
the per-option probabilities is not printed in the REST documentation we read; the client expects
`answers.decision.probabilities`, as the model cards and Microsoft's SDK sample show, and returns
None for any other shape. Confirm it against a live endpoint before a spike relies on it.

| Vendor | Endpoint | Key header (`*_DECISION_AUTH_SCHEME`) |
|---|---|---|
| Baseten (Mammoth-1) | `https://inference.baseten.co/v1/systemone`, model `decision-models/baseten-mammoth-27b-latest` | `Authorization: Api-Key <key>` (`baseten`) |
| Microsoft Foundry | `<foundry resource endpoint>/providers/microsoft/v1/systemone`, model = your deployment name | `api-key: <key>` (`azure`), or a bearer token |
| MANTA-27B | none: a local Python package (`Manta.from_pretrained(...).predict(...)`) | n/a |

## Hosting: what may receive our data

Run-book 3a authorizes exactly two postures for cohort text: the Gemini API with zero data retention
(PhysioNet approval on file), and a local open-weights model on loopback or the compose network.
"Any OTHER cloud endpoint stays unauthorized until it has the same review."

- **Cohort data (MIMIC): no-go today.**
  - Local: Mammoth-1 and MANTA-27B are open weights and would qualify, but need a large GPU (MANTA's
    card says about 60 GB). A GPU host would make this a go with no new review.
  - Baseten documents "zero data retention for model inputs and outputs on synchronous inference",
    no training on customer content, and HIPAA support with a BAA. That makes it a candidate for the
    same review Gemini had. Until the PI completes it, it is unauthorized.
  - Microsoft: the pages we read do not state data retention, abuse monitoring or BAA coverage for
    the Decision models. Unauthorized until Microsoft's terms say otherwise. `DataZoneStandard`
    deployments keep processing within one data zone.
- **Data with no patient content** (made-up test cases, a public list of exam names): any of the
  three may be used.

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
- Not called from `orchestrator/workflow.py` (golden rule 5), and no `a2a` import (golden rule 4).
- `pick(probabilities, threshold)` returns the top id when it reaches the threshold, and abstains on
  a tie or when there is no answer. Each spike picks its own threshold from data.

## Sources

- Baseten Labs, Mammoth-1 and Elephant-1: https://labs.baseten.co/articles/mammoth-1-and-elephant-1-frontier-decision-models
- Baseten model library, mammoth-1: https://www.baseten.co/library/mammoth-1/
- Mammoth-1 model card: https://huggingface.co/baselabs/mammoth-1
- Baseten security and data retention: https://www.baseten.co/security/
- Microsoft Learn, using Microsoft-Decision: https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-microsoft-decision
- Microsoft Foundry at Ignite 2026: https://devblogs.microsoft.com/foundry/whats-new-in-microsoft-foundry-ignite-2026/
- Microsoft-Decision-1 as a judge: https://techcommunity.microsoft.com/blog/azure-ai-foundry-blog/microsoft-decision-1-as-a-judge-in-foundry-evaluations/4572676
- Foundry model card, Microsoft-Decision-1: https://ai.azure.com/catalog/models/Microsoft-Decision-1
- MANTA-27B model card: https://huggingface.co/gevaertlab/MANTA-27B
