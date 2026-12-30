"""One text answer from the Gemini API, and nothing kept there (`store: false`).

The one place in this repository that calls Gemini. The impression draft and the notification
composer both come through here, and a test holds the rest of the code to that, so no caller can
forget the field this module exists for.

**`store: false` is on every request, and no setting changes it.** The Interactions API keeps the
request and the answer by default, for 55 days on a paid project, and lists them on the Logs page of
AI Studio. `store: false` on the request turns both off, whatever the project's own setting is. That
is also why this is not Google's OpenAI-compatible endpoint: its documentation names no such field,
and in a project made since 2026-10-26 the older API keeps requests by default as well.

`store: false` is one of two parts of zero data retention. Google still logs prompts for abuse
monitoring on a paid project, and only an approval for the project itself turns that off. Run-book 3a
says who confirms it.

Facts read on 2026-12-30:
  * https://aistudio.google.com/docs/zdr
  * https://aistudio.google.com/docs/logs-datasets
  * https://aistudio.google.com/api-reference/interactions-api/create-interaction.md?api-version=v1

It raises on every failure and logs nothing, so each caller keeps its own fallback and its own
words. No error it raises itself carries any text of the request or of the answer.
"""
from __future__ import annotations

from urllib.parse import urlparse

import httpx

# The stable version of the API. The preview version (v1beta) changed the shape of the answer in 2026.
INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1/interactions"
_HOST = urlparse(INTERACTIONS_URL).hostname

# The other values `status` can have. Only these are named in an error: anything else is remote text.
_NOT_COMPLETED = frozenset({
    "in_progress", "requires_action", "requires_continuation", "failed", "cancelled", "incomplete"})


def is_gemini(base_url: str) -> bool:
    """Does this base URL name the Gemini API? True for its OpenAI-compatible address too, so a
    deployment that still has that one in its settings gets `store: false` with no change there."""
    return (urlparse(base_url).hostname or "").rstrip(".").lower() == _HOST


async def generate(*, model: str, prompt: str, api_key: str, timeout: float,
                   system: str = "", schema: dict | None = None) -> str:
    """The model's answer to one prompt, as text. With `schema`, a JSON text of that shape.

    There is no temperature: Google's current models ignore it and its documentation says to leave it
    out. Raises httpx's own errors, and ValueError for an answer that is unfinished or has no text."""
    request: dict = {"model": model, "input": prompt, "store": False}
    if system:
        request["system_instruction"] = system
    if schema is not None:
        request["response_format"] = {"type": "text", "mime_type": "application/json", "schema": schema}
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            INTERACTIONS_URL, headers={"x-goog-api-key": api_key} if api_key else {}, json=request)
        resp.raise_for_status()
        return _output_text(resp.json())


def _output_text(interaction: dict) -> str:
    """The last run of text in the answer, as `output_text` of Google's own client reads it. A thought
    is a step of its own and never part of it."""
    status = interaction.get("status")
    if status != "completed":
        # An answer cut off at the token limit is "incomplete". Half a message must not go out.
        raise ValueError(f"the interaction is {status if status in _NOT_COMPLETED else 'of unknown status'}")
    texts: list[str] = []
    run_ended = False
    for step in interaction.get("steps") or []:
        blocks = step.get("content") or [] if step.get("type") == "model_output" else [{}]
        for block in blocks:
            if block.get("type") != "text":
                run_ended = True
                continue
            if run_ended:
                texts, run_ended = [], False
            texts.append(block["text"])
    if not texts:
        raise ValueError("the interaction has no text")
    return "".join(texts)
