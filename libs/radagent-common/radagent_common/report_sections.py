"""The pre-sign draft as one text (#168): the sections `impression.generate` returns, around its
impression. This is what the RIS report form opens with, and what report verification reads once the
radiologist has signed it."""
from __future__ import annotations
from typing import Any

_HEADERS = ("examination", "indication", "technique", "comparison")


def full_text(sections: dict[str, Any], impression: str) -> str:
    """A blank line between two sections, and one line per region under FINDINGS."""
    parts = [f"{name.upper()}: {sections[name]}" for name in _HEADERS]
    parts.append("\n".join(["FINDINGS:", *(line["text"] for line in sections["findings"])]))
    parts.append(f"IMPRESSION: {impression}")
    return "\n\n".join(parts)
