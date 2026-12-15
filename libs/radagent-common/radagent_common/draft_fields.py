"""The mark on a line the AI draft filled in, until the radiologist accepts it (#168).

`[[No pleural effusion or pneumothorax.]]`: the sectioned pre-sign draft writes a region this way
when nothing read the image there. The radiologist checks the line, changes it where it is not
right and accepts it, which takes the brackets off. Report verification fails a signed report that
still has one.
"""
from __future__ import annotations
import re

# The RIS editor's tags become spaces on the way to fhir2 (scripts/mimic/report_text.py), so a pair
# with a tag between its brackets arrives as "[ [".
_OPEN = re.compile(r"\[\s*\[")
_CLOSE = re.compile(r"\]\s*\]")


def field(sentence: str) -> str:
    """`sentence` as a draft field, for the radiologist to check."""
    return f"[[{sentence}]]"


def open_fields(text: str) -> int:
    """How many draft fields are still open in `text`.

    Half a mark counts. An edit that removed only one side left a line nobody finished.
    """
    return max(len(_OPEN.findall(text or "")), len(_CLOSE.findall(text or "")))
