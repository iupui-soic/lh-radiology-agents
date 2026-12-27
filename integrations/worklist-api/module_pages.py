"""The ack page and "My critical results" as pages of the RIS (#222).

A page a RIS user sees keeps the OpenMRS header and footer (golden rule 6). The radiology
module draws these two that way. It asks the same two addresses for what to show, with
`Accept: application/json`, and holds no rule and no secret: every check stays in ack.py and
inbox.py, in the same order, whoever asks.

RIS_MODULE_PAGES=true also sends a browser that opens one of the two addresses on to the module's
page, so the links already written into charts and messages open it too. Off by default: an OpenMRS
image without the two pages answers 404 there.
"""
from __future__ import annotations

import os
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import RedirectResponse

from page_headers import PAGE_HEADERS

# Fixed, never built from the request: CriticalResultPagesController in the radiology module.
ACK_PAGE = "/openmrs/module/radiology/criticalResultAck.htm"
LIST_PAGE = "/openmrs/module/radiology/criticalResults.htm"


def module_pages_on() -> bool:
    return os.environ.get("RIS_MODULE_PAGES", "").strip().lower() in {"1", "true", "yes"}


def wants_json(request: Request) -> bool:
    """The module's script asks for JSON alone. A browser that opens a link always takes HTML."""
    accept = request.headers.get("accept", "")
    return "application/json" in accept and "text/html" not in accept


def goes_to_the_module(request: Request) -> bool:
    return module_pages_on() and not wants_json(request)


def to_ack_page(task_id: str, sig: str) -> RedirectResponse:
    """Only for a signature that was checked, so both values are ones this system signed."""
    return _to(f"{ACK_PAGE}?task={quote(task_id, safe='')}&sig={quote(sig, safe='')}")


def to_list_page() -> RedirectResponse:
    return _to(LIST_PAGE)


def _to(page: str) -> RedirectResponse:
    return RedirectResponse(page, status_code=302, headers=dict(PAGE_HEADERS))
