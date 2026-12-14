"""A draft field still open in a report is found, and nothing else is taken for one (#168)."""
from __future__ import annotations

import pytest

from radagent_common.draft_fields import field, open_fields


@pytest.mark.parametrize("text, left", [
    ("[[No pleural effusion or pneumothorax.]]", 1),
    ("[[No lines or tubes.]]\n[[The lungs are clear.]]\nThe heart is normal in size.", 2),
    ("Small left effusion.]]", 1),                       # only the front of the mark was removed
    ("[[Small left effusion.", 1),                       # only the end of it
    ("[ [No acute fracture.] ]", 1),                     # a tag sat between the brackets
    ("[ [Small left effusion.", 1), ("Small left effusion.] ]", 1),
    ("[[No lines or tubes.]] and then [[The lungs", 2),  # cut in the middle of a field
])
def test_an_open_field_is_counted(text, left):
    assert open_fields(text) == left


@pytest.mark.parametrize("text", [
    "", None, "No pleural effusion or pneumothorax.",
    "[TRUNCATED BY ris-sign-bridge: fhir2 caps conclusion at 1024 chars; full text in RIS] FINDINGS:",
    "Discussed with [**Name**] at [**Time**].", "A nodule [image 12] [image 13].", "a[0][1]",
])
def test_other_brackets_are_not_fields(text):
    assert open_fields(text) == 0


def test_a_field_is_open_until_somebody_accepts_it():
    assert field("The lungs are clear.") == "[[The lungs are clear.]]"
    assert open_fields(field("The lungs are clear.")) == 1
