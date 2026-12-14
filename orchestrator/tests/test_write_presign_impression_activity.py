"""write_presign_impression_activity: the real activity body (#26).

The workflow-level test in test_presign_impression.py mocks this activity out, so it never runs
the actual body. This file covers the body directly: it calls Fhir2Client.write_presign_impression
and returns the report id, and it lets errors propagate so the workflow's bounded retry and
skip-on-failure path can run (a fhir2 write outage must never strand the human read).
"""
from __future__ import annotations

import asyncio
import dataclasses

import httpx
import pytest

pytest.importorskip("temporalio", reason="orchestrator deps not installed")

from temporalio.testing import ActivityEnvironment  # noqa: E402

from orchestrator import activities  # noqa: E402
from orchestrator.workflow import PRESIGN_WRITE_RETRY  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.mark.parametrize("sections", [[], [{"examination": "Chest radiograph."}]])
def test_activity_calls_fhir_client_and_returns_report_id(monkeypatch, sections):
    """`sections` is the report around the impression (#168), when the agent drafted one."""
    seen: dict = {}

    class _Recording:
        def __init__(self, *a, **kw):
            pass

        async def write_presign_impression(self, service_request_ref, patient_ref, impression_text,
                                           sections):
            seen["args"] = (service_request_ref, patient_ref, impression_text, sections)
            return "draft-42"

    monkeypatch.setattr(activities, "Fhir2Client", _Recording)
    report_id = _run(activities.write_presign_impression_activity(
        "ServiceRequest/sr-1", "Patient/pat-1", "No acute findings identified.", *sections,
    ))
    assert report_id == "draft-42"
    assert seen["args"] == ("ServiceRequest/sr-1", "Patient/pat-1", "No acute findings identified.",
                            *(sections or [None]))


def test_activity_propagates_fhir_error_for_the_workflow_to_handle(monkeypatch):
    """The activity must NOT swallow errors. The workflow relies on the ActivityError to run its
    bounded retry and then skip the draft, so a fhir2 write failure never strands the read."""
    class _Failing:
        def __init__(self, *a, **kw):
            pass

        async def write_presign_impression(self, *a, **kw):
            raise RuntimeError("fhir2 write down")

    monkeypatch.setattr(activities, "Fhir2Client", _Failing)
    with pytest.raises(RuntimeError):
        _run(activities.write_presign_impression_activity(
            "ServiceRequest/sr-1", "Patient/pat-1", "text",
        ))


_WHOLE = ("ServiceRequest/sr-1", "Patient/pat-1", "Pneumothorax.", {"examination": "Chest radiograph."})
_DOWN = httpx.HTTPStatusError("down", request=httpx.Request("POST", "http://fhir2"),
                              response=httpx.Response(503))


def _one_try(attempt, *args):
    """The activity as Temporal runs it for this try. Returns the error instead of raising it."""
    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, attempt=attempt)
    try:
        return _run(env.run(activities.write_presign_impression_activity, *args))
    except httpx.HTTPError as e:
        return e


@pytest.mark.parametrize("error", [_DOWN, httpx.ConnectError("down")])
def test_an_outage_is_tried_again_and_only_the_last_try_offers_the_impression_alone(monkeypatch, error):
    """fhir2 takes the report and not its full text (#168)."""
    offered = []

    class _NoText:
        async def write_presign_impression(self, order, patient, impression, sections=None):
            offered.append((order, patient, impression, sections))
            if sections:
                raise error
            return "draft-42"

    monkeypatch.setattr(activities, "Fhir2Client", _NoText)
    last = PRESIGN_WRITE_RETRY.maximum_attempts
    assert [_one_try(n, *_WHOLE) for n in range(1, last + 1)] == [error] * (last - 1) + ["draft-42"]
    assert offered == [_WHOLE] * last + [(*_WHOLE[:3], None)]


def test_an_impression_that_was_alone_already_is_offered_once_per_try(monkeypatch):
    offered = []

    class _Down:
        async def write_presign_impression(self, *args):
            offered.append(args)
            raise _DOWN

    monkeypatch.setattr(activities, "Fhir2Client", _Down)
    assert _one_try(PRESIGN_WRITE_RETRY.maximum_attempts, *_WHOLE[:3]) is _DOWN
    assert len(offered) == 1
