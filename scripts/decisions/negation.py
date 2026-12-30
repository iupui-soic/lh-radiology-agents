
"""#145: compare a decision model with the critical-finding scanner.

Reads synthetic report-finding pairs with provisional reference labels.

The model chooses among five semantic labels, which are mapped
to two safety outcomes: flag and no flag.

Offline only: nothing here changes production criticalFlags behavior.
"""

from __future__ import annotations

import ast
import csv
from pathlib import Path

from harness import Case, Decision
from radagent_common.negation import (
    find_asserted_terms,
    scannable_text,
)


REPO = Path(__file__).resolve().parents[2]


# Five classification options from issue #145.

OPTIONS = {
    "asserted": (
        "The target finding is present or persists "
        "in the current study."
    ),
    "negated": (
        "The target finding is explicitly absent "
        "or has resolved."
    ),
    "not_mentioned": (
        "The target finding is not mentioned as a "
        "current finding, including historical-only mentions."
    ),
    "uncertain": (
        "The target finding is possible, suspected, "
        "or cannot be excluded in the current study."
    ),
    "query": (
        "The target finding is mentioned only as a "
        "diagnostic question or rule-out indication."
    ),
}


OUTCOMES = {
    "asserted": "flag",
    "uncertain": "flag",
    "negated": "no flag",
    "not_mentioned": "no flag",
    "query": "no flag",
}


DECISION = Decision(
    name="negation",
    prefix="NEGATION",
    question=(
        "Based on the radiology report, classify the status "
        "of the specified target finding in the current study. "
        "Distinguish a definite finding, explicit negation, "
        "uncertainty, a diagnostic query, and absence of a "
        "current mention. Use the report text rather than "
        "assuming the actual clinical diagnosis."
    ),
    options=OPTIONS,
    outcomes=OUTCOMES,
    max_picks=1,
)


# Map target findings to the terms used by the existing scanners.
# This mapping does not expand the production vocabulary.

TARGET_TERMS = {
    "pneumothorax": {"pneumothorax"},
    "pulmonary embolism": {"embolism"},
    "aortic dissection": {"dissection"},
    "intracranial hemorrhage": {
        "hemorrhage",
        "haemorrhage",
    },
    "cerebral infarction": {
        "infarct",
        "infarction",
    },
}


def _read_constant(path: Path, name: str):
    """Read a production vocabulary without importing an agent."""
    tree = ast.parse(path.read_text(encoding="utf-8"))

    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(
                isinstance(target, ast.Name)
                and target.id == name
                for target in node.targets
            ):
                return ast.literal_eval(node.value)

        elif isinstance(node, ast.AnnAssign):
            if (
                isinstance(node.target, ast.Name)
                and node.target.id == name
            ):
                return ast.literal_eval(node.value)

    raise ValueError(f"Production constant not found: {name}")


def _vocabulary(scanner: str) -> tuple[str, ...]:
    """Use the vocabulary from the selected production scanner."""
    if scanner == "impression":
        keywords = _read_constant(
            REPO / "agents" / "impression-generation" / "handler.py",
            "_CRITICAL_KEYWORDS",
        )
        return tuple(keywords)

    if scanner == "verification":
        terms = _read_constant(
            REPO
            / "agents"
            / "report-verification"
            / "rules"
            / "custom"
            / "critical_finding_unflagged.py",
            "_CRITICAL_TERMS",
        )
        return tuple(terms)

    raise ValueError("Unknown scanner configuration")


def _baseline(
    report: str,
    target: str,
    vocabulary: tuple[str, ...],
) -> frozenset[str]:
    """Run the existing scanner for the specified target finding."""
    if target not in TARGET_TERMS:
        raise ValueError("Unsupported target finding")

    scoped = scannable_text(report)
    hits = find_asserted_terms(scoped, vocabulary, findings=True)

    flagged = bool(
        TARGET_TERMS[target].intersection(hits)
    )

    return frozenset({
        "flag" if flagged else "no flag"
    })


def cases(
    source: Path,
    *,
    scanner: str = "impression",
) -> list[Case]:
    """Load synthetic cases for one scanner configuration."""

    vocabulary = _vocabulary(scanner)

    required = {
        "case_id",
        "report_text",
        "target_finding",
        "reference_label",
        "expected_safety_flag",
        "data_source",
    }

    out = []

    with Path(source).open(
        newline="",
        encoding="utf-8-sig",
    ) as f:

        reader = csv.DictReader(f)
        missing = required - set(reader.fieldnames or ())

        if missing:
            raise ValueError(
                f"Missing CSV columns: {', '.join(sorted(missing))}"
            )

        for number, row in enumerate(reader, 1):

            if any(row.get(field) is None for field in required):
                raise ValueError(
                    f"Case {number}: incomplete CSV row"
                )

            case_id = row["case_id"].strip()
            report = row["report_text"].strip()
            target = row["target_finding"].strip().lower()
            reference = row["reference_label"].strip()

            if row["data_source"].strip() != "synthetic":
                raise ValueError(
                    f"Case {number}: only synthetic data is permitted"
                )

            if not case_id.startswith("SYN-"):
                raise ValueError(
                    f"Case {number}: invalid synthetic case ID"
                )

            if not report:
                raise ValueError(
                    f"Case {number}: empty report"
                )

            if target not in TARGET_TERMS:
                raise ValueError(
                    f"Case {number}: unsupported target finding"
                )

            if reference not in OPTIONS:
                raise ValueError(
                    f"Case {number}: invalid reference label"
                )

            expected = (
                "1" if OUTCOMES[reference] == "flag" else "0"
            )

            if row["expected_safety_flag"].strip() != expected:
                raise ValueError(
                    f"Case {number}: inconsistent safety label"
                )

            study = (
                row.get("study_id") or case_id
            ).strip()

            if not study.startswith("SYN-"):
                raise ValueError(
                    f"Case {number}: invalid synthetic study ID"
                )

            out.append(
                Case(
                    id=case_id,
                    state=(
                        f"Target finding: {target}\n"
                        f"Radiology report:\n{report}"
                    ),
                    baseline=_baseline(
                        report,
                        target,
                        vocabulary,
                    ),
                    label=frozenset({
                        OUTCOMES[reference]
                    }),
                    study=study,
                )
            )

    return out
