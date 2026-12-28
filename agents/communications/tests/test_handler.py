"""comms skills: #17 channel routing, #29's rung pass-through, and the real #52 closed loop.

The closed loop is the whole point of this agent: a critical finding produces a Communication (we
told someone) and a Task (did they acknowledge), and an unanswered Task escalates to on-call. These
drive it end to end against in-memory ledger/fhir2 doubles, so the state that ends up in the ledger
is what is asserted -- not just the shape of the reply.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
from jsonschema import Draft202012Validator

import handler
import tools
from handler import handle
from radagent_common import paths
from radagent_common.comms_ledger import (
    ESCALATION_NOBODY_PAGED,
    ESCALATION_PAGED,
    escalation_outcome,
    finding_to_show,
)
from radagent_common.fhir_models import Meta, TaskStatus
from radagent_common.validation import validate_skill_output

from fakes import FakeFhir2, FakeLedger

SAMPLE_CONTEXT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_test",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc", "modality": "CT"},
    "patient": {"fhirPatientId": "Patient/1"},
    "order": {"fhirServiceRequestId": "ServiceRequest/sr-1"},
    "meta": {"traceId": "t", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
}

ESCALATION_RUNG = {
    "level": 2, "targetRole": "on-call-radiologist", "channels": ["pager", "sms"],
    "urgency": "critical", "attempt": 1,
    "reason": "sign-off gate timed out awaiting radiologist",
}

CRITICAL = {"criticalFlags": [{"label": "aortic dissection", "severity": "critical"}]}
KEY = "6f1c2d3e-0000-4000-8000-000000000001/1"     # one dispatch, as the workflow names it (#232)


@pytest.fixture(autouse=True)
def stores(monkeypatch, tmp_path):
    """Every test gets fresh doubles; no test ever reaches a real fhir2 or ledger.

    Routing is pinned to a hermetic table too (via _routing_table below): the no-requester and
    escalate paths read the routing config on every call, so without the pin these tests would
    read the shipped clinical YAML -- or whatever SPECIALTY_ROUTING_PATH happens to be set to in
    the developer's shell -- and a legitimate table edit could break tests about unrelated
    behaviour. SAMPLE_CONTEXT matches no rule in the pinned table, so non-#58 tests see the
    pre-#58 unnarrowed search; the #58 tests re-point the table per test."""
    _routing_table(monkeypatch, tmp_path, "any-on-call")
    fhir, ledger = FakeFhir2(), FakeLedger()
    handler._FHIR, handler._LEDGER = fhir, ledger
    yield fhir, ledger
    handler._FHIR = handler._LEDGER = None


def _input_validator(skill_id: str) -> Draft202012Validator:
    """The skill's $defs/input schema. Nothing validates skill INPUTS in the pipeline yet -- these
    tests are what keep the input schemas honest until it does."""
    schema = json.loads(paths.skill_schema(skill_id).read_text())
    return Draft202012Validator(schema["$defs"]["input"])


def test_dispatch_input_schema_admits_the_payloads_the_orchestrator_sends():
    """The input schema is additionalProperties:false, so every key the orchestrator actually
    sends must be declared -- including the #29 `escalation` slice."""
    v = _input_validator("comms.dispatch")
    v.validate({"studyContext": SAMPLE_CONTEXT})
    v.validate({"studyContext": SAMPLE_CONTEXT, "escalation": ESCALATION_RUNG})
    v.validate({
        "studyContext": SAMPLE_CONTEXT,
        "dispatchKey": KEY,
        "report": {"diagnosticReportId": "DiagnosticReport/1"},
        "impression": {"criticalFlags": []},
        "verification": {"verificationStatus": "PASS"},
        "signoffOutcome": "ACKNOWLEDGED",
    })
    v.validate({"studyContext": SAMPLE_CONTEXT, "signoffOutcome": "ABANDONED"})
    assert not v.is_valid({"studyContext": SAMPLE_CONTEXT, "signoffOutcome": "maybe"})


# --- routine: no ack clock ------------------------------------------------------------

async def test_routine_result_posts_to_the_inbox_and_opens_no_ack_clock(stores):
    """A normal study is not a critical result. Opening an ack clock on it is how alert fatigue
    starts -- and it would put a physician on a 60-minute timer for a clean chest X-ray."""
    _, ledger = stores
    out = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT})
    validate_skill_output("comms.dispatch", out)

    assert out["dispatchStatus"] == "SENT"
    assert out["acrCategory"] == "None"
    assert [c["channel"] for c in out["channelResults"]] == ["ehr-inbox"]
    assert "taskId" not in out                      # no clock
    assert ledger.communications == {} and ledger.tasks == {}   # nothing written


# --- critical: the closed loop --------------------------------------------------------

async def test_critical_finding_records_a_communication_and_opens_the_ack_clock(stores):
    fhir, ledger = stores
    out = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    validate_skill_output("comms.dispatch", out)

    assert out["acrCategory"] == "Cat1"
    assert [c["channel"] for c in out["channelResults"]] == ["ehr-inbox", "oncall-pager"]
    assert out["recipient"] == "Practitioner/dr-order"       # the ordering physician
    assert fhir.orders_read == ["ServiceRequest/sr-1"]

    # The Communication says what we told, and about which order.
    comm = ledger.communications[out["communicationId"]]
    assert comm.subject.reference == "Patient/1"
    assert comm.basedOn[0].reference == "ServiceRequest/sr-1"
    assert comm.recipient[0].reference == "Practitioner/dr-order"
    assert comm.finding_summary == "aortic dissection"

    # The Task is the open loop: it points AT that Communication and is owned by the recipient.
    task = ledger.tasks[out["taskId"]]
    assert task.focus.reference == f"Communication/{comm.id}"
    assert task.owner.reference == "Practitioner/dr-order"
    assert task.status is TaskStatus.REQUESTED
    # Cat1 = contact within 60 minutes.
    assert task.restriction.period.end - task.restriction.period.start == timedelta(minutes=60)
    assert out["deadline"] == task.restriction.period.end.isoformat()


async def test_failed_verification_is_cat2_with_the_slower_clock(stores):
    _, ledger = stores
    out = await handle("comms.dispatch", {
        "studyContext": SAMPLE_CONTEXT,
        "verification": {"verificationStatus": "FAIL", "requiresHumanReview": True},
    })
    validate_skill_output("comms.dispatch", out)
    assert out["acrCategory"] == "Cat2"
    task = ledger.tasks[out["taskId"]]
    assert task.restriction.period.end - task.restriction.period.start == timedelta(minutes=1440)


@pytest.mark.parametrize("outcome, category, pairs", [
    ("ACKNOWLEDGED", "None", 0), ("ABANDONED", "Cat2", 1), (None, "Cat2", 1)])
async def test_a_warning_about_the_report_itself_follows_how_the_hold_ended(
        stores, outcome, category, pairs):
    """#230: once a radiologist has released it, the physician gets the report and nothing to
    acknowledge. When nobody answered, or the caller does not say, it goes out as before."""
    _, ledger = stores
    out = await handle("comms.dispatch", {
        "studyContext": SAMPLE_CONTEXT,
        "verification": {"verificationStatus": "WARN", "requiresHumanReview": True, "issues": [
            {"ruleId": "impression-section-present", "severity": "WARN", "message": "no impression"}]},
        **({"signoffOutcome": outcome} if outcome else {})})
    validate_skill_output("comms.dispatch", out)
    assert out["dispatchStatus"] == "SENT" and out["acrCategory"] == category
    assert len(ledger.communications) == len(ledger.tasks) == pairs


async def test_no_requester_falls_back_to_on_call_rather_than_dropping_it(stores):
    """A study ingested with an unresolved order (#11) has no requester. A critical finding with
    nobody to tell must not be silently dropped."""
    fhir, ledger = stores
    fhir.requester = None
    out = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    validate_skill_output("comms.dispatch", out)
    assert out["dispatchStatus"] == "SENT"
    assert out["recipient"] == "Practitioner/dr-oncall"


async def test_nobody_to_tell_reports_skipped_not_sent(stores):
    """No requester AND no on-call. SENT would claim a page that never happened -- and a claimed
    page is worse than an admitted failure, because nobody goes looking for it."""
    fhir, ledger = stores
    fhir.requester = None
    ledger.on_call = None
    out = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    validate_skill_output("comms.dispatch", out)
    assert out["dispatchStatus"] == "SKIPPED"
    assert out["channelResults"] == []
    assert ledger.communications == {}       # nothing recorded, because nothing was sent


# --- the OTHER gate: #29's sign-off rung ----------------------------------------------

async def test_signoff_rung_says_no_page_went_out_and_opens_NO_ack_clock(stores):
    """#29's ladder pages the radiologist whose SIGNED report sits at the verification hold.
    The ladder owns its own cadence, so a Communication/Task here would put the same human on
    two clocks at once. No channel is connected, so nobody got the page and the answer has to say
    so: it said SENT for every channel (#227)."""
    _, ledger = stores
    payload = {"studyContext": SAMPLE_CONTEXT, "escalation": ESCALATION_RUNG}
    _input_validator("comms.dispatch").validate(payload)
    out = await handle("comms.dispatch", payload)
    validate_skill_output("comms.dispatch", out)

    assert out["dispatchStatus"] == "SKIPPED"
    assert [(c["channel"], c["status"]) for c in out["channelResults"]] == [
        ("pager", "SKIPPED"), ("sms", "SKIPPED")]
    assert "taskId" not in out
    assert ledger.communications == {} and ledger.tasks == {}   # no ack loop opened


async def test_the_follow_up_reminder_says_no_page_went_out(stores):
    """The #139 reminder takes the ladder's path (orchestrator/workflow.py), so it reaches nobody
    either (#227)."""
    payload = {"studyContext": SAMPLE_CONTEXT, "escalation": {
        "level": 1, "targetRole": "ordering-physician", "channels": ["in-app"],
        "urgency": "urgent", "attempt": 1, "reason": "no follow-up was recorded (#139)"}}
    _input_validator("comms.dispatch").validate(payload)
    out = await handle("comms.dispatch", payload)
    validate_skill_output("comms.dispatch", out)

    assert out["dispatchStatus"] == "SKIPPED"
    assert out["channelResults"] == [{"channel": "in-app", "status": "SKIPPED"}]


# --- comms.checkAck -------------------------------------------------------------------

async def test_check_ack_reports_pending_before_the_deadline(stores):
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    out = await handle("comms.checkAck",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.checkAck", out)
    assert out["ackStatus"] == "REQUESTED"
    assert out["overdue"] is False


async def test_check_ack_reports_overdue_once_the_deadline_passes(stores):
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    task = ledger.tasks[sent["taskId"]]
    task.restriction.period.end = datetime.now(tz=timezone.utc) - timedelta(minutes=1)

    out = await handle("comms.checkAck",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.checkAck", out)
    assert out["ackStatus"] == "OVERDUE"
    assert out["overdue"] is True


async def test_an_acknowledged_task_is_never_overdue(stores):
    """A physician who acknowledged is done, deadline or not. Reporting OVERDUE here would
    escalate a result that already landed."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    task = ledger.tasks[sent["taskId"]]
    task.status = TaskStatus.COMPLETED
    task.restriction.period.end = datetime.now(tz=timezone.utc) - timedelta(minutes=1)

    out = await handle("comms.checkAck",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.checkAck", out)
    assert out["ackStatus"] == "COMPLETED"
    assert out["overdue"] is False
    assert "disposition" not in out                  # acknowledged without an answer


@pytest.mark.parametrize("status, note, answer", [
    (TaskStatus.COMPLETED, "acknowledged by Dr A (uuid-a); disposition: patient-contacted",
     "patient-contacted"),
    # The contract has no room for this text, and an acknowledgement must never fail over it.
    (TaskStatus.COMPLETED, "acknowledged by Dr A (uuid-a); disposition: Call back at 5", None),
    # Late, after the escalation: the Task stays FAILED, so it does not read as acknowledged.
    (TaskStatus.FAILED, "late acknowledgement by Dr A (uuid-a); disposition: patient-contacted",
     None),
])
async def test_check_ack_returns_what_the_acknowledger_answered(stores, status, note, answer):
    """#139: the follow-up check reads it."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    task = ledger.tasks[sent["taskId"]]
    task.status, task.note = status, [{"text": note}]

    out = await handle("comms.checkAck",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.checkAck", out)
    assert out.get("disposition") == answer


# --- comms.checkAck on the last Task of the loop (failIfOverdue) ----------------------

async def _sent_and_overdue(ledger) -> str:
    """A dispatched critical result whose deadline has passed. Returns its ack Task's id."""
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    ledger.tasks[sent["taskId"]].restriction.period.end = (
        datetime.now(tz=timezone.utc) - timedelta(minutes=1))
    return sent["taskId"]


async def _check(task_id: str, **extra) -> dict:
    payload = {"studyContext": SAMPLE_CONTEXT, "taskId": task_id, **extra}
    _input_validator("comms.checkAck").validate(payload)
    out = await handle("comms.checkAck", payload)
    validate_skill_output("comms.checkAck", out)
    return out


async def test_the_last_check_records_the_miss_on_the_task_and_pages_nobody(stores):
    """Without it the Task stays `requested` for good: no escalation follows that would fail it."""
    _, ledger = stores
    task_id = await _sent_and_overdue(ledger)

    out = await _check(task_id, failIfOverdue=True)
    assert (out["ackStatus"], out["overdue"]) == ("OVERDUE", True)
    task = ledger.tasks[task_id]
    assert task.status is TaskStatus.FAILED
    assert escalation_outcome(task) == ESCALATION_NOBODY_PAGED
    assert len(ledger.communications) == 1 and len(ledger.tasks) == 1
    assert ledger.on_call_searches == []

    assert (await _check(task_id, failIfOverdue=True))["ackStatus"] == "OVERDUE"  # Temporal retries
    assert ledger.tasks[task_id] == task                                          # no second write


@pytest.mark.parametrize("overdue, acknowledged, flag, status", [
    (True, False, {}, "OVERDUE"),                         # every check before the last one
    (True, False, {"failIfOverdue": False}, "OVERDUE"),
    (False, False, {"failIfOverdue": True}, "REQUESTED"),
    (True, True, {"failIfOverdue": True}, "COMPLETED"),
])
async def test_a_check_otherwise_only_reads(stores, overdue, acknowledged, flag, status):
    _, ledger = stores
    task_id = await _sent_and_overdue(ledger)
    if not overdue:
        ledger.tasks[task_id].restriction.period.end = (
            datetime.now(tz=timezone.utc) + timedelta(minutes=1))
    if acknowledged:
        ledger.acknowledge(task_id)
    before = ledger.tasks[task_id].model_copy(deep=True)
    assert (await _check(task_id, **flag))["ackStatus"] == status
    assert ledger.tasks[task_id] == before


async def test_an_ack_that_lands_during_the_last_check_is_kept_and_reported(stores):
    """#199, #208: acknowledged after the check read the Task and before it wrote. The write is
    refused, and the answer is what the ledger says now, so the study is archived as acknowledged."""
    _, ledger = stores
    task_id = await _sent_and_overdue(ledger)
    ledger.before_next_write = lambda: ledger.acknowledge(task_id)
    out = await _check(task_id, failIfOverdue=True)
    assert (out["ackStatus"], out["overdue"]) == ("COMPLETED", False)
    assert ledger.tasks[task_id].status is TaskStatus.COMPLETED
    assert escalation_outcome(ledger.tasks[task_id]) is None


async def test_the_last_check_keeps_what_an_escalation_recorded(stores):
    """A Task whose escalation paged on-call must not turn into `nobody-paged`: the ack page would
    tell the physician that nobody else has been paged about this result."""
    _, ledger = stores
    task_id = await _sent_and_overdue(ledger)
    await handle("comms.escalate", {"studyContext": SAMPLE_CONTEXT, "taskId": task_id})
    await _check(task_id, failIfOverdue=True)
    assert escalation_outcome(ledger.tasks[task_id]) == ESCALATION_PAGED


# --- comms.escalate -------------------------------------------------------------------

async def test_escalate_fails_the_open_loop_and_opens_a_new_one_on_call(stores):
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", out)

    assert out["escalated"] is True
    # The original loop is closed as FAILED -- the audit fact a chart review needs: this
    # notification was never acknowledged by the person it was sent to.
    assert ledger.tasks[sent["taskId"]].status is TaskStatus.FAILED
    # A new loop is open on the on-call provider, carrying the SAME urgency and finding.
    new_comm = ledger.communications[out["newCommunicationId"]]
    assert new_comm.recipient[0].reference == "Practitioner/dr-oncall"
    assert new_comm.category[0].coding[0].code == "Cat1"
    assert "aortic dissection" in new_comm.finding_summary
    assert new_comm.finding_summary.startswith("[ESCALATED]")
    new_task = ledger.tasks[out["newTaskId"]]
    assert new_task.owner.reference == "Practitioner/dr-oncall"
    assert new_task.status is TaskStatus.REQUESTED


async def test_an_escalated_cat2_gets_the_SHORT_window_not_another_24_hours(stores):
    """The escalation window is deliberately NOT the category's window (#52, @sunbiz).

    A Cat2 result must be communicated within 24h. If nobody acknowledges and we escalate, handing
    on-call a fresh 24h clock would mean the finding could take 48 hours to land -- the escalation
    would make the deadline WORSE. An escalated result is already late, so it runs on one short
    window regardless of category.

    This is also the fix for a dead read: _escalate used to take its window from
    payload.get("ackMinutes"), but comms.escalate's input schema admits only studyContext + taskId
    with additionalProperties false, so that read could never receive data and every escalated loop
    silently took a 60-minute fallback nobody had chosen.
    """
    _, ledger = stores
    # FAIL + requiresHumanReview -> Cat2, whose own ack window is 24 hours.
    sent = await handle("comms.dispatch", {
        "studyContext": SAMPLE_CONTEXT,
        "verification": {"verificationStatus": "FAIL", "requiresHumanReview": True, "issues": []},
    })
    assert sent["acrCategory"] == "Cat2"
    original = ledger.tasks[sent["taskId"]].restriction.period.end

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", out)
    escalated = ledger.tasks[out["newTaskId"]].restriction.period.end

    # The original clock really was the Cat2 window (~24h), and the escalated one is ~1h.
    assert original - datetime.now(timezone.utc) > timedelta(hours=20)
    assert escalated - datetime.now(timezone.utc) < timedelta(hours=2)
    assert escalated < original, "escalation must not push the deadline further out"


async def test_the_escalation_window_is_configurable(stores, monkeypatch):
    """Same knob shape as the per-category windows (CRITCOM_CAT*_ACK_TIMEOUT_MINUTES): a deployment
    that chases harder or softer sets it, rather than editing a hardcoded 60."""
    monkeypatch.setenv("CRITCOM_ESCALATION_ACK_TIMEOUT_MINUTES", "15")
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    escalated = ledger.tasks[out["newTaskId"]].restriction.period.end

    assert escalated - datetime.now(timezone.utc) < timedelta(minutes=16)


async def test_escalate_with_nobody_on_call_says_so_instead_of_claiming_success(stores):
    """An unescalatable critical result is exactly the thing a human must hear about. Returning
    escalated=true with no recipient would bury it."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    ledger.on_call = None

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", out)
    assert out["escalated"] is False
    assert "on-call" in out["reason"]
    assert ledger.tasks[sent["taskId"]].status is TaskStatus.FAILED   # still not acknowledged
    # #204: and the Task says nobody was paged, so the ack page does not say on-call was.
    assert escalation_outcome(ledger.tasks[sent["taskId"]]) == ESCALATION_NOBODY_PAGED


# --- #204: the Task the escalation failed says whether anyone was paged -------------------------

async def test_an_escalation_that_paged_on_call_says_so_on_the_failed_task(stores):
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    assert out["escalated"] is True
    assert escalation_outcome(ledger.tasks[sent["taskId"]]) == ESCALATION_PAGED
    assert ledger.tasks[sent["taskId"]].status is TaskStatus.FAILED
    assert escalation_outcome(ledger.tasks[out["newTaskId"]]) is None   # a new loop, not missed


async def test_a_retried_escalation_leaves_the_record_as_it_was(stores):
    """A retry finds the record there and does not write the Task again."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    await handle("comms.escalate", {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    after_first = ledger.tasks[sent["taskId"]].model_copy(deep=True)
    await handle("comms.escalate", {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    assert ledger.tasks[sent["taskId"]] == after_first                 # same record, same version
    assert [e.valueCode for e in after_first.extension] == [ESCALATION_PAGED]


async def test_a_late_ack_that_lands_before_the_record_is_kept_beside_it(stores):
    """The ack page writes its note on the FAILED Task between the escalation's FAILED write and
    its record. The record's write is conditional on the version read, so it is refused once, the
    Task is read again, and the note stays."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    task_id = sent["taskId"]

    def late_ack():
        task = ledger.tasks[task_id]          # FAILED stays FAILED, as complete_ack_task keeps it
        task.note = list(task.note) + [{"text": "late acknowledgement by Dr Late"}]
        task.meta = Meta(versionId=str(int(task.meta.versionId) + 1))

    def after_the_failed_write():
        ledger.before_next_write = late_ack   # lands just before the next write: the record's

    ledger.before_next_write = after_the_failed_write
    out = await handle("comms.escalate", {"studyContext": SAMPLE_CONTEXT, "taskId": task_id})

    assert out["escalated"] is True
    task = ledger.tasks[task_id]
    assert task.status is TaskStatus.FAILED
    assert [n["text"] for n in task.note] == ["late acknowledgement by Dr Late"]
    assert escalation_outcome(task) == ESCALATION_PAGED


async def test_a_record_that_cannot_be_written_never_costs_the_page(stores, monkeypatch, caplog):
    """Without the record the ack page says nothing about on-call, which is true either way."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})

    async def unreachable(task_id, outcome):
        raise RuntimeError("ledger unreachable (test-injected)")

    monkeypatch.setattr(ledger, "record_escalation_outcome", unreachable)
    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    assert out["escalated"] is True
    assert ledger.tasks[out["newTaskId"]].owner.reference == "Practitioner/dr-oncall"
    assert escalation_outcome(ledger.tasks[sent["taskId"]]) is None
    assert any("could not record paged" in r.getMessage() for r in caplog.records)


async def test_unexpected_skill_raises():
    with pytest.raises(ValueError):
        await handle("comms.sendCarrierPigeon", {"studyContext": SAMPLE_CONTEXT})


# --- #58: specialty-routed on-call paging ----------------------------------------------

NEURO_CONTEXT = {**SAMPLE_CONTEXT,
                 "study": {**SAMPLE_CONTEXT["study"], "studyDescription": "CT head w/o contrast"}}

OUT_OF_SPECIALTY = "out-of-specialty"


def _routing_table(monkeypatch, tmp_path, fallback: str):
    """A hermetic routing table: 'head' -> neuro, dial as given. The handler tests must not
    couple to the shipped table's keyword list -- that is clinical config under PI review."""
    p = tmp_path / "routing.yaml"
    p.write_text(
        'schemaVersion: "1.0.0"\n'
        f"outOfSpecialtyFallback: {fallback}\n"
        "rules:\n"
        "  - specialty: neuro\n"
        "    keywords: [head]\n"
    )
    monkeypatch.setenv("SPECIALTY_ROUTING_PATH", str(p))


def _marker_codes(comm) -> list[str]:
    return [c.code for cc in comm.category for c in cc.coding
            if c.system == "http://critcom/routing"]


async def test_on_call_fallback_pages_the_studys_own_specialty(stores, monkeypatch, tmp_path):
    """A neuro study with no requester pages NEURO call -- and the test asserts the search was
    actually narrowed, not that the right person happened to come back first."""
    _routing_table(monkeypatch, tmp_path, "any-on-call")
    fhir, ledger = stores
    fhir.requester = None
    ledger.on_call, ledger.on_call_specialty = "Practitioner/dr-neuro", "neuro"

    out = await handle("comms.dispatch", {"studyContext": NEURO_CONTEXT, "impression": CRITICAL})
    validate_skill_output("comms.dispatch", out)
    assert out["recipient"] == "Practitioner/dr-neuro"
    assert ledger.on_call_searches == ["neuro"]
    # In-specialty: the record carries no routing marker.
    assert _marker_codes(ledger.communications[out["communicationId"]]) == []


async def test_nobody_in_specialty_pages_any_on_call_and_stamps_the_record(stores, monkeypatch,
                                                                            tmp_path):
    """The any-on-call direction: someone hears it, and the Communication says it was the wrong
    someone. The marker is APPENDED -- the ACR category must stay at category[0], where readers
    (and _escalate's re-derive) take it from."""
    _routing_table(monkeypatch, tmp_path, "any-on-call")
    fhir, ledger = stores
    fhir.requester = None           # on-call fallback; the general rota is untagged

    out = await handle("comms.dispatch", {"studyContext": NEURO_CONTEXT, "impression": CRITICAL})
    validate_skill_output("comms.dispatch", out)
    assert out["dispatchStatus"] == "SENT"
    assert out["recipient"] == "Practitioner/dr-oncall"
    assert ledger.on_call_searches == ["neuro", None]      # narrowed miss, then the fallback
    comm = ledger.communications[out["communicationId"]]
    assert comm.category[0].coding[0].code == "Cat1"
    assert _marker_codes(comm) == [OUT_OF_SPECIALTY]


async def test_fallback_none_pages_nobody_and_reports_skipped(stores, monkeypatch, tmp_path):
    """The other direction of the dial: the policy says never page out of specialty, so the
    dispatch reports the miss honestly (SKIPPED, nothing written). Nothing re-pages in response
    -- under `none` the miss is only as loud as this record."""
    _routing_table(monkeypatch, tmp_path, "none")
    fhir, ledger = stores
    fhir.requester = None

    out = await handle("comms.dispatch", {"studyContext": NEURO_CONTEXT, "impression": CRITICAL})
    validate_skill_output("comms.dispatch", out)
    assert out["dispatchStatus"] == "SKIPPED"
    assert ledger.on_call_searches == ["neuro"]            # no unnarrowed second search
    assert ledger.communications == {} and ledger.tasks == {}


async def test_an_unmapped_study_searches_unnarrowed_with_no_marker(stores, monkeypatch,
                                                                    tmp_path):
    """No rule matches SAMPLE_CONTEXT (CT, no description): the search runs exactly as before
    #58 and the record carries no marker. A site with one general rota is unaffected."""
    _routing_table(monkeypatch, tmp_path, "any-on-call")
    fhir, ledger = stores
    fhir.requester = None

    out = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    assert out["recipient"] == "Practitioner/dr-oncall"
    assert ledger.on_call_searches == [None]
    assert _marker_codes(ledger.communications[out["communicationId"]]) == []


async def test_the_ordering_provider_path_never_consults_routing(stores, monkeypatch, tmp_path):
    """#58 touches ONLY the two on-call paths. With a requester on the order, the notification
    goes to them: no directory search, no marker -- whatever the study maps to."""
    _routing_table(monkeypatch, tmp_path, "any-on-call")
    _, ledger = stores

    out = await handle("comms.dispatch", {"studyContext": NEURO_CONTEXT, "impression": CRITICAL})
    assert out["recipient"] == "Practitioner/dr-order"
    assert ledger.on_call_searches == []
    assert _marker_codes(ledger.communications[out["communicationId"]]) == []


async def test_escalation_pages_the_studys_specialty_first(stores, monkeypatch, tmp_path):
    _routing_table(monkeypatch, tmp_path, "any-on-call")
    _, ledger = stores
    ledger.on_call, ledger.on_call_specialty = "Practitioner/dr-neuro", "neuro"
    sent = await handle("comms.dispatch", {"studyContext": NEURO_CONTEXT, "impression": CRITICAL})

    out = await handle("comms.escalate", {"studyContext": NEURO_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", out)
    assert out["escalated"] is True
    assert ledger.on_call_searches == ["neuro"]
    new_comm = ledger.communications[out["newCommunicationId"]]
    assert new_comm.recipient[0].reference == "Practitioner/dr-neuro"
    assert _marker_codes(new_comm) == []


async def test_escalation_out_of_specialty_stamps_the_record_and_keeps_the_category(
        stores, monkeypatch, tmp_path):
    _routing_table(monkeypatch, tmp_path, "any-on-call")
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": NEURO_CONTEXT, "impression": CRITICAL})

    out = await handle("comms.escalate", {"studyContext": NEURO_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", out)
    assert out["escalated"] is True
    assert "out of specialty" in out["reason"]
    new_comm = ledger.communications[out["newCommunicationId"]]
    assert new_comm.recipient[0].reference == "Practitioner/dr-oncall"
    assert new_comm.category[0].coding[0].code == "Cat1"   # the re-derived urgency, still first
    assert _marker_codes(new_comm) == [OUT_OF_SPECIALTY]
    assert new_comm.finding_summary.startswith("[ESCALATED]")


async def test_escalation_with_an_empty_directory_names_the_directory_not_the_policy(
        stores, monkeypatch, tmp_path):
    """Under any-on-call, an empty directory is an empty-directory miss. The reason must not
    blame a policy that never declined anything -- the two are different audit facts, and this
    is the only test that can tell escalate's two failure reasons apart."""
    _routing_table(monkeypatch, tmp_path, "any-on-call")
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": NEURO_CONTEXT, "impression": CRITICAL})
    ledger.on_call = None

    out = await handle("comms.escalate", {"studyContext": NEURO_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", out)
    assert out["escalated"] is False
    assert ledger.on_call_searches == ["neuro", None]   # narrowed miss, then the fallback tried
    assert "configured in the ledger" in out["reason"]
    assert "does not page out of specialty" not in out["reason"]


async def test_escalation_under_fallback_none_reports_the_miss_honestly(stores, monkeypatch,
                                                                         tmp_path):
    """escalated=false with a reason that names the policy: "nobody was in specialty and we chose
    not to page out of it" is a different audit fact from "the directory is empty"."""
    _routing_table(monkeypatch, tmp_path, "none")
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": NEURO_CONTEXT, "impression": CRITICAL})

    out = await handle("comms.escalate", {"studyContext": NEURO_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", out)
    assert out["escalated"] is False
    assert "neuro" in out["reason"] and "out of specialty" in out["reason"]
    assert ledger.tasks[sent["taskId"]].status is TaskStatus.FAILED   # still not acknowledged
    assert escalation_outcome(ledger.tasks[sent["taskId"]]) == ESCALATION_NOBODY_PAGED  # #204


# --- #79: the ehr-inbox channel goes real behind the flag -----------------------------

async def test_inbox_write_disabled_keeps_the_stub_semantics(stores, monkeypatch):
    """Default-off: `ehr-inbox` answers as the pre-#79 stub did, and NO chart write. The flag flip
    is a deployment decision gated on the PI sign-off recorded on #79 -- until then that change must
    be invisible. No pager is connected, so `oncall-pager` says SKIPPED either way (#227)."""
    monkeypatch.delenv("EHR_INBOX_WRITE_ENABLED", raising=False)   # hermetic vs the dev shell
    fhir, _ = stores
    out = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    validate_skill_output("comms.dispatch", out)
    assert [(c["channel"], c["status"]) for c in out["channelResults"]] == [
        ("ehr-inbox", "SENT"), ("oncall-pager", "SKIPPED")]
    assert fhir.notifications_written == []


async def test_inbox_write_enabled_delivers_the_notification_into_the_chart(stores, monkeypatch):
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    fhir, _ = stores
    ctx = {**SAMPLE_CONTEXT, "study": {**SAMPLE_CONTEXT["study"], "accessionNumber": "ACC-1"}}
    out = await handle("comms.dispatch", {"studyContext": ctx, "impression": CRITICAL})
    validate_skill_output("comms.dispatch", out)

    assert [(c["channel"], c["status"]) for c in out["channelResults"]] == [
        ("ehr-inbox", "SENT"), ("oncall-pager", "SKIPPED")]
    (written,) = fhir.notifications_written
    assert written["ack_task_id"] == out["taskId"]     # the chart entry names ITS ack loop
    assert written["finding"] == "aortic dissection"
    assert written["accession"] == "ACC-1"             # the order correlation (no basedOn on obs)
    assert written["patient_ref"] == "Patient/1"
    assert written["sent_iso"] == out["dispatchedAt"]


async def test_inbox_write_failure_reports_failed_and_never_costs_the_page(stores, monkeypatch):
    """Best-effort is load-bearing: a chart-write failure must not raise past dispatch (the
    orchestrator would retry the whole activity for as long as the chart cannot be written) and must
    not be reported as a delivered notification."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    fhir, ledger = stores
    fhir.fail_notification_write = True
    out = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    validate_skill_output("comms.dispatch", out)

    assert out["dispatchStatus"] == "SENT"             # the page went out
    assert out["taskId"] in ledger.tasks               # the ack clock is still open
    assert [(c["channel"], c["status"]) for c in out["channelResults"]] == [
        ("ehr-inbox", "FAILED"), ("oncall-pager", "SKIPPED")]


async def test_routine_result_never_writes_to_the_chart_even_when_enabled(stores, monkeypatch):
    """#79 is CRITICAL-result delivery. A routine study writes nothing -- its signed report
    already lives in the EHR, and notifying every normal would be chart noise (alert fatigue in
    new clothes)."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    fhir, _ = stores
    out = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT})
    validate_skill_output("comms.dispatch", out)
    assert [c["channel"] for c in out["channelResults"]] == ["ehr-inbox"]
    assert fhir.notifications_written == []


async def test_escalation_rung_never_writes_to_the_chart_even_when_enabled(stores, monkeypatch):
    """A #29 sign-off rung is the OTHER gate: its channels are dispatched verbatim and it has no
    ack task for a chart entry to name. The #79 write must not leak into that path."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    fhir, _ = stores
    out = await handle("comms.dispatch",
                       {"studyContext": SAMPLE_CONTEXT, "escalation": ESCALATION_RUNG})
    validate_skill_output("comms.dispatch", out)
    assert [c["channel"] for c in out["channelResults"]] == ["pager", "sms"]
    assert fhir.notifications_written == []


# --- the escalated loop must be acknowledgeable (#123) -------------------------------------
#
# Found driving arc 2 in a browser: after a Cat1 escalation the chart entry still named the task
# the escalation had just FAILED, and the escalated page's whole payload was "[ESCALATED]
# <finding>" with no link. Between them, an escalated critical result could not be acknowledged
# by anyone: the first recipient's link was dead and the second never got one.

async def test_escalation_redelivers_the_chart_entry_naming_the_new_task(stores, monkeypatch):
    """The chart entry is anchored on the accession, so escalating must UPDATE it to name the
    LIVE ack task. Without this the physician's only link pointed at the failed one."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    fhir, _ = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    first = fhir.notifications_written[-1]
    assert first["ack_task_id"] == sent["taskId"]

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", out)

    assert len(fhir.notifications_written) == 2, "escalation must re-deliver to the chart"
    latest = fhir.notifications_written[-1]
    assert latest["ack_task_id"] == out["newTaskId"]    # the LIVE loop, not the failed one
    assert latest["ack_task_id"] != sent["taskId"]
    # same accession => write_critical_result_notification updates the entry in place
    assert latest["accession"] == first["accession"]


async def test_the_escalated_chart_entry_keeps_the_plain_finding(stores, monkeypatch):
    """The Communication is prefixed "[ESCALATED] " for the pager. The chart entry is the record
    of THIS critical result, one per accession, so rewriting its text every rung would churn the
    patient's chart to say nothing new."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    fhir, _ = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})

    escalated = [n for n in fhir.notifications_written if n["ack_task_id"] == out["newTaskId"]]
    assert escalated, "no chart entry was written for the escalated task"
    assert not escalated[-1]["finding"].startswith("[ESCALATED]")


async def test_a_failed_escalation_writes_no_chart_entry(stores, monkeypatch):
    """Nobody on call means no new loop, so there is no live task to point the chart at. Leave
    the entry alone rather than blanking the link the physician still has."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    fhir, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    before = len(fhir.notifications_written)
    ledger.on_call = None                       # empty directory

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})

    assert out["escalated"] is False
    assert len(fhir.notifications_written) == before


async def test_a_chart_write_failure_never_costs_the_escalation(stores, monkeypatch):
    """Best-effort, exactly like dispatch's: by this point the page and the ledger record exist,
    so raising would fail the activity and Temporal would page on-call twice."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    fhir, _ = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    fhir.fail_notification_write = True

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})

    validate_skill_output("comms.escalate", out)
    assert out["escalated"] is True
    assert out["newTaskId"]


# --- the escalation marker must not compound (#123) ----------------------------------------

def test_plain_finding_strips_accumulated_markers():
    from handler import _plain_finding
    assert _plain_finding("pneumothorax") == "pneumothorax"
    assert _plain_finding("[ESCALATED] pneumothorax") == "pneumothorax"
    assert _plain_finding("[ESCALATED] [ESCALATED] pneumothorax") == "pneumothorax"
    assert _plain_finding("  [ESCALATED]   [ESCALATED]  aortic dissection") == "aortic dissection"
    assert _plain_finding("") == ""
    # only a LEADING marker is decoration; the word inside the finding text is left alone
    assert _plain_finding("pneumothorax [ESCALATED]") == "pneumothorax [ESCALATED]"


async def test_a_second_escalation_does_not_double_the_marker(stores):
    """Seen live on the demo host: the acknowledgement receipt a physician read said
    "[ESCALATED] [ESCALATED] pneumothorax". Each rung re-reads the previous Communication's
    finding and prepends again, so the marker compounded once per rung."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})

    first = await handle("comms.escalate",
                         {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    second = await handle("comms.escalate",
                          {"studyContext": SAMPLE_CONTEXT, "taskId": first["newTaskId"]})
    validate_skill_output("comms.escalate", second)

    summary = ledger.communications[second["newCommunicationId"]].finding_summary
    assert summary.count("[ESCALATED]") == 1, summary
    assert "aortic dissection" in summary


async def test_the_chart_entry_carries_no_marker_even_after_two_rungs(stores, monkeypatch):
    """The #123 chart write passes the finding straight through, so an accumulating marker would
    have landed in the patient's chart too."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    fhir, _ = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    first = await handle("comms.escalate",
                         {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    second = await handle("comms.escalate",
                          {"studyContext": SAMPLE_CONTEXT, "taskId": first["newTaskId"]})

    entry = [n for n in fhir.notifications_written if n["ack_task_id"] == second["newTaskId"]][-1]
    assert "[ESCALATED]" not in entry["finding"]


# --- #199: the label, an acknowledged Task, a retried escalation --------------------------

def _oncall_communications(ledger) -> list:
    return [c for c in ledger.communications.values()
            if c.recipient and c.recipient[0].reference == "Practitioner/dr-oncall"]


async def test_with_the_composer_on_the_escalation_uses_the_label_not_the_prose(
        stores, monkeypatch):
    """#199 item 1. The first Communication carries the composer's prose, written to the ordering
    physician. The escalation must not copy it into the chart entry or page on-call with it."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    prose = ("Dr Order,\n\nCat1 critical result: aortic dissection.\n\n"
             "Please acknowledge within 60 minutes.")

    async def composed(**kwargs):
        return prose

    monkeypatch.setattr(handler, "compose_notification", composed)
    fhir, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    assert ledger.communications[sent["communicationId"]].finding_summary == prose

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", out)
    assert ledger.communications[out["newCommunicationId"]].finding_summary == (
        "[ESCALATED] aortic dissection")
    entry = [n for n in fhir.notifications_written if n["ack_task_id"] == out["newTaskId"]][-1]
    assert entry["finding"] == "aortic dissection"


async def test_the_pages_that_name_the_finding_read_the_label_this_agent_writes(
        stores, monkeypatch):
    """#241. The ack page and "My critical results" show finding_to_show of the Communication.
    Their own tests build that Communication by hand, so this one reads what the agent writes:
    the label for a composed notification, and the mark kept on the escalation of it."""
    async def composed(**kwargs):
        return ("**Critical Results Communication Protocol**\n\n"
                "**Finding:** An aortic dissection is present.\n**ACR Category:** Cat1")

    monkeypatch.setattr(handler, "compose_notification", composed)
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    first = ledger.communications[sent["communicationId"]]
    assert first.finding_summary.startswith("**Critical Results")
    assert finding_to_show(first) == "aortic dissection"

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    assert finding_to_show(ledger.communications[out["newCommunicationId"]]) == (
        "[ESCALATED] aortic dissection")


async def test_a_communication_recorded_before_the_label_escalates_with_its_text(stores):
    """A Communication written before #199 has no label: its message is used, as before."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    ledger.communications[sent["communicationId"]].extension = []

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    assert ledger.communications[out["newCommunicationId"]].finding_summary == (
        "[ESCALATED] aortic dissection")


async def test_escalating_an_acknowledged_task_changes_nothing_and_pages_nobody(
        stores, monkeypatch):
    """#199 item 2. The physician acknowledged after the workflow's check and before this call."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    fhir, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    ledger.acknowledge(sent["taskId"])
    task_before = ledger.tasks[sent["taskId"]].model_copy(deep=True)
    chart_before = len(fhir.notifications_written)

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", out)
    assert out["escalated"] is False
    assert out["reason"] == "acknowledged before the escalation ran; nobody was paged"
    assert ledger.tasks[sent["taskId"]] == task_before        # same status, same version
    assert len(ledger.communications) == 1 and len(ledger.tasks) == 1
    assert ledger.on_call_searches == []
    assert len(fhir.notifications_written) == chart_before


async def test_an_ack_that_lands_between_the_read_and_the_failed_write_is_kept(stores):
    """#199 items 2 and 4. The ack page completes the Task after the escalation read it. The
    FAILED write is conditional on the version read, so it is refused; the Task is read again,
    and the escalation stops there instead of overwriting the acknowledgement."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    ledger.before_next_write = lambda: ledger.acknowledge(sent["taskId"])

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    assert out["escalated"] is False
    assert ledger.tasks[sent["taskId"]].status is TaskStatus.COMPLETED
    assert _oncall_communications(ledger) == [] and len(ledger.tasks) == 1


async def test_running_the_same_escalation_twice_pages_once(stores, monkeypatch):
    """#199 item 3. Temporal retries the activity after the page went out: the second run finds
    what the first one opened and returns it."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    first = await handle("comms.escalate",
                         {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    again = await handle("comms.escalate",
                         {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    validate_skill_output("comms.escalate", again)

    keys = ("escalated", "newCommunicationId", "newTaskId", "newDeadline", "reason")
    assert {k: again[k] for k in keys} == {k: first[k] for k in keys}
    assert [c.id for c in _oncall_communications(ledger)] == [first["newCommunicationId"]]
    open_tasks = [t.id for t in ledger.tasks.values() if t.status is TaskStatus.REQUESTED]
    assert open_tasks == [first["newTaskId"]]
    assert ledger.on_call_searches == [None]      # the retry did not look for anyone to page


async def test_a_retry_answered_from_the_search_cache_keeps_the_first_deadline(stores, monkeypatch):
    """HAPI answers a repeated search from its cache for up to a minute, so a quick retry can be
    told nothing was opened. The conditional creates hand back the first Communication and Task,
    and the retry reports the Task's deadline, not one from its own clock."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    first = await handle("comms.escalate",
                         {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})

    async def cached_none(system, value):
        return []

    monkeypatch.setattr(ledger, "search_communications_by_identifier", cached_none)
    monkeypatch.setattr(ledger, "search_tasks_by_identifier", cached_none)
    later = datetime.now(timezone.utc) + timedelta(seconds=30)
    monkeypatch.setattr(tools, "_now", lambda: later)
    again = await handle("comms.escalate",
                         {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})

    keys = ("escalated", "newCommunicationId", "newTaskId", "newDeadline", "reason")
    assert {k: again[k] for k in keys} == {k: first[k] for k in keys}
    assert [c.id for c in _oncall_communications(ledger)] == [first["newCommunicationId"]]


async def test_a_retry_after_a_crash_between_the_page_and_its_task_opens_only_the_task(stores):
    """The first attempt recorded the page, then failed before opening its Task."""
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    ledger.fail_next_task_create = True
    with pytest.raises(RuntimeError):
        await handle("comms.escalate", {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    assert ledger.tasks[sent["taskId"]].status is TaskStatus.FAILED

    out = await handle("comms.escalate",
                       {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    assert out["escalated"] is True
    assert [c.id for c in _oncall_communications(ledger)] == [out["newCommunicationId"]]
    new_task = ledger.tasks[out["newTaskId"]]
    assert new_task.focus.reference == f"Communication/{out['newCommunicationId']}"
    assert new_task.owner.reference == "Practitioner/dr-oncall"


async def test_a_retried_out_of_specialty_escalation_still_says_so(stores, monkeypatch, tmp_path):
    """The retry takes out-of-specialty from the Communication it found, not from a new search."""
    _routing_table(monkeypatch, tmp_path, "any-on-call")
    _, ledger = stores
    sent = await handle("comms.dispatch", {"studyContext": NEURO_CONTEXT, "impression": CRITICAL})
    first = await handle("comms.escalate", {"studyContext": NEURO_CONTEXT, "taskId": sent["taskId"]})
    again = await handle("comms.escalate", {"studyContext": NEURO_CONTEXT, "taskId": sent["taskId"]})
    assert "out of specialty" in first["reason"]
    assert again["reason"] == first["reason"]
    assert again["newCommunicationId"] == first["newCommunicationId"]


# --- a dispatch that runs twice (#232) ------------------------------------------------

_WENT_OUT = ("dispatchStatus", "acrCategory", "communicationId", "taskId", "deadline", "recipient",
             "channelResults", "dispatchedAt")


async def _dispatch_critical(key: str | None = KEY, context: dict = SAMPLE_CONTEXT) -> dict:
    out = await handle("comms.dispatch", {"studyContext": context, "impression": CRITICAL,
                                          **({"dispatchKey": key} if key else {})})
    validate_skill_output("comms.dispatch", out)
    return out


async def test_running_the_same_dispatch_twice_tells_the_physician_once(stores, monkeypatch):
    """The first try wrote everything and its answer was lost, so Temporal calls again."""
    monkeypatch.setenv("EHR_INBOX_WRITE_ENABLED", "1")
    composed = []

    async def compose(**kwargs):
        composed.append(kwargs)
        return f"message {len(composed)}"

    monkeypatch.setattr(handler, "compose_notification", compose)
    fhir, ledger = stores
    first = await _dispatch_critical()
    monkeypatch.setattr(tools, "_now", lambda: datetime.now(timezone.utc) + timedelta(minutes=30))
    again = await _dispatch_critical()

    assert {k: again[k] for k in _WENT_OUT} == {k: first[k] for k in _WENT_OUT}
    comm, = ledger.communications.values()
    task, = ledger.tasks.values()
    assert comm.finding_summary == "message 1" and len(composed) == 1
    for resource in (comm, task):
        assert [(i.system, i.value) for i in resource.identifier] == [(tools.DISPATCH_KEY_SYSTEM, KEY)]
    assert fhir.orders_read == ["ServiceRequest/sr-1"]       # the repeat looked nobody up
    # The chart entry is written again, with the same Task and the same time: the real client then
    # updates the one that is there.
    assert len(fhir.notifications_written) == 2
    assert fhir.notifications_written[0] == fhir.notifications_written[1]


async def test_a_dispatch_that_failed_before_its_task_opens_only_the_task(stores):
    _, ledger = stores
    ledger.fail_next_task_create = True
    with pytest.raises(RuntimeError):
        await _dispatch_critical()
    out = await _dispatch_critical()
    assert list(ledger.communications) == [out["communicationId"]]
    assert list(ledger.tasks) == [out["taskId"]]
    task = ledger.tasks[out["taskId"]]
    assert task.focus.reference == f"Communication/{out['communicationId']}"
    assert task.owner.reference == out["recipient"] == "Practitioner/dr-order"


async def test_two_tries_at_the_same_time_still_write_one_pair(stores, monkeypatch):
    """The second try searched before the first had written. The conditional creates hand back the
    first pair, with its deadline and with the person who was told, although on-call has changed."""
    fhir, ledger = stores
    fhir.requester = None                   # nobody ordered it, so it goes to on-call
    first = await _dispatch_critical()

    async def not_there_yet(system, value):
        return []

    monkeypatch.setattr(ledger, "search_communications_by_identifier", not_there_yet)
    monkeypatch.setattr(tools, "_now", lambda: datetime.now(timezone.utc) + timedelta(seconds=30))
    ledger.on_call = "Practitioner/dr-next-shift"
    again = await _dispatch_critical()
    assert {k: again[k] for k in _WENT_OUT} == {k: first[k] for k in _WENT_OUT}
    assert len(ledger.communications) == len(ledger.tasks) == 1


async def test_another_key_is_another_dispatch(stores):
    """A study that is read again has a new key, and its result goes out again."""
    _, ledger = stores
    first, second = await _dispatch_critical(), await _dispatch_critical(KEY[:-1] + "2")
    assert first["taskId"] != second["taskId"]
    assert len(ledger.communications) == len(ledger.tasks) == 2


async def test_without_a_key_every_call_writes_its_own_pair(stores):
    """What an orchestrator that sends no key gets, as before."""
    _, ledger = stores
    await _dispatch_critical(key=None)
    await _dispatch_critical(key=None)
    assert len(ledger.communications) == len(ledger.tasks) == 2
    assert all(not r.identifier for r in [*ledger.communications.values(), *ledger.tasks.values()])


async def test_an_escalation_is_not_taken_for_a_repeat_of_its_dispatch(stores):
    _, ledger = stores
    sent = await _dispatch_critical()
    out = await handle("comms.escalate", {"studyContext": SAMPLE_CONTEXT, "taskId": sent["taskId"]})
    assert out["escalated"] is True and out["newTaskId"] != sent["taskId"]
    assert [i.system for i in ledger.tasks[out["newTaskId"]].identifier] == [tools.ESCALATION_OF_SYSTEM]


@pytest.mark.parametrize("key", ["", "a|b", "a,b", "a b", "a&identifier=x"])
def test_a_key_that_would_not_survive_a_search_is_not_a_valid_input(key):
    """The key goes into an `identifier=system|value` search, where | and , have a meaning."""
    v = _input_validator("comms.dispatch")
    assert not v.is_valid({"studyContext": SAMPLE_CONTEXT, "dispatchKey": key})
