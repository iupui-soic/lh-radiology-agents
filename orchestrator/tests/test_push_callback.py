"""A2A push-notification callback path (#24): ingress receiver -> skill_completed signal ->
_call_push wait. Bodies mirror the REAL callback shapes observed from the live 1.0.3 sender
(initial task snapshot, WORKING status, artifact with the result, terminal status — as
separate POSTs). Skipped when the orchestrator's deps aren't installed.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("temporalio", reason="temporalio not installed")
from temporalio import activity, workflow  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

ingress = pytest.importorskip("orchestrator.ingress", reason="orchestrator deps not installed")
from fastapi import HTTPException  # noqa: E402
from orchestrator.state import TASK_QUEUE  # noqa: E402
from orchestrator.workflow import StudyWorkflow  # noqa: E402


def _artifact_body(task_id: str, data: dict) -> dict:
    return {"artifactUpdate": {"taskId": task_id, "contextId": "ctx",
                               "artifact": {"artifactId": "a1", "parts": [{"data": data}]}}}


def _status_body(task_id: str, state: str) -> dict:
    return {"statusUpdate": {"taskId": task_id, "contextId": "ctx", "status": {"state": state}}}


RESULT = {"priorityTier": "URGENT", "priorityScore": 88.0, "workflowId": "wf_p24"}


class _FakeHandle:
    def __init__(self, sink, wf_id):
        self._sink, self._wf = sink, wf_id

    async def signal(self, signal, arg):
        self._sink.append((self._wf, signal, arg))


class _FakeClient:
    def __init__(self):
        self.signals: list = []

    def get_workflow_handle(self, wf_id):
        return _FakeHandle(self.signals, wf_id)


@pytest.fixture(autouse=True)
def _fresh_ingress(monkeypatch):
    client = _FakeClient()
    ingress._client = client
    ingress._PUSH_PARTS.clear()
    ingress._PUSH_BYTES.clear()
    monkeypatch.setattr(ingress, "A2A_CALLBACK_TOKEN", "")
    yield client
    ingress._client = None
    ingress._PUSH_PARTS.clear()
    ingress._PUSH_BYTES.clear()


# ---- ingress receiver -------------------------------------------------------------

def test_artifact_then_terminal_relays_the_result(_fresh_ingress):
    async def scenario():
        r1 = await ingress.a2a_push_callback("wf_p24", _artifact_body("t1", VALID_TRIAGE),
                                             skill="triage.score", x_a2a_notification_token="")
        r2 = await ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_COMPLETED"),
                                             skill="triage.score", x_a2a_notification_token="")
        return r1, r2

    r1, r2 = asyncio.run(scenario())
    assert r1 == {"buffered": "t1"}
    assert r2 == {"relayed": "t1"}
    # exactly one signal, to the workflow named in the URL, carrying the buffered result
    assert _fresh_ingress.signals == [
        ("wf_p24", StudyWorkflow.skill_completed, {"taskId": "t1", "result": VALID_TRIAGE})]
    assert ingress._PUSH_PARTS == {}  # buffer reclaimed


def test_non_terminal_events_are_ignored(_fresh_ingress):
    async def scenario():
        return await ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_WORKING"),
                                               skill="triage.score", x_a2a_notification_token="")

    assert asyncio.run(scenario()) == {"ignored": "non-terminal event"}
    assert _fresh_ingress.signals == []


def test_failed_terminal_relays_failure(_fresh_ingress):
    async def scenario():
        await ingress.a2a_push_callback("wf_p24", _artifact_body("t1", RESULT),
                                        skill="triage.score", x_a2a_notification_token="")
        return await ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_FAILED"),
                                               skill="triage.score", x_a2a_notification_token="")

    asyncio.run(scenario())
    assert _fresh_ingress.signals == [
        ("wf_p24", StudyWorkflow.skill_completed, {"taskId": "t1", "failed": True})]
    assert ingress._PUSH_PARTS == {}  # failure path also reclaims the buffer


def test_completed_without_artifact_is_a_failure(_fresh_ingress):
    """A COMPLETED task whose artifact half was lost (the sender never retries a POST) has no
    result to relay: report failure so the workflow re-runs the skill instead of hanging."""
    async def scenario():
        return await ingress.a2a_push_callback("wf_p24",
                                               _status_body("t9", "TASK_STATE_COMPLETED"),
                                               skill="triage.score", x_a2a_notification_token="")

    asyncio.run(scenario())
    assert _fresh_ingress.signals == [
        ("wf_p24", StudyWorkflow.skill_completed, {"taskId": "t9", "failed": True})]


# A contract-valid triage.score output (integer fields arrive as floats via protobuf Struct;
# Draft 2020-12 accepts integral floats as `integer`).
VALID_TRIAGE = {
    "schemaVersion": "1.0.0", "workflowId": "wf_p24", "priorityScore": 88,
    "priorityTier": "URGENT", "agentVersion": "0.1.0", "computedAt": "2026-07-09T00:00:00Z",
}


def test_valid_result_passes_ingress_revalidation(_fresh_ingress):
    async def scenario():
        await ingress.a2a_push_callback("wf_p24", _artifact_body("t1", VALID_TRIAGE),
                                        skill="triage.score", x_a2a_notification_token="")
        await ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_COMPLETED"),
                                        skill="triage.score", x_a2a_notification_token="")

    asyncio.run(scenario())
    (wf, sig, event), = _fresh_ingress.signals
    assert event["taskId"] == "t1" and "failed" not in event
    assert event["result"]["priorityTier"] == "URGENT"


def test_nonconforming_result_is_relayed_as_failure(_fresh_ingress):
    """The endpoint may be reachable without the token, so a delivered result that violates the
    skill's output contract (forged or agent bug) must not enter workflow state as a result."""
    async def scenario():
        await ingress.a2a_push_callback("wf_p24", _artifact_body("t1", RESULT),  # missing fields
                                        skill="triage.score", x_a2a_notification_token="")
        await ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_COMPLETED"),
                                        skill="triage.score", x_a2a_notification_token="")

    asyncio.run(scenario())
    assert _fresh_ingress.signals == [
        ("wf_p24", StudyWorkflow.skill_completed, {"taskId": "t1", "failed": True})]


def test_push_parts_buffer_is_size_capped(_fresh_ingress, monkeypatch):
    """Artifact-only POSTs with unique taskIds (orphans — or a memory-DoS on the tokenless dev
    posture) must not grow the buffer without bound: oldest entries are evicted."""
    monkeypatch.setattr(ingress, "_PUSH_PARTS_CAP", 5)

    async def scenario():
        for i in range(9):
            await ingress.a2a_push_callback("wf_p24", _artifact_body(f"t{i}", RESULT),
                                            skill="triage.score", x_a2a_notification_token="")

    asyncio.run(scenario())
    assert len(ingress._PUSH_PARTS) == 5
    assert set(ingress._PUSH_PARTS) == {"t4", "t5", "t6", "t7", "t8"}  # oldest evicted first


def test_bad_token_is_rejected(_fresh_ingress, monkeypatch):
    monkeypatch.setattr(ingress, "A2A_CALLBACK_TOKEN", "expected")

    async def scenario():
        await ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_COMPLETED"),
                                        skill="triage.score", x_a2a_notification_token="wrong")

    with pytest.raises(HTTPException) as err:
        asyncio.run(scenario())
    assert err.value.status_code == 401
    assert _fresh_ingress.signals == []


def test_unparseable_body_is_422_not_500(_fresh_ingress):
    async def scenario():
        # Structurally impossible StreamResponse (proto ParseError); softer garbage like a
        # wrong-typed `task` string parses to an empty event and is simply ignored.
        await ingress.a2a_push_callback("wf_p24", {"statusUpdate": 5},
                                        skill="triage.score", x_a2a_notification_token="")

    with pytest.raises(HTTPException) as err:
        asyncio.run(scenario())
    assert err.value.status_code == 422


def test_soft_garbage_degrades_to_ignored(_fresh_ingress):
    async def scenario():
        return await ingress.a2a_push_callback("wf_p24", {"task": "not-an-object"},
                                               skill="triage.score", x_a2a_notification_token="")

    assert asyncio.run(scenario()) == {"ignored": "non-terminal event"}
    assert _fresh_ingress.signals == []


# ---- #196: the receiver before any skill uses push mode ------------------------------

def test_a_callback_that_names_no_skill_is_refused(_fresh_ingress):
    """Every callback URL start_agent_skill_activity mints names its skill. Without one the result
    could not be checked against a contract, so it was relayed unchecked: refuse it instead."""
    for body in (_artifact_body("t1", VALID_TRIAGE), _status_body("t1", "TASK_STATE_COMPLETED")):
        with pytest.raises(HTTPException) as err:
            asyncio.run(ingress.a2a_push_callback("wf_p24", body, skill="",
                                                  x_a2a_notification_token=""))
        assert err.value.status_code == 422
        assert err.value.detail == "push callback names no skill"
    assert ingress._PUSH_PARTS == {}
    assert _fresh_ingress.signals == []


@pytest.mark.parametrize("contract_accepts_anything", [False, True])
@pytest.mark.parametrize("data", [[1, 2], "text", 5, None, 0, "", []])
def test_a_result_that_is_not_an_object_is_relayed_as_failure(_fresh_ingress, monkeypatch, data,
                                                               contract_accepts_anything):
    """The parser passes a data part through whatever its type. The workflow reads a result with
    .get(): a list, string or number would raise there on every retry, and a null, 0, "" or []
    would arrive as an empty result no contract checked. Refused even where a skill's contract
    would let it through."""
    if contract_accepts_anything:
        monkeypatch.setattr(ingress, "validate_skill_output", lambda skill, out: None)

    async def scenario():
        await ingress.a2a_push_callback("wf_p24", _artifact_body("t1", data),
                                        skill="triage.score", x_a2a_notification_token="")
        await ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_COMPLETED"),
                                        skill="triage.score", x_a2a_notification_token="")

    asyncio.run(scenario())
    assert _fresh_ingress.signals == [
        ("wf_p24", StudyWorkflow.skill_completed, {"taskId": "t1", "failed": True})]


def test_one_task_stops_growing_at_its_part_cap(_fresh_ingress):
    """The buffer's cap counts tasks, so repeated artifact POSTs for ONE taskId grew its list
    without limit."""
    cap = ingress._PUSH_PARTS_PER_TASK

    async def post(n_parts: int):
        body = _artifact_body("t1", VALID_TRIAGE)
        body["artifactUpdate"]["artifact"]["parts"] = [{"data": VALID_TRIAGE}] * n_parts
        return await ingress.a2a_push_callback("wf_p24", body, skill="triage.score",
                                               x_a2a_notification_token="")

    for _ in range(cap):
        assert asyncio.run(post(1)) == {"buffered": "t1"}
    with pytest.raises(HTTPException) as err:
        asyncio.run(post(1))
    assert err.value.status_code == 413
    assert len(ingress._PUSH_PARTS["t1"]) == cap
    ingress._PUSH_PARTS.clear()
    with pytest.raises(HTTPException) as err:  # one POST carrying more than the cap
        asyncio.run(post(cap + 1))
    assert err.value.status_code == 413
    assert ingress._PUSH_PARTS == {}


def test_a_buffer_cap_of_zero_is_read_as_one(_fresh_ingress, monkeypatch):
    """A2A_PUSH_BUFFER_CAP=0 left the eviction loop calling next() on an empty dict."""
    monkeypatch.setenv("A2A_PUSH_BUFFER_CAP", "0")
    monkeypatch.setattr(ingress, "_PUSH_PARTS_CAP", ingress._push_buffer_cap())

    async def scenario():
        for task in ("t1", "t2"):
            await ingress.a2a_push_callback("wf_p24", _artifact_body(task, VALID_TRIAGE),
                                            skill="triage.score", x_a2a_notification_token="")

    asyncio.run(scenario())
    assert list(ingress._PUSH_PARTS) == ["t2"]


def test_the_right_token_is_accepted_and_the_check_is_constant_time(_fresh_ingress, monkeypatch):
    monkeypatch.setattr(ingress, "A2A_CALLBACK_TOKEN", "expected")
    compared = []
    real = ingress.hmac.compare_digest
    monkeypatch.setattr(ingress.hmac, "compare_digest",
                        lambda a, b: compared.append(1) or real(a, b))
    out = asyncio.run(ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_WORKING"),
                                                skill="triage.score",
                                                x_a2a_notification_token="expected"))
    assert out == {"ignored": "non-terminal event"}
    assert compared == [1]


def test_the_default_callback_host_is_the_compose_service_that_serves_the_ingress(monkeypatch):
    """No compose service is named `ingress`; `orchestrator` runs the ingress on 8090."""
    import yaml
    from orchestrator import state
    monkeypatch.delenv("INGRESS_CALLBACK_BASE_URL", raising=False)
    assert state.callback_base_url() == "http://orchestrator:8090"
    compose_file = Path(__file__).resolve().parents[2] / "docker-compose.yml"
    compose = yaml.safe_load(compose_file.read_text())
    service = compose["services"]["orchestrator"]
    assert "uvicorn orchestrator.ingress:app" in " ".join(service["command"])
    assert "--port 8090" in " ".join(service["command"])
    assert "ingress" not in compose["services"]


# ---- workflow signal handler (pure unit) ------------------------------------------

def test_skill_completed_signal_is_first_write_wins():
    """A duplicated terminal can deliver both signals in ONE workflow activation (before the
    waiter wakes): the second — a synthesized failure from an empty re-popped buffer — must not
    overwrite the good result."""
    wf = StudyWorkflow()
    wf.skill_completed({"taskId": "t1", "result": {"a": 1}})
    wf.skill_completed({"taskId": "t1", "failed": True})  # late duplicate: ignored
    assert wf._skill_results == {"t1": {"a": 1}}
    wf.skill_completed({"taskId": "t2", "failed": True})
    assert wf._skill_results["t2"] == {"__failed__": True}
    wf.skill_completed({})  # no taskId -> ignored
    assert set(wf._skill_results) == {"t1", "t2"}


def test_skill_completed_buffer_is_size_capped():
    """Orphaned taskIds (an activity retry's duplicate task) are never awaited or popped, so the
    handler evicts oldest-first at PUSH_RESULT_CAP instead of growing workflow state forever."""
    from orchestrator.workflow import PUSH_RESULT_CAP
    wf = StudyWorkflow()
    for i in range(PUSH_RESULT_CAP + 3):
        wf.skill_completed({"taskId": f"t{i}", "result": {"i": i}})
    assert len(wf._skill_results) == PUSH_RESULT_CAP
    assert "t0" not in wf._skill_results and f"t{PUSH_RESULT_CAP + 2}" in wf._skill_results


# ---- _call_push on the real Temporal test server -----------------------------------

@activity.defn(name="start_agent_skill_activity")
async def mock_start_agent(agent: str, skill_id: str, payload: dict, workflow_id: str) -> str:
    return "task-99"


@workflow.defn(sandboxed=False)  # the sandbox forbids subclassing a proxied workflow class
class _PushProbeWorkflow(StudyWorkflow):
    """Test-only workflow: runs exactly one push-mode skill call and returns its result."""

    @workflow.run
    async def run(self, args: list) -> dict:  # type: ignore[override]
        agent, skill_id, payload = args
        return await self._call_push(agent, skill_id, payload)


def test_call_push_waits_for_the_callback_signal():
    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[_PushProbeWorkflow],
                              activities=[mock_start_agent]):
                handle = await env.client.start_workflow(
                    _PushProbeWorkflow.run, ["worklist-triage", "triage.score", {"p": 1}],
                    id="wf_push_probe", task_queue=TASK_QUEUE,
                )
                # The workflow is parked on wait_condition until the callback relay signals it.
                await asyncio.sleep(0.2)
                await handle.signal(StudyWorkflow.skill_completed,
                                    {"taskId": "task-99", "result": RESULT})
                return await handle.result()

    assert asyncio.run(scenario()) == RESULT


def _minting_start_agent():
    """Mock ACT_START_AGENT that mints a fresh taskId per call, like the real agent does."""
    count = {"n": 0}

    @activity.defn(name="start_agent_skill_activity")
    async def start(agent: str, skill_id: str, payload: dict, workflow_id: str) -> str:
        count["n"] += 1
        return f"task-{count['n']}"

    return start


def test_call_push_rethrows_a_failed_attempt_then_succeeds():
    """A failed callback re-runs the skill (fresh agent task); the retry's result is returned.
    Signals are sent up-front — the handler stores early arrivals, so no timing race."""
    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[_PushProbeWorkflow],
                              activities=[_minting_start_agent()]):
                handle = await env.client.start_workflow(
                    _PushProbeWorkflow.run, ["worklist-triage", "triage.score", {"p": 1}],
                    id="wf_push_retry", task_queue=TASK_QUEUE,
                )
                await handle.signal(StudyWorkflow.skill_completed,
                                    {"taskId": "task-1", "failed": True})
                await handle.signal(StudyWorkflow.skill_completed,
                                    {"taskId": "task-2", "result": RESULT})
                return await handle.result()

    assert asyncio.run(scenario()) == RESULT


def test_call_push_exhausts_attempts_and_fails_the_workflow_cleanly():
    """No callback ever arrives (every POST lost): each attempt's wait times out, and after
    PUSH_SKILL_ATTEMPTS the workflow FAILS with ApplicationError — the regression here was a
    plain RuntimeError, which is not a Temporal failure exception and left the workflow RUNNING
    in a hot workflow-task retry loop forever (wedged, never escalating, never archiving)."""
    from temporalio.client import WorkflowFailureError
    from temporalio.exceptions import ApplicationError

    async def scenario():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(env.client, task_queue=TASK_QUEUE, workflows=[_PushProbeWorkflow],
                              activities=[_minting_start_agent()]):
                handle = await env.client.start_workflow(
                    _PushProbeWorkflow.run, ["worklist-triage", "triage.score", {"p": 1}],
                    id="wf_push_exhaust", task_queue=TASK_QUEUE,
                )
                return await handle.result()

    with pytest.raises(WorkflowFailureError) as err:
        asyncio.run(scenario())
    assert isinstance(err.value.cause, ApplicationError)
    assert err.value.cause.type == "PushSkillError"


# ---- #196: the token, the skill name and the size of what is buffered ---------------------

def test_a_non_ascii_token_is_refused_rather_than_crashing_the_check(_fresh_ingress, monkeypatch):
    """hmac.compare_digest raises TypeError on str holding a non-ASCII character, which would have
    answered an accented junk header with a 500 instead of a 401."""
    monkeypatch.setattr(ingress, "A2A_CALLBACK_TOKEN", "expected")
    with pytest.raises(HTTPException) as err:
        asyncio.run(ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_COMPLETED"),
                                              skill="triage.score",
                                              x_a2a_notification_token="pásswörd"))
    assert err.value.status_code == 401
    assert _fresh_ingress.signals == []


@pytest.mark.parametrize("skill", ["../escalation-policy", "triage.unknown", "TRIAGE.SCORE"])
def test_a_skill_no_card_declares_is_refused(_fresh_ingress, skill):
    """The skill in the URL picks the contract the result is checked against. A name no card
    declares, or a path out of contracts/skills, would let the sender choose it."""
    for body in (_artifact_body("t1", VALID_TRIAGE), _status_body("t1", "TASK_STATE_COMPLETED")):
        with pytest.raises(HTTPException) as err:
            asyncio.run(ingress.a2a_push_callback("wf_p24", body, skill=skill,
                                                  x_a2a_notification_token=""))
        assert err.value.status_code == 422
    assert ingress._PUSH_PARTS == {}
    assert _fresh_ingress.signals == []


def test_every_skill_a_card_declares_is_accepted(_fresh_ingress):
    assert {"triage.score", "impression.generate", "comms.dispatch"} <= ingress._card_skills()
    for skill in sorted(ingress._card_skills()):
        out = asyncio.run(ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_WORKING"),
                                                    skill=skill, x_a2a_notification_token=""))
        assert out == {"ignored": "non-terminal event"}


def test_one_task_stops_growing_at_its_byte_cap(_fresh_ingress, monkeypatch):
    """The part cap alone let eight large parts in, one POST at a time, for every task held."""
    part = {"text": "x" * 120}
    size = len(ingress.json.dumps([{"data": part}]))
    monkeypatch.setattr(ingress, "_PUSH_BODY_MAX_BYTES", 2 * size)

    async def post():
        await ingress.a2a_push_callback("wf_p24", _artifact_body("t1", part),
                                        skill="triage.score", x_a2a_notification_token="")

    asyncio.run(post())
    asyncio.run(post())
    with pytest.raises(HTTPException) as err:
        asyncio.run(post())
    assert err.value.status_code == 413
    assert len(ingress._PUSH_PARTS["t1"]) == 2
    assert ingress._PUSH_BYTES["t1"] <= 2 * size
    asyncio.run(ingress.a2a_push_callback("wf_p24", _status_body("t1", "TASK_STATE_FAILED"),
                                          skill="triage.score", x_a2a_notification_token=""))
    assert ingress._PUSH_PARTS == {} and ingress._PUSH_BYTES == {}


def test_an_evicted_task_takes_its_byte_count_with_it(_fresh_ingress, monkeypatch):
    monkeypatch.setattr(ingress, "_PUSH_PARTS_CAP", 1)

    async def scenario():
        for task in ("t1", "t2"):
            await ingress.a2a_push_callback("wf_p24", _artifact_body(task, VALID_TRIAGE),
                                            skill="triage.score", x_a2a_notification_token="")

    asyncio.run(scenario())
    assert list(ingress._PUSH_PARTS) == ["t2"]
    assert list(ingress._PUSH_BYTES) == ["t2"]


def _post(path: str, content, headers=None):
    import httpx

    async def go():
        transport = httpx.ASGITransport(app=ingress.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ingress.test") as client:
            return await client.post(path, content=content() if callable(content) else content,
                                     headers=headers or {})
    return asyncio.run(go())


_PUSH_PATH = "/callbacks/a2a/wf_p24?skill=triage.score"


def test_a_callback_over_the_size_cap_is_refused(_fresh_ingress):
    big = b'{"pad": "' + b"x" * ingress._PUSH_BODY_MAX_BYTES + b'"}'
    response = _post(_PUSH_PATH, big, {"content-type": "application/json"})
    assert response.status_code == 413
    assert _fresh_ingress.signals == [] and ingress._PUSH_PARTS == {}


def test_a_callback_over_the_size_cap_without_a_length_is_refused_too(_fresh_ingress):
    async def chunks():
        for _ in range(5):
            yield b" " * (ingress._PUSH_BODY_MAX_BYTES // 4)

    response = _post(_PUSH_PATH, chunks, {"content-type": "application/json"})
    assert response.status_code == 413
    assert _fresh_ingress.signals == []


def _through_the_size_guard(headers, messages):
    """The size guard alone, as the server runs it: the messages it read, what it sent, and the
    body it handed on, if it handed one on."""
    read, sent, handed_on = [], [], []

    async def receive():
        read.append(messages[len(read)])
        return read[-1]

    async def send(message):
        sent.append(message)

    async def receiver(scope, receive, send):
        handed_on.append((await receive())["body"])

    scope = {"type": "http", "method": "POST", "path": "/callbacks/a2a/wf_p24", "headers": headers}
    asyncio.run(ingress._PushBodyCap(receiver)(scope, receive, send))
    return read, sent, handed_on


def test_a_callback_that_declares_more_than_the_cap_is_refused_before_any_of_it_is_read():
    length = str(ingress._PUSH_BODY_MAX_BYTES + 1).encode()
    read, sent, handed_on = _through_the_size_guard(
        [(b"content-length", length)], [{"type": "http.request", "body": b"{}", "more_body": False}])
    assert read == [] and handed_on == []
    assert sent[0]["status"] == 413


def test_a_callback_whose_client_goes_away_is_not_handed_on():
    read, sent, handed_on = _through_the_size_guard([], [
        {"type": "http.request", "body": b'{"statusUpdate": {"taskId": "t1"', "more_body": True},
        {"type": "http.disconnect"}])
    assert len(read) == 2 and handed_on == [] and sent == []


def test_a_callback_sent_in_pieces_is_handed_on_whole():
    read, sent, handed_on = _through_the_size_guard([], [
        {"type": "http.request", "body": b'{"a": ', "more_body": True},
        {"type": "http.request", "body": b'1}', "more_body": False}])
    assert handed_on == [b'{"a": 1}'] and sent == []


def test_a_callback_under_the_size_cap_reaches_the_receiver(_fresh_ingress):
    body = ingress.json.dumps(_status_body("t1", "TASK_STATE_WORKING")).encode()
    response = _post(_PUSH_PATH, body, {"content-type": "application/json"})
    assert response.status_code == 202
    assert response.json() == {"ignored": "non-terminal event"}


def test_the_size_guard_leaves_every_other_path_alone(_fresh_ingress):
    big = b'{"pad": "' + b"x" * ingress._PUSH_BODY_MAX_BYTES + b'"}'
    response = _post("/webhooks/orthanc", big, {"content-type": "application/json"})
    assert response.status_code != 413


def test_the_module_reads_its_buffer_cap_through_the_clamp():
    """A cap of 0 in the environment is read as 1 where the module sets its cap at import, not
    only where a test calls the helper."""
    import os
    import subprocess
    import sys
    out = subprocess.run(
        [sys.executable, "-c", "from orchestrator import ingress; print(ingress._PUSH_PARTS_CAP)"],
        cwd=Path(__file__).resolve().parents[2], env={**os.environ, "A2A_PUSH_BUFFER_CAP": "0"},
        capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "1"
