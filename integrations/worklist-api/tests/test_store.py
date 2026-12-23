"""Priority store unit tests. In-memory DB per test (no fixture teardown needed)."""
from __future__ import annotations

from store import PriorityStore


def _fresh() -> PriorityStore:
    return PriorityStore(":memory:")


def test_put_then_get_round_trip():
    s = _fresh()
    s.put("1.2.3", "wf_1", "STAT", 95, "2026-07-10T00:00:00Z")
    got = s.get("1.2.3")
    assert got == {"studyInstanceUID": "1.2.3", "workflowId": "wf_1",
                   "priorityTier": "STAT", "priorityScore": 95,
                   "updatedAt": "2026-07-10T00:00:00Z"}


def test_get_unknown_returns_none():
    assert _fresh().get("does-not-exist") is None


def test_put_is_idempotent_upsert():
    """A re-fired triage (retry, workflow re-run) must not duplicate rows —
    same studyInstanceUID upserts the current tier/score."""
    s = _fresh()
    s.put("1.2.3", "wf_1", "ROUTINE", 50, "2026-07-10T00:00:00Z")
    s.put("1.2.3", "wf_1", "URGENT",  72, "2026-07-10T01:00:00Z")
    assert s.size() == 1
    assert s.get("1.2.3")["priorityTier"] == "URGENT"
    assert s.get("1.2.3")["priorityScore"] == 72


def test_all_returns_dict_keyed_by_uid():
    """`all()` is the single-query join used by /worklist — must return every
    study, keyed for O(1) lookup."""
    s = _fresh()
    s.put("uid1", "wf_1", "STAT",    95, "t1")
    s.put("uid2", "wf_2", "URGENT",  70, "t2")
    s.put("uid3", "wf_3", "ROUTINE", 40, "t3")
    got = s.all()
    assert set(got.keys()) == {"uid1", "uid2", "uid3"}
    assert got["uid1"]["priorityTier"] == "STAT"
    assert got["uid2"]["priorityScore"] == 70
    assert got["uid3"]["workflowId"] == "wf_3"


def test_size_reflects_upserts():
    s = _fresh()
    assert s.size() == 0
    s.put("uid1", "wf", "STAT", 90, "t")
    assert s.size() == 1
    s.put("uid1", "wf", "URGENT", 70, "t")  # upsert same UID
    assert s.size() == 1
    s.put("uid2", "wf", "ROUTINE", 50, "t")
    assert s.size() == 2


def test_durability_across_reopen(tmp_path):
    """A committed write must survive a Worklist API restart. Not testable
    with :memory:, so we use a tmp_path DB and reopen it."""
    path = str(tmp_path / "priority.sqlite")
    s = PriorityStore(path)
    s.put("uid1", "wf_1", "STAT", 90, "t")
    s.close()

    s2 = PriorityStore(path)
    assert s2.get("uid1") == {"studyInstanceUID": "uid1", "workflowId": "wf_1",
                              "priorityTier": "STAT", "priorityScore": 90,
                              "updatedAt": "t"}


# --- #158: the step store ----------------------------------------------------

def test_step_round_trip_keeps_rule_ids_as_a_list():
    s = _fresh()
    assert s.put_step_state("uid1", "wf_1", "HELD", ["critical-comm-required", "empty-impression"],
                            None, "2026-11-28T10:00:00+00:00", "t") is True
    assert s.all_step_states()["uid1"] == {
        "studyInstanceUID": "uid1", "workflowId": "wf_1", "step": "HELD",
        "ruleIds": ["critical-comm-required", "empty-impression"], "deadline": None,
        "stepChangedAt": "2026-11-28T10:00:00+00:00"}


def test_an_older_step_is_ignored_and_an_equal_or_newer_one_lands():
    s = _fresh()
    s.put_step_state("uid1", "wf_1", "HELD", [], None, "2026-11-28T10:05:00+00:00", "t")
    assert s.put_step_state("uid1", "wf_1", "SIGNED", [], None, "2026-11-28T10:00:00+00:00", "t") is False
    assert s.all_step_states()["uid1"]["step"] == "HELD"
    assert s.put_step_state("uid1", "wf_1", "AWAITING_ACK", [], "2026-11-28T11:05:00+00:00",
                            "2026-11-28T10:05:00+00:00", "t") is True
    assert s.all_step_states()["uid1"]["step"] == "AWAITING_ACK"


# --- #206: a step that arrives after the study archived ---------------------------------------
# Archiving clears the step, so a late attempt had nothing to be compared with and landed a stale
# step beside the finished read. The read state's time is the bar now; a later workflow clears it.

def test_a_step_not_later_than_the_read_state_is_not_stored():
    s = _fresh()
    s.put_read_state("uid1", "wf_1", "ARCHIVED", "2026-11-28T10:30:00+00:00", "t")
    # older than the archive: the late attempt #206 describes
    assert s.put_step_state("uid1", "wf_1", "AWAITING_ACK", [], "2026-11-28T11:00:00+00:00",
                            "2026-11-28T10:20:00+00:00", "t") is False
    # at the same instant: not later, so not stored either
    assert s.put_step_state("uid1", "wf_1", "SIGNED", [], None,
                            "2026-11-28T10:30:00+00:00", "t") is False
    assert "uid1" not in s.all_step_states()


def test_a_step_from_a_later_workflow_on_the_same_study_is_stored():
    """Times are compared, not just the read state's presence: a study read again by a new
    workflow publishes later times, and its steps must land."""
    s = _fresh()
    s.put_read_state("uid1", "wf_1", "ARCHIVED", "2026-11-28T10:30:00+00:00", "t")
    assert s.put_step_state("uid1", "wf_2", "AI_DRAFT_READY", [], None,
                            "2026-11-29T09:00:00+00:00", "t") is True
    assert s.all_step_states()["uid1"]["workflowId"] == "wf_2"


def test_an_unparseable_step_time_is_not_refused_by_the_read_state():
    s = _fresh()
    s.put_read_state("uid1", "wf_1", "ARCHIVED", "2026-11-28T10:30:00+00:00", "t")
    assert s.put_step_state("uid1", "wf_1", "SIGNED", [], None, "not-a-time", "t") is True


def test_an_unparseable_time_never_counts_as_older():
    """Dropping a push on a parse quirk would hide a real state change."""
    s = _fresh()
    s.put_step_state("uid1", "wf_1", "SIGNED", [], None, "not-a-time", "t")
    assert s.put_step_state("uid1", "wf_1", "HELD", [], None, "2026-11-28T10:00:00+00:00", "t") is True


def test_a_worklist_db_created_before_158_gains_the_step_table(tmp_path):
    """Deployed hosts already have worklist.sqlite; the new table must appear on the next start
    without a migration step, and the existing rows must survive."""
    import sqlite3
    path = str(tmp_path / "worklist.sqlite")
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE study_priority (study_instance_uid TEXT PRIMARY KEY, workflow_id TEXT NOT NULL,"
        " tier TEXT NOT NULL, score INTEGER NOT NULL, updated_at TEXT NOT NULL);"
        "INSERT INTO study_priority VALUES ('uid1', 'wf_1', 'STAT', 90, 't');")
    old.commit()
    old.close()
    s = PriorityStore(path)
    assert s.get("uid1")["priorityTier"] == "STAT"
    assert s.put_step_state("uid1", "wf_1", "SIGNED", [], None, "2026-11-28T10:00:00+00:00", "t")
    assert s.all_step_states()["uid1"]["step"] == "SIGNED"


def test_a_refusal_round_trips_and_clears_without_touching_the_step():
    """#159: the bridge's refused sign lives beside the orchestrator's step, not in its place."""
    s = _fresh()
    s.put_step_state("uid1", "wf_1", "AI_DRAFT_READY", [], None, "2026-11-28T10:00:00+00:00", "t")
    s.put_refusal("uid1", "wf_1", "impression_missing", "2026-11-28T10:05:00+00:00", "t")
    s.put_refusal("uid1", "wf_1", "stale_final", "2026-11-28T10:06:00+00:00", "t")
    assert s.all_refusals() == {"uid1": {"studyInstanceUID": "uid1", "workflowId": "wf_1",
                                         "reason": "stale_final",
                                         "changedAt": "2026-11-28T10:06:00+00:00"}}
    s.clear_refusal("uid1")
    assert s.all_refusals() == {}
    assert s.all_step_states()["uid1"]["step"] == "AI_DRAFT_READY"


# --- #182: the ack Task, so the ack page can find the workflow -----------------------------------

def test_the_ack_task_maps_to_its_workflow_and_an_escalation_moves_it():
    s = _fresh()
    assert s.workflow_for_ack_task("t1") is None
    s.put_ack_task("1.2.3", "wf_1", "t1")
    assert s.workflow_for_ack_task("t1") == "wf_1"
    s.put_ack_task("1.2.3", "wf_1", "t2")            # escalated: the clock is on on-call's Task now
    assert s.workflow_for_ack_task("t1") is None
    assert s.workflow_for_ack_task("t2") == "wf_1"


def test_the_ack_task_goes_with_the_step():
    s = _fresh()
    s.put_step_state("1.2.3", "wf_1", "AWAITING_ACK", [], "2026-11-28T11:00:00+00:00", "t", "t")
    s.put_ack_task("1.2.3", "wf_1", "t1")
    s.clear_step_state("1.2.3")                       # archived or restaged
    assert s.workflow_for_ack_task("t1") is None


def test_a_worklist_db_created_before_182_gains_the_ack_task_table(tmp_path):
    path = str(tmp_path / "worklist.sqlite")
    PriorityStore(path)._db.execute("DROP TABLE study_ack_task")
    s = PriorityStore(path)                           # the next start creates it
    s.put_ack_task("1.2.3", "wf_1", "t1")
    assert s.workflow_for_ack_task("t1") == "wf_1"
