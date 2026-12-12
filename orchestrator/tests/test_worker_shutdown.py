"""#202: a stopped worker lets its running activities finish.

`docker stop` sends SIGTERM, and the container's trap passes it on to the worker (#170). Python's
default for SIGTERM ends the process at once, so every activity running at that moment was cut off,
and Temporal re-ran it only when its start-to-close timeout expired, five or ten minutes later. An
activity that had already done its side effect did it again.

The worker now handles SIGTERM by shutting down with a grace (SHUTDOWN_GRACE): no new tasks, and
running activities get the grace to finish. On the Temporal test server: the shutdown with a test
activity that fits the grace, and the real `python -m orchestrator.worker` stopped by a real SIGTERM
in the middle of a real fhir2 activity. With a stand-in: a worker that fails on its own. How the
container's command stops the worker and the ingress is in test_container_signals.py.

An activity that outlasts the grace is not tested here: the test server does not finish the
workflow after the retried attempt, which a real Temporal server does (checked in the MR's
measurement through compose).
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

pytest.importorskip("temporalio", reason="temporalio not installed")

from temporalio import activity, workflow  # noqa: E402
from temporalio.api.enums.v1 import EventType  # noqa: E402
from temporalio.common import RetryPolicy  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from orchestrator.state import TASK_QUEUE  # noqa: E402
from orchestrator.worker import SHUTDOWN_GRACE, build_worker, run_until_stopped  # noqa: E402

_REPO = Path(__file__).resolve().parents[2]
_SEEN: list = []


@activity.defn
async def _slow(seconds: float) -> str:
    _SEEN.append(("start", activity.info().attempt))
    try:
        await asyncio.sleep(seconds)
    except asyncio.CancelledError:
        _SEEN.append(("cancelled", activity.info().attempt))
        raise
    _SEEN.append(("done", activity.info().attempt))
    return "done"


@workflow.defn(sandboxed=False)  # a test-only workflow; the sandbox would re-import this module
class _SlowWorkflow:
    @workflow.run
    async def run(self, seconds: float) -> str:
        return await workflow.execute_activity(
            _slow, seconds, start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3))


async def _until(predicate, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out waiting")


async def _seen() -> bool:
    return bool(_SEEN)


def _event_names(history) -> list[str]:
    return [EventType.Name(e.event_type) for e in history.events]


def test_build_worker_gives_activities_the_shutdown_grace():
    async def go():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            return build_worker(env.client).config()["graceful_shutdown_timeout"]

    assert asyncio.run(go()) == SHUTDOWN_GRACE
    assert SHUTDOWN_GRACE >= timedelta(seconds=1)


def test_the_grace_ends_inside_the_orchestrators_stop_period_in_compose():
    """Docker kills a container its stop period after the SIGTERM. Without a period set in compose
    the default applies, and it is not the same on every Docker install (it was 1 s on one), so a
    grace longer than the period cuts the worker off exactly as before #202. Room is left for the
    cancel at the end of the grace, the process exit, and the ingress, which stops after the worker."""
    compose = yaml.safe_load((_REPO / "docker-compose.yml").read_text())
    period = str(compose["services"]["orchestrator"]["stop_grace_period"])
    assert period.endswith("s") and period[:-1].isdigit(), period
    assert SHUTDOWN_GRACE + timedelta(seconds=2) <= timedelta(seconds=int(period[:-1]))


def test_a_stop_lets_a_running_activity_finish_and_its_result_reach_temporal():
    async def go():
        _SEEN.clear()
        async with await WorkflowEnvironment.start_time_skipping() as env:
            worker = Worker(env.client, task_queue="tq-202-fits", workflows=[_SlowWorkflow],
                            activities=[_slow], graceful_shutdown_timeout=SHUTDOWN_GRACE)
            stop = asyncio.Event()
            running = asyncio.create_task(run_until_stopped(worker, stop))
            handle = await env.client.start_workflow(_SlowWorkflow.run, 1.5, id="wf-202-fits",
                                                     task_queue="tq-202-fits")
            await _until(_seen)
            asked = time.monotonic()
            stop.set()
            await asyncio.wait_for(running, timeout=SHUTDOWN_GRACE.total_seconds() + 5)
            return time.monotonic() - asked, _event_names(await handle.fetch_history())

    took, events = asyncio.run(go())
    assert _SEEN == [("start", 1), ("done", 1)]
    assert "EVENT_TYPE_ACTIVITY_TASK_COMPLETED" in events   # the result reached Temporal
    assert 0.5 < took < SHUTDOWN_GRACE.total_seconds()      # it waited for the activity, no longer


def test_a_worker_that_fails_on_its_own_still_raises():
    """So the container's `wait -n` still sees the worker exit and the restart policy recovers it."""
    class _Broken:
        async def run(self) -> None:
            raise RuntimeError("poller died")

        async def shutdown(self) -> None:
            raise AssertionError("a failed worker is not shut down again")

    with pytest.raises(RuntimeError, match="poller died"):
        asyncio.run(run_until_stopped(_Broken(), asyncio.Event()))


# --- the real worker process and a real SIGTERM -------------------------------------------------

class _SlowFhir2(BaseHTTPRequestHandler):
    """A fhir2 stand-in that holds each search for two seconds, then answers an empty Bundle."""
    started: threading.Event
    finished: threading.Event

    def do_GET(self):  # noqa: N802 - http.server's name
        type(self).started.set()
        time.sleep(2.0)
        body = json.dumps({"resourceType": "Bundle", "type": "searchset", "entry": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/fhir+json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        type(self).finished.set()

    def log_message(self, *args):  # keep the test output quiet
        pass


def test_sigterm_lets_the_real_worker_finish_a_fhir2_lookup_before_it_exits(tmp_path):
    _SlowFhir2.started, _SlowFhir2.finished = threading.Event(), threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowFhir2)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    fhir2 = f"http://127.0.0.1:{server.server_address[1]}/openmrs/ws/fhir2/R4"
    log = tmp_path / "worker.log"

    async def started() -> bool:
        return _SlowFhir2.started.is_set()

    async def go():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            target = env.client.service_client.config.target_host
            with open(log, "w") as out:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "orchestrator.worker"], cwd=_REPO, stdout=out,
                    stderr=subprocess.STDOUT,
                    env={**os.environ, "TEMPORAL_TARGET": target, "FHIR2_BASE_URL": fhir2})
                try:
                    # The follow-up check: a short durable timer, then one fhir2 search.
                    handle = await env.client.start_workflow(
                        "FollowUpCheckWorkflow",
                        {"workflowId": "wf-202", "patient": "Patient/1", "order": None,
                         "since": "2026-12-01T00:00:00+00:00", "windowHours": 0.0002,
                         "evidenceTypes": ["ServiceRequest"], "reminderChannels": ["in-app"]},
                        id="wf-202-followup", task_queue=TASK_QUEUE)
                    await _until(started, timeout=60)
                    sent = time.monotonic()
                    proc.send_signal(signal.SIGTERM)
                    code = await asyncio.get_running_loop().run_in_executor(
                        None, proc.wait, SHUTDOWN_GRACE.total_seconds() + 5)
                    return code, time.monotonic() - sent, _event_names(await handle.fetch_history())
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

    try:
        code, took, events = asyncio.run(go())
    finally:
        server.shutdown()
    assert code == 0, log.read_text()[-3000:]
    assert _SlowFhir2.finished.is_set()                        # the lookup got its answer
    assert "EVENT_TYPE_ACTIVITY_TASK_COMPLETED" in events      # and its result reached Temporal
    assert took < SHUTDOWN_GRACE.total_seconds()
