"""Response headers for the HTML pages worklist-api serves to clinicians (#191).

One definition, so the ack page, the inbox and the viewer sign-in cannot drift apart again: #191
found the ack page sending none of these while the inbox next to it sent three.

  * `Cache-Control: no-store`: the pages show a critical result's context and carry signed links;
    a shared browser must not keep them.
  * `X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'`: no other site
    may frame a page that carries a clinical action (the CSP form is what current browsers read;
    the X-Frame-Options form covers older ones).
  * `Referrer-Policy: no-referrer`: a link followed away from the page must not carry its URL, and
    with it the signed ack token, to the next site.
"""
from __future__ import annotations

NO_STORE: dict[str, str] = {"Cache-Control": "no-store"}

PAGE_HEADERS: dict[str, str] = {
    **NO_STORE,
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}
