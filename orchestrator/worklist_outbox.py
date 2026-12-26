"""What the worklist missed while it could not be reached, sent again until it takes it.

A study never waits for the reading worklist: worklist_client tries a publish three times within about
a second and gives up. Nothing sent it again, so after an outage of the Worklist API a finished study
stayed in the list as unread, and a STAT study without its priority.

Now such a publish waits in the store the worker and the ingress share (ingress_store.py), and the
worker sends it again every RESEND_EVERY_S. One publish is kept per study and path, the newest,
because each says all that the list needs to know. While one waits, a newer one takes its place
instead of going out directly, so an old state never lands after a new one. That also needs a single
sender, and the stack runs one worker.
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import closing

import httpx

from radagent_common.worklist_client import repost

from . import state
from .ingress_store import IngressStore, default_store_path

RESEND_EVERY_S = 15.0
WARN_EVERY = 20  # rounds in a row with something left over: about five minutes
_log = logging.getLogger("orchestrator.worklist_outbox")


def _store() -> closing[IngressStore]:
    return closing(IngressStore(default_store_path()))


# The two methods of worklist_client.Outbox. A store that cannot be opened or written costs the
# resend and never the publish or the study, so neither raises.
def replace(path: str, study_instance_uid: str, body: dict) -> bool:
    try:
        with _store() as store:
            return store.replace_publish(path, study_instance_uid, body)
    except Exception as exc:  # noqa: BLE001 - see above
        _log.warning("the worklist outbox could not be read (%s: %s)", type(exc).__name__, exc)
        return False


def keep(path: str, study_instance_uid: str, body: dict) -> None:
    try:
        with _store() as store:
            store.keep_publish(path, study_instance_uid, body)
    except Exception as exc:  # noqa: BLE001 - see above
        _log.warning("%s for study %s could not be kept and is lost (%s: %s)",
                     path, study_instance_uid, type(exc).__name__, exc)


async def resend() -> str | None:
    """Send everything that waits, once, and return why something still does, if so. No answer ends
    the round, because the rest would get none either. A server error does not: it may be about that
    one publish."""
    sent, why = 0, None
    with _store() as store:
        for path, study_uid, body in store.kept_publishes():
            try:
                status = await repost(state.worklist_api_base_url(), path, json.loads(body))
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                why = f"no answer ({type(exc).__name__})"
                break
            if 200 <= status < 300:
                sent += 1
            elif 400 <= status < 500:  # it would refuse the same body again
                _log.warning("the worklist refused %s for study %s: HTTP %s", path, study_uid, status)
            else:
                why = f"HTTP {status} to {path} for study {study_uid}"
                continue
            store.drop_publish(path, study_uid, body)
    if sent:
        _log.info("sent %d publish(es) that the worklist had missed", sent)
    return why


async def resend_forever() -> None:
    """Runs beside the worker (worker.main). A round that fails is logged, and the next one runs. A
    publish that keeps waiting is logged every WARN_EVERY rounds, because nothing else would say so."""
    rounds = 0
    while True:
        await asyncio.sleep(RESEND_EVERY_S)
        try:
            why = await resend()
        except Exception:  # noqa: BLE001 - this loop must outlive any single round
            _log.exception("a round of worklist resends failed")
            continue
        rounds = rounds + 1 if why else 0
        if rounds and rounds % WARN_EVERY == 0:
            _log.warning("after %d rounds the worklist has still not taken everything: %s", rounds, why)
