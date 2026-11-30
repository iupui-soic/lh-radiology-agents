"""The Orthanc plugin's webhook POST retries a transient failure before dropping the event (#47).

A stable study fires its webhook once. Without a retry, a study that turned stable while the
orchestrator was restarting (every deploy) or briefly unreachable never started a workflow.
These run without an Orthanc runtime or a network: ``urlopen`` and ``sleep`` are passed in, and
``on_change`` gets a stand-in for the ``orthanc`` module.
"""
from __future__ import annotations

import http.client
import json
import sys
import types
import urllib.error
import urllib.request

import pytest

from radagent_common import paths

# Same shim as test_orthanc_stable_event.py: the plugin lives outside the test roots, and
# importing it without Orthanc registers nothing.
sys.path.insert(0, str(paths.repo_root() / "integrations" / "orthanc-plugin"))
import orthanc_stable_study as py_plugin  # noqa: E402

URL = "http://orchestrator:8090/webhooks/orthanc"
PAYLOAD = {"orthancStudyId": "aorta-study-001"}


def _refused() -> urllib.error.URLError:
    return urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(URL, code, "error", {}, None)


class _Response:
    def close(self) -> None:
        pass


class FakeOrchestrator:
    """Stands in for ``urlopen``: fails with each of ``failures`` in turn, then answers."""

    def __init__(self, *failures: BaseException):
        self.failures = list(failures)
        self.requests: list[tuple[urllib.request.Request, float]] = []

    def __call__(self, req, timeout):
        self.requests.append((req, timeout))
        if self.failures:
            raise self.failures.pop(0)
        return _Response()


def _post(orchestrator, **kwargs):
    sleeps: list[float] = []
    retries: list[tuple[int, str, float]] = []
    py_plugin.post_with_retry(
        URL, PAYLOAD, urlopen=orchestrator, sleep=sleeps.append,
        on_retry=lambda attempt, error, delay: retries.append((attempt, type(error).__name__, delay)),
        **kwargs,
    )
    return sleeps, retries


def test_delivered_on_the_first_try_without_waiting():
    orchestrator = FakeOrchestrator()
    sleeps, retries = _post(orchestrator)
    assert len(orchestrator.requests) == 1
    assert sleeps == [] and retries == []


def test_the_post_is_the_event_as_json_with_the_timeout():
    orchestrator = FakeOrchestrator()
    _post(orchestrator)
    req, timeout = orchestrator.requests[0]
    assert req.get_method() == "POST"
    assert req.full_url == URL
    assert json.loads(req.data) == PAYLOAD
    assert req.get_header("Content-type") == "application/json"
    assert timeout == py_plugin.POST_TIMEOUT


def test_a_transient_failure_is_retried_and_delivered_once():
    """The acceptance criterion: first attempt fails, second succeeds, one delivery."""
    orchestrator = FakeOrchestrator(_refused())
    sleeps, retries = _post(orchestrator)
    assert len(orchestrator.requests) == 2
    assert sleeps == [0.5]
    assert retries == [(1, "URLError", 0.5)]


@pytest.mark.parametrize("failure", [
    _refused(),
    urllib.error.URLError(TimeoutError("timed out")),  # no connection within the timeout
    _http_error(502),
    _http_error(503),
    http.client.RemoteDisconnected("Remote end closed connection without response"),
    ConnectionResetError(104, "Connection reset by peer"),
], ids=["refused", "connect-timeout", "502", "503", "remote-disconnected", "reset"])
def test_retried_failures(failure):
    orchestrator = FakeOrchestrator(failure)
    _post(orchestrator)
    assert len(orchestrator.requests) == 2


def test_a_lasting_outage_gives_up_after_the_last_retry_and_raises_for_the_caller():
    orchestrator = FakeOrchestrator(*[_refused() for _ in range(10)])
    sleeps: list[float] = []
    with pytest.raises(urllib.error.URLError):
        py_plugin.post_with_retry(URL, PAYLOAD, urlopen=orchestrator, sleep=sleeps.append)
    assert len(orchestrator.requests) == 1 + len(py_plugin.RETRY_DELAYS)
    assert sleeps == list(py_plugin.RETRY_DELAYS)


def test_the_waits_stay_within_a_few_seconds():
    """The callback runs inside Orthanc; an unreachable ingress must not hold it for long."""
    assert sum(py_plugin.RETRY_DELAYS) <= 5


@pytest.mark.parametrize("failure", [
    _http_error(400),
    _http_error(422),  # the ingress rejects the payload: it would fail the same way every time
    TimeoutError("timed out"),  # read timeout: the ingress has the event and goes on with it
], ids=["400", "422", "read-timeout"])
def test_not_retried(failure):
    orchestrator = FakeOrchestrator(failure)
    sleeps: list[float] = []
    with pytest.raises(type(failure)):
        py_plugin.post_with_retry(URL, PAYLOAD, urlopen=orchestrator, sleep=sleeps.append)
    assert len(orchestrator.requests) == 1
    assert sleeps == []


def test_a_non_http_url_is_refused_before_anything_is_sent():
    orchestrator = FakeOrchestrator()
    with pytest.raises(ValueError, match="non-HTTP"):
        py_plugin.post_with_retry("file:///etc/passwd", PAYLOAD, urlopen=orchestrator, sleep=lambda _: None)
    assert orchestrator.requests == []


# --- on_change, with a stand-in for the Orthanc runtime -------------------------------------

STABLE_STUDY = 9


@pytest.fixture
def runtime(monkeypatch):
    """A stand-in ``orthanc`` module that records what the plugin logs, with no waits."""
    logged = {"warnings": [], "errors": []}
    record = {"MainDicomTags": {"StudyInstanceUID": "1.2.3", "AccessionNumber": "ACC-1"},
              "RequestedTags": {"ModalitiesInStudy": "CT"}, "LastUpdate": "20260707T123005"}
    fake = types.SimpleNamespace(
        ChangeType=types.SimpleNamespace(STABLE_STUDY=STABLE_STUDY),
        RestApiGet=lambda path: json.dumps(record),
        LogWarning=logged["warnings"].append,
        LogError=logged["errors"].append,
    )
    monkeypatch.setattr(py_plugin, "orthanc", fake)
    monkeypatch.setattr(py_plugin, "RETRY_DELAYS", (0, 0, 0))
    return logged


def test_on_change_delivers_after_a_restart_with_one_warning(runtime, monkeypatch):
    orchestrator = FakeOrchestrator(_refused())
    monkeypatch.setattr(urllib.request, "urlopen", orchestrator)
    py_plugin.on_change(STABLE_STUDY, None, "study-1")
    assert len(orchestrator.requests) == 2
    assert json.loads(orchestrator.requests[1][0].data)["orthancStudyId"] == "study-1"
    assert len(runtime["warnings"]) == 1 and "retrying" in runtime["warnings"][0]
    assert runtime["errors"] == []


def test_on_change_never_raises_on_a_lasting_outage_and_logs_the_drop(runtime, monkeypatch):
    orchestrator = FakeOrchestrator(*[_refused() for _ in range(10)])
    monkeypatch.setattr(urllib.request, "urlopen", orchestrator)
    py_plugin.on_change(STABLE_STUDY, None, "study-1")  # must not raise into Orthanc
    assert len(orchestrator.requests) == 4
    assert len(runtime["warnings"]) == 3
    assert len(runtime["errors"]) == 1
    assert "study-1" in runtime["errors"][0] and "dropped" in runtime["errors"][0]
