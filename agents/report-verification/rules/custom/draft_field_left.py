"""Custom rule: a signed report must not still have a line the AI draft filled in (#168).

The sectioned pre-sign draft marks every region the AI did not read as a field,
`[[No pleural effusion or pneumothorax.]]`. The radiologist checks each one, changes it where it is
not right and accepts it, which takes the brackets off. Brackets left in a signed report mean nobody
confirmed that line. FAIL, so the sign-off holds. The message gives the count and never the line.
Owner: Saptarshi.
"""
from __future__ import annotations

from radagent_common.draft_fields import open_fields


def check(ctx: dict) -> dict | None:
    body = (ctx.get("report") or {}).get("body") or {}
    left = open_fields(body.get("text") or "")
    if not left:
        return None
    return {
        "ruleId": "draft-field-left",
        "severity": "FAIL",
        "message": f"The report still has {left} pre-filled draft line{'s' if left > 1 else ''} in "
                   "[[ ]] that nobody accepted.",
        "location": "report.body.text",
    }
