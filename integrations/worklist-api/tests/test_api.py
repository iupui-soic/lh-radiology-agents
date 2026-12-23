"""API endpoint tests. Uses FastAPI's TestClient with injected fakes
(no real Orthanc / no real fhir2 / in-memory priority store)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from main import create_app
from store import PriorityStore
from findings_store import FindingsStore


class FakeOrthanc:
    """Minimal OrthancClient stand-in. Test sets `.studies` = pre-projected
    lean-study dicts (the shape `_lean_study` produces), or `.raise_on_list=True`
    to simulate an outage."""

    def __init__(self, studies=None, raise_on_list=False):
        self.studies = studies or []
        self.raise_on_list = raise_on_list

    async def list_completed_studies(self) -> list[dict]:
        if self.raise_on_list:
            raise RuntimeError("Orthanc unreachable")
        return self.studies


class FakeAssignment:
    """`assignments` maps studyInstanceUID -> dict; missing key returns None."""

    def __init__(self, assignments: Optional[dict] = None):
        self.assignments = assignments or {}

    async def get(self, uid: str):
        return self.assignments.get(uid)


def _lean(uid: str, orthanc_id: str = None, modality: str = "CT",
          study_date: str = "20260701", **extra) -> dict:
    """Build a lean-study dict as if it came from OrthancClient._lean_study."""
    return {
        "orthancStudyId":   orthanc_id or f"o-{uid}",
        "studyInstanceUID": uid,
        "accessionNumber":  extra.get("accession", ""),
        "modality":         modality,
        "studyDescription": extra.get("description", ""),
        "studyDate":        study_date,
        "lastUpdate":       extra.get("lastUpdate", ""),
    }


def _client(orthanc=None, store=None, assignment=None, findings_store=None) -> TestClient:
    orthanc = orthanc or FakeOrthanc()
    store = store or PriorityStore(":memory:")
    assignment = assignment or FakeAssignment()
    # #107: findings_store is required for /worklist to render the aiFindings column. Default
    # to an empty in-memory store so tests that don't care about findings continue to work
    # (aiFindings comes out None on rows the store hasn't seen, which is exactly today's
    # pre-#107 behaviour).
    findings_store = findings_store or FindingsStore(":memory:")
    return TestClient(create_app(
        orthanc=orthanc, store=store, assignment=assignment,
        findings_store=findings_store,
    ))


# --- /healthz ----------------------------------------------------------------

def test_healthz_ok_and_reports_store_size():
    store = PriorityStore(":memory:")
    store.put("uid1", "wf_1", "STAT", 90, "t")
    r = _client(store=store).get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "priorityStoreSize": 1}


# --- POST /priority ----------------------------------------------------------

def test_priority_push_stores_the_value():
    store = PriorityStore(":memory:")
    r = _client(store=store).post("/priority", json={
        "studyInstanceUID": "1.2.3",
        "workflowId": "wf_1",
        "priorityTier": "STAT",
        "priorityScore": 95,
    })
    assert r.status_code == 204
    got = store.get("1.2.3")
    assert got["priorityTier"] == "STAT"
    assert got["priorityScore"] == 95


def test_priority_push_rejects_invalid_tier():
    """Guard against an accidental tier typo — pydantic pattern catches it, no
    row gets inserted."""
    store = PriorityStore(":memory:")
    r = _client(store=store).post("/priority", json={
        "studyInstanceUID": "1.2.3", "workflowId": "wf_1",
        "priorityTier": "CRITICAL", "priorityScore": 95,
    })
    assert r.status_code == 422
    assert store.size() == 0


def test_priority_push_rejects_out_of_range_score():
    store = PriorityStore(":memory:")
    r = _client(store=store).post("/priority", json={
        "studyInstanceUID": "1.2.3", "workflowId": "wf_1",
        "priorityTier": "STAT", "priorityScore": 150,
    })
    assert r.status_code == 422
    assert store.size() == 0


def test_priority_push_is_idempotent():
    store = PriorityStore(":memory:")
    c = _client(store=store)
    c.post("/priority", json={"studyInstanceUID": "1.2.3", "workflowId": "wf_1",
                              "priorityTier": "ROUTINE", "priorityScore": 50})
    c.post("/priority", json={"studyInstanceUID": "1.2.3", "workflowId": "wf_1",
                              "priorityTier": "URGENT",  "priorityScore": 72})
    assert store.size() == 1
    assert store.get("1.2.3")["priorityTier"] == "URGENT"


# --- GET /worklist -----------------------------------------------------------

def test_worklist_empty_when_orthanc_has_no_studies():
    r = _client().get("/worklist")
    assert r.status_code == 200
    body = r.json()
    assert body["items"] == []
    assert "generatedAt" in body


def test_worklist_503_when_orthanc_down():
    """A live worklist read must not silently swallow an Orthanc outage —
    it's the OHIF UI's cue to show an error banner rather than an empty list
    (which would look like 'no studies to read', a dangerous ambiguity)."""
    r = _client(orthanc=FakeOrthanc(raise_on_list=True)).get("/worklist")
    assert r.status_code == 503
    assert "Orthanc" in r.json()["detail"]


def test_worklist_annotates_studies_with_priority_and_assignment():
    """Happy path: one study, one priority record, one assignment. Verify
    the join produces a single row with all three sources merged."""
    orthanc = FakeOrthanc([_lean("1.2.3", modality="CT",
                                 description="CT CHEST STAT")])
    store = PriorityStore(":memory:")
    store.put("1.2.3", "wf_1", "STAT", 95, "t")
    assignment = FakeAssignment({"1.2.3": {"radiologistId": "rad-1",
                                           "assignedAt": "2026-07-10T00:00:00Z"}})
    r = _client(orthanc=orthanc, store=store, assignment=assignment).get("/worklist")
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 1
    it = items[0]
    assert it["studyInstanceUID"] == "1.2.3"
    assert it["priorityTier"] == "STAT"
    assert it["priorityScore"] == 95
    assert it["workflowId"] == "wf_1"
    assert it["assignment"] == {"radiologistId": "rad-1",
                                "assignedAt": "2026-07-10T00:00:00Z"}


def test_worklist_defaults_untriaged_studies_to_routine():
    """A study Orthanc knows about but the orchestrator hasn't triaged yet
    (webhook delayed, restart race, etc.) must still appear on the worklist —
    just at the bottom. Silently dropping them would hide reads from the
    radiologist."""
    orthanc = FakeOrthanc([_lean("untriaged-1")])
    r = _client(orthanc=orthanc).get("/worklist")
    it = r.json()["items"][0]
    assert it["priorityTier"] == "ROUTINE"
    assert it["priorityScore"] == 50
    assert it["workflowId"] is None
    assert it["assignment"] is None


def test_worklist_sort_stat_above_urgent_above_routine():
    """The primary sort key is priorityTier bucket, then priorityScore desc."""
    orthanc = FakeOrthanc([
        _lean("routine-1"),
        _lean("stat-1"),
        _lean("urgent-1"),
    ])
    store = PriorityStore(":memory:")
    store.put("stat-1",    "wf_s", "STAT",    95, "t")
    store.put("urgent-1",  "wf_u", "URGENT",  70, "t")
    store.put("routine-1", "wf_r", "ROUTINE", 40, "t")

    order = [it["studyInstanceUID"] for it in
             _client(orthanc=orthanc, store=store).get("/worklist").json()["items"]]
    assert order == ["stat-1", "urgent-1", "routine-1"]


def test_worklist_sort_within_tier_uses_score_then_date():
    """Two STATs: higher score first. Two studies with the same tier+score:
    older studyDate first (queued longer -> read first)."""
    orthanc = FakeOrthanc([
        _lean("newer-hi",  study_date="20260710"),
        _lean("older-hi",  study_date="20260701"),
        _lean("stat-mid",  study_date="20260703"),
    ])
    store = PriorityStore(":memory:")
    store.put("newer-hi", "wf_1", "STAT", 95, "t")
    store.put("older-hi", "wf_2", "STAT", 95, "t")
    store.put("stat-mid", "wf_3", "STAT", 80, "t")

    order = [it["studyInstanceUID"] for it in
             _client(orthanc=orthanc, store=store).get("/worklist").json()["items"]]
    # Same tier+score: older date wins. Same tier, lower score: below.
    assert order == ["older-hi", "newer-hi", "stat-mid"]


def test_worklist_sort_missing_studydate_sorts_last_within_tier():
    """A study with no StudyDate must not float to the top of its tier as if it
    were the oldest case; an empty studyDate sorts after real dates."""
    orthanc = FakeOrthanc([
        _lean("no-date", study_date=""),
        _lean("dated",   study_date="20260701"),
    ])
    store = PriorityStore(":memory:")
    store.put("no-date", "wf_1", "STAT", 90, "t")
    store.put("dated",   "wf_2", "STAT", 90, "t")

    order = [it["studyInstanceUID"] for it in
             _client(orthanc=orthanc, store=store).get("/worklist").json()["items"]]
    assert order == ["dated", "no-date"]


def test_worklist_mixed_triaged_and_untriaged_studies():
    """Realistic mix: some studies triaged (STAT/URGENT), some not yet
    (default ROUTINE 50). Untriaged land last but are not lost."""
    orthanc = FakeOrthanc([
        _lean("untriaged-1"),
        _lean("stat-1"),
        _lean("untriaged-2"),
        _lean("urgent-1"),
    ])
    store = PriorityStore(":memory:")
    store.put("stat-1",   "wf_s", "STAT",   95, "t")
    store.put("urgent-1", "wf_u", "URGENT", 70, "t")

    body = _client(orthanc=orthanc, store=store).get("/worklist").json()
    order = [it["studyInstanceUID"] for it in body["items"]]
    assert order[0:2] == ["stat-1", "urgent-1"]
    assert set(order[2:]) == {"untriaged-1", "untriaged-2"}   # both present at bottom


# --- #108: the read-complete signal -----------------------------------------

def test_state_push_stores_the_read_state():
    store = PriorityStore(":memory:")
    r = _client(store=store).post("/state", json={
        "studyInstanceUID": "1.2.3",
        "workflowId": "wf_1",
        "readState": "ARCHIVED",
        "changedAt": "2026-08-07T19:11:42+00:00",
    })
    assert r.status_code == 204
    got = store.all_read_states()["1.2.3"]
    assert got["readState"] == "ARCHIVED"
    assert got["readStateChangedAt"] == "2026-08-07T19:11:42+00:00"


def test_worklist_marks_a_read_study_and_leaves_the_rest_unread():
    """The #108 defect itself: before the read-state publish existed, a signed and archived
    study rendered byte-identically to an unread one."""
    store = PriorityStore(":memory:")
    store.put("read-uid", "wf_1", "ROUTINE", 45, "t")
    store.put("fresh-uid", "wf_2", "ROUTINE", 45, "t")
    store.put_read_state("read-uid", "wf_1", "ARCHIVED", "2026-08-07T19:11:42+00:00", "t")
    orthanc = FakeOrthanc([_lean("read-uid"), _lean("fresh-uid")])
    items = _client(orthanc=orthanc, store=store).get("/worklist").json()["items"]
    by_uid = {it["studyInstanceUID"]: it for it in items}
    assert by_uid["read-uid"]["readState"] == "ARCHIVED"
    assert by_uid["read-uid"]["readAt"] == "2026-08-07T19:11:42+00:00"
    assert by_uid["fresh-uid"]["readState"] is None, "an unread study must stay null, not ''"
    assert by_uid["fresh-uid"]["readAt"] is None


def test_a_read_study_sinks_below_every_unread_one_whatever_its_tier():
    """A signed STAT study outranking an unread STAT study is the failure this fixes: the
    reading list is work left to do, and finished work does not belong at the top of it."""
    store = PriorityStore(":memory:")
    store.put("read-stat", "wf_1", "STAT", 100, "t")
    store.put("unread-routine", "wf_2", "ROUTINE", 45, "t")
    store.put_read_state("read-stat", "wf_1", "ARCHIVED", "2026-08-07T19:11:42+00:00", "t")
    orthanc = FakeOrthanc([_lean("read-stat"), _lean("unread-routine")])
    items = _client(orthanc=orthanc, store=store).get("/worklist").json()["items"]
    assert [it["studyInstanceUID"] for it in items] == ["unread-routine", "read-stat"]


def test_clearing_the_state_returns_a_study_to_the_unread_list():
    """The run-book reset path: restage plus an event re-fire puts a study back for a fresh
    read, and the re-fired workflow only republishes when it archives AGAIN."""
    store = PriorityStore(":memory:")
    store.put("uid1", "wf_1", "ROUTINE", 45, "t")
    store.put_read_state("uid1", "wf_1", "ARCHIVED", "2026-08-07T19:11:42+00:00", "t")
    client = _client(orthanc=FakeOrthanc([_lean("uid1")]), store=store)
    assert client.get("/worklist").json()["items"][0]["readState"] == "ARCHIVED"

    assert client.delete("/state/uid1").status_code == 204
    assert client.get("/worklist").json()["items"][0]["readState"] is None


def test_a_restaged_study_read_twice_upserts_rather_than_colliding():
    store = PriorityStore(":memory:")
    store.put_read_state("uid1", "wf_1", "ARCHIVED", "2026-08-01T10:00:00+00:00", "t1")
    store.put_read_state("uid1", "wf_1", "ARCHIVED", "2026-08-07T19:11:42+00:00", "t2")
    got = store.all_read_states()["uid1"]
    assert got["readStateChangedAt"] == "2026-08-07T19:11:42+00:00"


# --- #158: the steps before ARCHIVED -----------------------------------------

def _push(client, uid: str = "1.2.3", **fields):
    return client.post("/state", json={"studyInstanceUID": uid, "workflowId": "wf_1",
                                       "changedAt": "2026-11-28T10:00:00+00:00", **fields})


def _one_study(uid: str = "1.2.3"):
    store = PriorityStore(":memory:")
    store.put(uid, "wf_1", "STAT", 90, "t")
    return store, _client(orthanc=FakeOrthanc([_lean(uid)]), store=store)


def test_a_held_step_is_stored_and_served_with_its_rule_ids():
    store, client = _one_study()
    assert _push(client, state="HELD", ruleIds=["critical-comm-required"]).status_code == 204
    it = client.get("/worklist").json()["items"][0]
    assert it["step"] == "HELD"
    assert it["stepRuleIds"] == ["critical-comm-required"]
    assert it["stepAt"] == "2026-11-28T10:00:00+00:00"
    assert it["stepDeadline"] is None
    assert it["readState"] is None, "a step is not a read: readState keeps its #108 meaning"


def test_awaiting_ack_carries_its_deadline():
    store, client = _one_study()
    _push(client, state="AWAITING_ACK", deadline="2026-11-28T11:00:00+00:00")
    assert client.get("/worklist").json()["items"][0]["stepDeadline"] == "2026-11-28T11:00:00+00:00"


def test_awaiting_ack_keeps_its_ack_task_for_the_ack_page():
    """#182: the Task the clock is on maps back to the workflow. Archiving drops it."""
    store, client = _one_study()
    assert _push(client, state="AWAITING_ACK", deadline="2026-11-28T11:00:00+00:00",
                 ackTaskId="task-7").status_code == 204
    assert store.workflow_for_ack_task("task-7") == "wf_1"
    _push(client, readState="ARCHIVED")
    assert store.workflow_for_ack_task("task-7") is None


def test_an_ack_task_is_kept_only_with_awaiting_ack():
    store, client = _one_study()
    assert _push(client, state="HELD", ackTaskId="task-7").status_code == 204
    assert store.workflow_for_ack_task("task-7") is None


def test_an_ack_task_that_is_not_an_id_is_refused():
    store, client = _one_study()
    r = _push(client, state="AWAITING_ACK", deadline="2026-11-28T11:00:00+00:00",
              ackTaskId="task 7; drop")
    assert r.status_code == 422
    assert store.workflow_for_ack_task("task 7; drop") is None


def test_a_late_step_after_archive_is_not_stored_and_the_row_shows_read_only():
    """#206: the push_state docstring's promise, kept when a step attempt outlives its workflow."""
    store, client = _one_study()
    _push(client, state="AWAITING_ACK", deadline="2026-11-28T11:00:00+00:00", ackTaskId="task-7",
          changedAt="2026-11-28T10:05:00+00:00")
    _push(client, readState="ARCHIVED", changedAt="2026-11-28T10:30:00+00:00")
    # the late attempt: same workflow, a time before the archive
    assert _push(client, state="AWAITING_ACK", deadline="2026-11-28T11:00:00+00:00",
                 ackTaskId="task-7", changedAt="2026-11-28T10:06:00+00:00").status_code == 204
    it = client.get("/worklist").json()["items"][0]
    assert it["readState"] == "ARCHIVED"
    assert (it["step"], it["stepDeadline"], it["stepAt"]) == (None, None, None)
    assert store.workflow_for_ack_task("task-7") is None  # nor its ack task


def test_a_step_from_a_later_workflow_after_archive_is_served():
    store, client = _one_study()
    _push(client, readState="ARCHIVED", changedAt="2026-11-28T10:30:00+00:00")
    _push(client, state="AI_DRAFT_READY", workflowId="wf_2", changedAt="2026-11-29T09:00:00+00:00")
    assert client.get("/worklist").json()["items"][0]["step"] == "AI_DRAFT_READY"


def test_a_study_with_no_step_reports_nulls():
    store, client = _one_study()
    it = client.get("/worklist").json()["items"][0]
    assert (it["step"], it["stepRuleIds"], it["stepDeadline"], it["stepAt"]) == (None, [], None, None)


@pytest.mark.parametrize("fields", [
    {"readState": "ARCHIVED", "state": "SIGNED"},
    {},
    {"state": "PARTY"},
    {"state": "HELD", "ruleIds": ["the report says left"]},
    {"state": "AWAITING_ACK", "deadline": "in an hour"},
    {"state": "SIGN_REFUSED"},
    {"state": "HELD", "reason": "stale_final"},
    {"state": "SIGN_REFUSED", "reason": "the impression said left"},
], ids=["both kinds", "neither kind", "unknown step", "text in ruleIds", "deadline not ISO",
        "refused with no reason", "reason on another step", "text in reason"])
def test_a_malformed_push_is_rejected_and_stores_nothing(fields):
    store = PriorityStore(":memory:")
    assert _push(_client(store=store), **fields).status_code == 422
    assert store.all_step_states() == {} and store.all_read_states() == {}
    assert store.all_refusals() == {}


def test_archiving_clears_the_step():
    store, client = _one_study()
    _push(client, state="HELD", ruleIds=["critical-comm-required"])
    _push(client, readState="ARCHIVED")
    it = client.get("/worklist").json()["items"][0]
    assert it["readState"] == "ARCHIVED"
    assert it["step"] is None and it["stepRuleIds"] == []


def test_clearing_the_state_also_clears_the_step():
    """A restaged study is back to unread, not "held" (the run-book reset path)."""
    store, client = _one_study()
    _push(client, state="SIGNED")
    assert client.delete("/state/1.2.3").status_code == 204
    assert client.get("/worklist").json()["items"][0]["step"] is None


def test_a_late_older_step_does_not_overwrite_a_newer_one():
    store, client = _one_study()
    _push(client, state="HELD", ruleIds=["impression-section-present"],
          changedAt="2026-11-28T10:05:00+00:00")
    _push(client, state="SIGNED", changedAt="2026-11-28T10:00:00+00:00")
    assert client.get("/worklist").json()["items"][0]["step"] == "HELD"


# --- #159: a sign the bridge refused --------------------------------------------------------

def _refuse(client, reason="impression_missing", changedAt="2026-11-28T10:10:00+00:00"):
    return _push(client, state="SIGN_REFUSED", reason=reason, changedAt=changedAt)


def test_a_refused_sign_is_served_with_its_reason_over_the_orchestrators_step():
    store, client = _one_study()
    _push(client, state="AI_DRAFT_READY")
    assert _refuse(client).status_code == 204
    it = client.get("/worklist").json()["items"][0]
    assert (it["step"], it["stepReason"], it["stepAt"]) == (
        "SIGN_REFUSED", "impression_missing", "2026-11-28T10:10:00+00:00")
    assert it["readState"] is None and it["stepRuleIds"] == [] and it["stepDeadline"] is None


def test_clearing_the_refusal_brings_back_the_orchestrators_step():
    store, client = _one_study()
    _push(client, state="HELD", ruleIds=["critical-comm-required"])
    _refuse(client, reason="stale_final")
    assert client.delete("/state/1.2.3/refusal").status_code == 204
    it = client.get("/worklist").json()["items"][0]
    assert (it["step"], it["stepRuleIds"], it["stepReason"]) == (
        "HELD", ["critical-comm-required"], None)


def test_a_refused_sign_survives_archiving_and_keeps_the_row_in_the_to_read_block():
    """The stale-final case: the rehearsal's finalize let the workflow archive, and only then did
    the radiologist sign. "Read" is what hid the lost sign, so the refusal must outlast it."""
    store = PriorityStore(":memory:")
    store.put("refused-routine", "wf_1", "ROUTINE", 30, "t")
    store.put("unread-stat", "wf_2", "STAT", 90, "t")
    store.put("read-stat", "wf_3", "STAT", 95, "t")
    store.put_read_state("read-stat", "wf_3", "ARCHIVED", "2026-11-28T10:00:00+00:00", "t")
    client = _client(orthanc=FakeOrthanc([_lean("refused-routine"), _lean("unread-stat"),
                                          _lean("read-stat")]), store=store)
    _push(client, uid="refused-routine", state="SIGN_REFUSED", reason="stale_final")
    _push(client, uid="refused-routine", readState="ARCHIVED")
    items = client.get("/worklist").json()["items"]
    assert [it["studyInstanceUID"] for it in items] == ["unread-stat", "refused-routine", "read-stat"]
    refused = items[1]
    assert refused["readState"] == "ARCHIVED" and refused["step"] == "SIGN_REFUSED"


def test_a_restage_clears_the_refusal_too():
    store, client = _one_study()
    _refuse(client)
    assert client.delete("/state/1.2.3").status_code == 204
    assert client.get("/worklist").json()["items"][0]["step"] is None
    assert store.all_refusals() == {}


def test_a_signed_study_leaves_the_to_read_block_but_a_draft_ready_one_stays():
    """#158's first acceptance criterion: a signed study leaves the to-read block at the sign, not
    at ARCHIVED. A draft-ready study has not been read, so it keeps its place."""
    store = PriorityStore(":memory:")
    store.put("signed-stat", "wf_1", "STAT", 100, "t")
    store.put("draft-stat", "wf_2", "STAT", 80, "t")
    store.put("unread-routine", "wf_3", "ROUTINE", 40, "t")
    store.put_step_state("signed-stat", "wf_1", "SIGNED", [], None, "2026-11-28T10:00:00+00:00", "t")
    store.put_step_state("draft-stat", "wf_2", "AI_DRAFT_READY", [], None, "2026-11-28T10:00:00+00:00", "t")
    orthanc = FakeOrthanc([_lean("signed-stat"), _lean("draft-stat"), _lean("unread-routine")])
    items = _client(orthanc=orthanc, store=store).get("/worklist").json()["items"]
    assert [it["studyInstanceUID"] for it in items] == ["draft-stat", "unread-routine", "signed-stat"]


_SORT_CASES = json.loads((Path(__file__).parent / "fixtures" / "sort_cases.json").read_text())


def test_the_server_sort_matches_the_cases_the_viewer_sort_is_held_to():
    """The same file drives sortByPriority's test in the viewer (#108's lesson: the two sorts are
    one change). If this fails after a sort edit, the viewer's must change with it."""
    store = PriorityStore(":memory:")
    for case in _SORT_CASES["items"]:
        uid = case["studyInstanceUID"]
        store.put(uid, f"wf_{uid}", case["priorityTier"], case["priorityScore"], "t")
        if case["readState"]:
            store.put_read_state(uid, f"wf_{uid}", case["readState"], "2026-11-28T10:00:00+00:00", "t")
        if case["step"] == "SIGN_REFUSED":
            store.put_refusal(uid, f"wf_{uid}", "stale_final", "2026-11-28T10:00:00+00:00", "t")
        elif case["step"]:
            store.put_step_state(uid, f"wf_{uid}", case["step"], [], None, "2026-11-28T10:00:00+00:00", "t")
    orthanc = FakeOrthanc([_lean(c["studyInstanceUID"], study_date=c["studyDate"])
                           for c in _SORT_CASES["items"]])
    items = _client(orthanc=orthanc, store=store).get("/worklist").json()["items"]
    assert [it["studyInstanceUID"] for it in items] == _SORT_CASES["expectedOrder"]


# --- #107 additions: /worklist joins aiFindings ---

def _publish_findings(findings_store, uid: str, findings: list[dict],
                      overall_status: str = "COMPLETE") -> None:
    """Fill the findings store as if the orchestrator's publish_findings_activity had run
    for this study. Same call the /findings router makes on POST."""
    findings_store.put(
        study_instance_uid=uid,
        workflow_id=f"wf_{uid}",
        findings=findings,
        overall_status=overall_status,
        generated_at="2026-08-09T12:00:00Z",
        updated_at="2026-08-09T12:00:00Z",
    )


def test_worklist_carries_ai_findings_with_margin_fields():
    """#107: the whole point of joining findings onto the row is to hand the UI the CAD
    margin. rawScore and opThreshold must survive the store -> /worklist round trip so the
    row can render a raw-to-op ratio badge instead of a bare "positive exists" hint."""
    orthanc = FakeOrthanc(studies=[_lean("uid-1", accession="acc-1")])
    findings_store = FindingsStore(":memory:")
    _publish_findings(findings_store, "uid-1", findings=[
        {
            "toolId": "pneumothorax-detect",
            "label": "Pneumothorax (screening p=0.51, raw 0.0298 vs op 0.0098)",
            "confidence": 0.51,
            "rawScore": 0.0298,
            "opThreshold": 0.0098,
            "evidenceRef": "orthanc:instance/i-1",
            "status": "COMPLETE",
        },
    ])

    r = _client(orthanc=orthanc, findings_store=findings_store).get("/worklist")
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 1
    ai = items[0]["aiFindings"]
    assert ai is not None
    assert ai["overallStatus"] == "COMPLETE"
    f = ai["findings"][0]
    assert f["rawScore"] == 0.0298
    assert f["opThreshold"] == 0.0098
    assert f["confidence"] == 0.51


def test_worklist_ai_findings_is_null_when_workflow_has_not_published():
    """A study that Orthanc knows about but interpretation has not yet run on gets a null
    aiFindings on the row. The UI fallback for null is silence -- an empty badge slot,
    never a fabricated one. This distinguishes "not yet" from "ran and found nothing"
    (which returns an object with overallStatus STUBBED)."""
    orthanc = FakeOrthanc(studies=[_lean("uid-not-yet")])
    r = _client(orthanc=orthanc).get("/worklist")
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 1
    assert items[0]["aiFindings"] is None


def test_worklist_ai_findings_present_but_all_stubbed():
    """A study where the tools ran and produced no COMPLETE finding gets an aiFindings
    object with overallStatus STUBBED and no COMPLETE entries. The UI's row-side render
    ignores STUBBED (silence, same rendering policy as the viewer banner) -- but the
    aiFindings blob is present, distinguishing this from a "not yet published" study.
    Row-side silence looks the same in both cases; the distinction matters for anyone
    reading /worklist directly (dashboards, tests)."""
    orthanc = FakeOrthanc(studies=[_lean("uid-neg")])
    findings_store = FindingsStore(":memory:")
    _publish_findings(findings_store, "uid-neg", overall_status="STUBBED", findings=[
        {
            "toolId": "pneumothorax-detect",
            "label": "Pneumothorax screening negative (p=0.12 < 0.5, raw 0.0055 vs op 0.0098)",
            "confidence": None,
            "rawScore": 0.0055,
            "opThreshold": 0.0098,
            "evidenceRef": "orthanc:instance/i-neg",
            "status": "STUBBED",
        },
    ])

    r = _client(orthanc=orthanc, findings_store=findings_store).get("/worklist")
    items = r.json()["items"]
    ai = items[0]["aiFindings"]
    assert ai is not None
    assert ai["overallStatus"] == "STUBBED"
    # Negatives still carry rawScore/opThreshold so a downstream that wants to rank
    # confident-negatives can (a separate decision, #107 does not take it here).
    assert ai["findings"][0]["rawScore"] == 0.0055
    assert ai["findings"][0]["opThreshold"] == 0.0098
    assert ai["findings"][0]["status"] == "STUBBED"


def test_worklist_ai_findings_fallback_when_margin_fields_null():
    """A COMPLETE finding from a tool without an operating point (referral rule, stub, or
    no-torch lane) has rawScore/opThreshold null. Must still surface on /worklist -- the
    UI's fallback renders a plain "AI+" badge in this case, but for that to trigger the
    field has to reach the row at all. Guards against a future validator that treats null
    margins as invalid and drops the finding."""
    orthanc = FakeOrthanc(studies=[_lean("uid-rule")])
    findings_store = FindingsStore(":memory:")
    _publish_findings(findings_store, "uid-rule", findings=[
        {
            "toolId": "referral-rule-consolidation",
            "label": "Suspected consolidation (referral reason)",
            "confidence": None,
            "rawScore": None,
            "opThreshold": None,
            "evidenceRef": None,
            "status": "COMPLETE",
        },
    ])

    r = _client(orthanc=orthanc, findings_store=findings_store).get("/worklist")
    items = r.json()["items"]
    f = items[0]["aiFindings"]["findings"][0]
    assert f["status"] == "COMPLETE"
    assert f["rawScore"] is None
    assert f["opThreshold"] is None


def test_worklist_join_uses_single_query_no_n_plus_one(monkeypatch):
    """The /worklist row assembly must call findings_store.all() once, not one get() per
    study, or the join grows O(N) SQL round trips on cohort scale. Same guard as the
    priority store's all() and read-state's all() joins. Pins the shape @sunbiz specified
    when he asked for the join to mirror the existing pattern."""
    orthanc = FakeOrthanc(studies=[_lean(f"uid-{i}") for i in range(5)])
    findings_store = FindingsStore(":memory:")
    call_count = {"all": 0, "get": 0}
    original_all = findings_store.all
    original_get = findings_store.get

    def counting_all():
        call_count["all"] += 1
        return original_all()

    def counting_get(uid):
        call_count["get"] += 1
        return original_get(uid)

    monkeypatch.setattr(findings_store, "all", counting_all)
    monkeypatch.setattr(findings_store, "get", counting_get)

    r = _client(orthanc=orthanc, findings_store=findings_store).get("/worklist")
    assert r.status_code == 200
    assert call_count["all"] == 1, "single all() query, not per-study"
    assert call_count["get"] == 0, "get() must not be used in the /worklist loop"
