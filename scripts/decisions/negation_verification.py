
"""#145: evaluate the report-verification scanner."""

from dataclasses import replace

import negation


DECISION = replace(
    negation.DECISION,
    name="negation-verification",
)


def cases(source):
    return negation.cases(
        source,
        scanner="verification",
    )
