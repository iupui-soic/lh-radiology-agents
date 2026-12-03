#!/usr/bin/env python3
"""Compare a decision model with the deterministic code it might help, over a list of cases (#142).

    python scripts/decisions/evaluate.py tool_selection scripts/decisions/sample_exam_names.csv --public
    python scripts/decisions/evaluate.py tool_selection ~/mimic-secure/registry_corpus.json \\
        --out ~/mimic-secure/decisions

The first argument names a decision: a module beside this file with a `DECISION` and a
`cases(source)`. The second is what that module reads its cases from.

Without `<PREFIX>_DECISION_URL` and `<PREFIX>_DECISION_MODEL` in the environment it scores the
baseline, the deterministic code, alone. With them it also asks the model about every case
(`docs/decision-models.md`: the settings, how to read the report, how to add a decision).

Where the data goes (run-book 3a). The cases count as cohort data unless `--public` says they hold no
patient content. Cohort data only goes to a model on this machine, and never through a proxy. The
report on stdout holds counts only. The case ids are in the `--out` files, which therefore stay out
of every git checkout.

Exit status: 0 done, 1 the model gave no usable answer, 2 refused.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import importlib
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    from radagent_common.decision_client import configured
except ModuleNotFoundError:
    sys.exit("the shared library is not installed: pip install -e libs/radagent-common")

import harness  # noqa: E402  (beside this file)

# Where the model runs, which is not the question decision_client asks of the same three names
# (whether the wire may be plaintext). A tunnel to another machine looks like this one too: run-book 3a
# is about the machine the model is on.
THIS_MACHINE = ("localhost", "127.0.0.1", "::1")
_COHORT_ID = re.compile(r"^[sp]?\d{8}$")   # a MIMIC study or subject id


def available() -> list[str]:
    return sorted(p.stem for p in HERE.glob("*.py") if p.stem not in ("evaluate", "harness"))


def refusal(cases, source: Path, public: bool, url: str | None) -> str | None:
    """Why the model may not see these cases, or None."""
    if public:
        if "mimic" in str(source.resolve()).lower() or any(
                _COHORT_ID.match(key) for case in cases for key in (case.id, case.study_key)):
            return ("--public says the cases hold no patient content, but their ids or their path look "
                    "like the cohort's")
        return None
    host = (urlparse(url).hostname or "").lower() if url else ""
    if url and host not in THIS_MACHINE:
        return (f"{host} is not this machine. Without --public the cases count as cohort data, and "
                "run-book 3a keeps those to a local model")
    return None


def write_results(out: Path, stem: str, run: dict, summary: dict, cases: list[dict],
                  differences: list[dict]) -> list[Path]:
    """The summary with every case's answer, and the differences as a table. Both hold case ids."""
    os.umask(0o077)
    out.mkdir(parents=True, exist_ok=True)
    results, table = out / f"{stem}.json", out / f"{stem}-differences.csv"
    results.write_text(json.dumps({"run": run, "summary": summary, "cases": cases}, indent=2) + "\n")
    with table.open("w", newline="") as f:
        writer = csv.DictWriter(f, ["id", "study", "baseline", "model", "probability", "label", "right"])
        writer.writeheader()
        writer.writerows(differences)
    return [results, table]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Compare a decision model with the deterministic code (#142).")
    p.add_argument("decision", choices=available(), help="which decision")
    p.add_argument("source", type=Path, help="what it reads its cases from (see the decision's own docstring)")
    p.add_argument("--out", type=Path,
                   help="directory for the per-case results; they hold case ids, so it must be outside any git checkout")
    p.add_argument("--public", action="store_true",
                   help="the cases hold no patient content (made up, or a public list), so a hosted model may see them")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    if args.out and any((d / ".git").exists() for d in (args.out.resolve(), *args.out.resolve().parents)):
        p.error("--out is inside a git checkout; the results hold case ids, keep them out of it")
    module = importlib.import_module(args.decision)
    decision = module.DECISION
    try:
        cases = module.cases(args.source)
        harness.check(decision, cases)
    except (OSError, ValueError, KeyError) as e:
        p.error(f"{args.source}: {e}")

    config = configured(decision.prefix)
    settings = [f"{decision.prefix}_DECISION_{name}" for name in ("URL", "MODEL")]
    if config is None and any(os.environ.get(name, "").strip() for name in settings):
        # Not the same as "no model": reporting the baseline alone here would hide a typo.
        p.error(f"{' and '.join(settings)} are not a usable setting (see the warning above)")
    url, model = (config[0], config[1]) if config else (None, "")
    if why := refusal(cases, args.source, args.public, url):
        p.error(why)

    answers = None
    if config:
        if not args.public:
            # httpx sends even a loopback request through HTTP_PROXY unless the host is listed here.
            os.environ["no_proxy"] = os.environ["NO_PROXY"] = ",".join(THIS_MACHINE)
        print(f"asking {model} about {len(cases)} cases, one at a time", file=sys.stderr)
        try:
            answers = asyncio.run(harness.ask(decision, cases))
        except harness.NoAnswers as e:
            print(f"no comparison: {e}", file=sys.stderr)
            return 1

    summary = harness.score(decision, cases, answers)
    print(harness.render(summary, model))
    if args.out:
        now = datetime.now(timezone.utc)
        stem = "-".join((decision.name, re.sub(r"[^A-Za-z0-9.]+", "-", model).strip("-") or "baseline",
                         now.strftime("%Y%m%dT%H%M%SZ")))
        run = {"decision": decision.name, "finished": now.isoformat(timespec="seconds"), "model": model or None,
               "host": urlparse(url).hostname if url else None, "public": args.public,
               "question": decision.question, "options": dict(decision.options),
               "outcomes": dict(decision.outcomes), "maxPicks": decision.max_picks}
        for path in write_results(args.out, stem, run, summary, harness.case_rows(cases, answers),
                                  harness.difference_rows(decision, cases, answers)):
            print(f"wrote {path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
