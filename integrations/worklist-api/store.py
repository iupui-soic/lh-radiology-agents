"""Durable priority store for the Worklist API (M2 issue #20).

The orchestrator is the source of truth for reading priority — see the CLAUDE.md
locked decision "Worklist priority source of truth = orchestrator state". Once
the triage agent produces a `priorityScore` for a study, the workflow's
`publish_priority_activity` (orchestrator/activities.py) publishes it here, and
the Worklist API's `GET /worklist` reads back from this store to sort the OHIF
reading list.

Design mirrors `orchestrator/ingress_store.py`:
  * SQLite (stdlib, no new dependency)
  * WAL + synchronous=FULL so a committed write survives a Worklist API restart
  * single-process access is sufficient today; swap for Redis/Postgres in M3
    when the API scales horizontally — callers depend only on the method surface

No PHI: only IDs + tier + score. The full StudyContext lives in Temporal; this
store answers "what tier/score for this Study Instance UID?" — everything else
about the study comes from Orthanc at read time.

Owner: Parvati.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from typing import Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS study_priority (
    study_instance_uid TEXT PRIMARY KEY,
    workflow_id        TEXT NOT NULL,
    tier               TEXT NOT NULL,
    score              INTEGER NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_study_priority_wf ON study_priority (workflow_id);

-- The read-complete signal (#108). Kept in its own table rather than as a column on
-- study_priority because the two are published at OPPOSITE ends of the workflow: priority lands
-- on the way to READY_FOR_READ, read-state at ARCHIVED. A study can legitimately have either
-- one without the other (priority published but never read; a read study whose priority publish
-- was lost to a blip), and a column would have forced one of those into a fake default row.
CREATE TABLE IF NOT EXISTS study_read_state (
    study_instance_uid TEXT PRIMARY KEY,
    workflow_id        TEXT NOT NULL,
    read_state         TEXT NOT NULL,
    changed_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_study_read_state_wf ON study_read_state (workflow_id);

-- The step before ARCHIVED (#158): AI_DRAFT_READY, SIGNED, HELD or AWAITING_ACK. Apart from
-- study_read_state because readState keeps its #108 meaning: that table says THAT the read
-- finished, this one says where the study is until then. rule_ids is a JSON array of rule ids
-- (HELD only; ids, never report text) and deadline the ack deadline (AWAITING_ACK only).
-- CREATE IF NOT EXISTS, so an existing worklist.sqlite gains the table on the next start.
CREATE TABLE IF NOT EXISTS study_step_state (
    study_instance_uid TEXT PRIMARY KEY,
    workflow_id        TEXT NOT NULL,
    step               TEXT NOT NULL,
    rule_ids           TEXT NOT NULL,
    deadline           TEXT,
    changed_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_study_step_state_wf ON study_step_state (workflow_id);

-- The ledger Task a study's critical-result clock is on, while it awaits acknowledgement (#182).
-- The ack page only knows the Task, and this is how it finds the workflow whose ack wait to wake.
-- One row per study: an escalation's AWAITING_ACK push moves it to the on-call Task. Cleared with
-- the step. Its own table, so an existing worklist.sqlite gains it without an ALTER.
CREATE TABLE IF NOT EXISTS study_ack_task (
    study_instance_uid TEXT PRIMARY KEY,
    ack_task_id        TEXT NOT NULL,
    workflow_id        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_study_ack_task_task ON study_ack_task (ack_task_id);

-- A RIS sign that ris-sign-bridge refused to project (#159), served as the SIGN_REFUSED step.
-- Apart from study_step_state because the two have different writers: the orchestrator's steps
-- carry on underneath (a stale-final refusal can land while the rehearsal's workflow is still
-- publishing), archiving does not clear it, and when the bridge takes it off the row shows the
-- orchestrator's step again. reason is a code (impression_missing, stale_final), never text.
CREATE TABLE IF NOT EXISTS study_sign_refusal (
    study_instance_uid TEXT PRIMARY KEY,
    workflow_id        TEXT NOT NULL,
    reason             TEXT NOT NULL,
    changed_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
"""


def _older(candidate: str, stored: str) -> bool:
    """True when `candidate` is strictly earlier than `stored`. Unparseable times never count as
    older: dropping a push on a parse quirk would hide a real state change."""
    try:
        return datetime.fromisoformat(candidate) < datetime.fromisoformat(stored)
    except (TypeError, ValueError):
        return False


def _not_later(candidate: str, stored: str) -> bool:
    """True when `candidate` is at or before `stored`. Unparseable times never count, as in
    `_older`."""
    try:
        return datetime.fromisoformat(candidate) <= datetime.fromisoformat(stored)
    except (TypeError, ValueError):
        return False


class PriorityStore:
    """The Worklist API's local priority index."""

    def __init__(self, path: str) -> None:
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(_SCHEMA)
        self._db.commit()

    def put(self, study_instance_uid: str, workflow_id: str,
            tier: str, score: int, updated_at: str) -> None:
        """Upsert (a re-fired triage would carry the current score, which wins)."""
        self._db.execute(
            "INSERT INTO study_priority "
            "  (study_instance_uid, workflow_id, tier, score, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(study_instance_uid) DO UPDATE SET "
            "  workflow_id = excluded.workflow_id, "
            "  tier        = excluded.tier, "
            "  score       = excluded.score, "
            "  updated_at  = excluded.updated_at",
            (study_instance_uid, workflow_id, tier, score, updated_at),
        )
        self._db.commit()

    def get(self, study_instance_uid: str) -> Optional[dict]:
        row = self._db.execute(
            "SELECT study_instance_uid, workflow_id, tier, score, updated_at "
            "FROM study_priority WHERE study_instance_uid = ?",
            (study_instance_uid,),
        ).fetchone()
        if not row:
            return None
        return {"studyInstanceUID": row[0], "workflowId": row[1],
                "priorityTier": row[2], "priorityScore": row[3],
                "updatedAt": row[4]}

    def all(self) -> dict[str, dict]:
        """Map from StudyInstanceUID to priority record. Used by the join in
        `/worklist` — single query, no N+1."""
        rows = self._db.execute(
            "SELECT study_instance_uid, workflow_id, tier, score, updated_at "
            "FROM study_priority").fetchall()
        return {r[0]: {"studyInstanceUID": r[0], "workflowId": r[1],
                       "priorityTier": r[2], "priorityScore": r[3],
                       "updatedAt": r[4]} for r in rows}

    def put_read_state(self, study_instance_uid: str, workflow_id: str,
                       read_state: str, changed_at: str, updated_at: str) -> None:
        """Upsert the study's terminal workflow state (#108).

        Upsert rather than insert-once because a restaged study is re-read: the run-book reset
        path returns a report to preliminary and re-fires the study, and that second read must
        overwrite the first one's record instead of colliding on the primary key."""
        self._db.execute(
            "INSERT INTO study_read_state "
            "  (study_instance_uid, workflow_id, read_state, changed_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(study_instance_uid) DO UPDATE SET "
            "  workflow_id = excluded.workflow_id, "
            "  read_state  = excluded.read_state, "
            "  changed_at  = excluded.changed_at, "
            "  updated_at  = excluded.updated_at",
            (study_instance_uid, workflow_id, read_state, changed_at, updated_at),
        )
        self._db.commit()

    def clear_read_state(self, study_instance_uid: str) -> None:
        """Drop a study's read record, returning it to the unread worklist.

        The restage path needs this: `report_seeder.py restage` puts a study back for a fresh
        read, and without a way to clear the record the row would stay marked read through every
        rehearsal after the first."""
        self._db.execute(
            "DELETE FROM study_read_state WHERE study_instance_uid = ?", (study_instance_uid,))
        self._db.commit()

    def all_read_states(self) -> dict[str, dict]:
        """Map from StudyInstanceUID to read-state record, for the `/worklist` join."""
        rows = self._db.execute(
            "SELECT study_instance_uid, workflow_id, read_state, changed_at, updated_at "
            "FROM study_read_state").fetchall()
        return {r[0]: {"studyInstanceUID": r[0], "workflowId": r[1], "readState": r[2],
                       "readStateChangedAt": r[3], "updatedAt": r[4]} for r in rows}

    def put_step_state(self, study_instance_uid: str, workflow_id: str, step: str,
                       rule_ids: list[str], deadline: Optional[str], changed_at: str,
                       updated_at: str) -> bool:
        """Upsert the study's latest step (#158). Returns False, storing nothing, when the push
        is older than the step already stored: one workflow publishes its steps in order, but an
        activity attempt that timed out and finished late could otherwise land a stale step (a
        SIGNED after the HELD that followed it). A restaged study is cleared first (clear_step_state)
        and its new workflow publishes later times, so its first step always lands.

        #206: also refused when the push is not later than the study's read state. Archiving
        clears the step, so after it there was no stored step to compare with, and a late attempt
        landed a stale "awaiting acknowledgement" beside the finished read. The read state's time
        is compared, not merely its presence: a study read again by a new workflow publishes later
        times, and its steps must still land."""
        row = self._db.execute(
            "SELECT changed_at FROM study_step_state WHERE study_instance_uid = ?",
            (study_instance_uid,)).fetchone()
        if row and _older(changed_at, row[0]):
            return False
        read = self._db.execute(
            "SELECT changed_at FROM study_read_state WHERE study_instance_uid = ?",
            (study_instance_uid,)).fetchone()
        if read and _not_later(changed_at, read[0]):
            return False
        self._db.execute(
            "INSERT INTO study_step_state "
            "  (study_instance_uid, workflow_id, step, rule_ids, deadline, changed_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(study_instance_uid) DO UPDATE SET "
            "  workflow_id = excluded.workflow_id, "
            "  step        = excluded.step, "
            "  rule_ids    = excluded.rule_ids, "
            "  deadline    = excluded.deadline, "
            "  changed_at  = excluded.changed_at, "
            "  updated_at  = excluded.updated_at",
            (study_instance_uid, workflow_id, step, json.dumps(list(rule_ids)), deadline,
             changed_at, updated_at),
        )
        self._db.commit()
        return True

    def clear_step_state(self, study_instance_uid: str) -> None:
        """Drop a study's step: when it archives (readState takes over) or is restaged. Its ack
        Task goes with it (#182): nothing is waiting on that Task any more."""
        self._db.execute(
            "DELETE FROM study_step_state WHERE study_instance_uid = ?", (study_instance_uid,))
        self._db.execute(
            "DELETE FROM study_ack_task WHERE study_instance_uid = ?", (study_instance_uid,))
        self._db.commit()

    def put_ack_task(self, study_instance_uid: str, workflow_id: str, ack_task_id: str) -> None:
        """The ledger Task the study's clock is on now (#182), replacing any earlier one."""
        self._db.execute(
            "INSERT INTO study_ack_task (study_instance_uid, ack_task_id, workflow_id) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(study_instance_uid) DO UPDATE SET "
            "  ack_task_id = excluded.ack_task_id, "
            "  workflow_id = excluded.workflow_id",
            (study_instance_uid, ack_task_id, workflow_id),
        )
        self._db.commit()

    def workflow_for_ack_task(self, ack_task_id: str) -> Optional[str]:
        """The workflow waiting on `ack_task_id`, or None when no study's clock is on it: it was
        never published, the study has archived, or an escalation moved the clock on (#182)."""
        row = self._db.execute(
            "SELECT workflow_id FROM study_ack_task WHERE ack_task_id = ?",
            (ack_task_id,)).fetchone()
        return row[0] if row else None

    def all_step_states(self) -> dict[str, dict]:
        """Map from StudyInstanceUID to its latest step (#158), for the `/worklist` join."""
        rows = self._db.execute(
            "SELECT study_instance_uid, workflow_id, step, rule_ids, deadline, changed_at "
            "FROM study_step_state").fetchall()
        return {r[0]: {"studyInstanceUID": r[0], "workflowId": r[1], "step": r[2],
                       "ruleIds": json.loads(r[3]), "deadline": r[4], "stepChangedAt": r[5]}
                for r in rows}

    def put_refusal(self, study_instance_uid: str, workflow_id: str, reason: str,
                    changed_at: str, updated_at: str) -> None:
        """Upsert the study's refused sign (#159). The bridge publishes on the first refusal and
        when the reason changes, so the latest push is the current reason."""
        self._db.execute(
            "INSERT INTO study_sign_refusal "
            "  (study_instance_uid, workflow_id, reason, changed_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(study_instance_uid) DO UPDATE SET "
            "  workflow_id = excluded.workflow_id, "
            "  reason      = excluded.reason, "
            "  changed_at  = excluded.changed_at, "
            "  updated_at  = excluded.updated_at",
            (study_instance_uid, workflow_id, reason, changed_at, updated_at),
        )
        self._db.commit()

    def clear_refusal(self, study_instance_uid: str) -> None:
        """Drop a study's refused sign: the sign landed, its report was voided, or a restage."""
        self._db.execute(
            "DELETE FROM study_sign_refusal WHERE study_instance_uid = ?", (study_instance_uid,))
        self._db.commit()

    def all_refusals(self) -> dict[str, dict]:
        """Map from StudyInstanceUID to its refused sign (#159), for the `/worklist` join."""
        rows = self._db.execute(
            "SELECT study_instance_uid, workflow_id, reason, changed_at "
            "FROM study_sign_refusal").fetchall()
        return {r[0]: {"studyInstanceUID": r[0], "workflowId": r[1], "reason": r[2],
                       "changedAt": r[3]} for r in rows}

    def size(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM study_priority").fetchone()[0]

    def get_by_workflow_id(self, workflow_id: str) -> Optional[dict]:
        """Look up cached priority, step, and read-state by workflowId (#160)."""
        prio = self._db.execute(
            "SELECT study_instance_uid, tier, score, updated_at "
            "FROM study_priority WHERE workflow_id = ? LIMIT 1",
            (workflow_id,),
        ).fetchone()
        step = self._db.execute(
            "SELECT study_instance_uid, step, rule_ids, deadline, changed_at "
            "FROM study_step_state WHERE workflow_id = ? LIMIT 1",
            (workflow_id,),
        ).fetchone()
        read = self._db.execute(
            "SELECT study_instance_uid, read_state, changed_at "
            "FROM study_read_state WHERE workflow_id = ? LIMIT 1",
            (workflow_id,),
        ).fetchone()
        if not (prio or step or read):
            return None
        uid = (prio[0] if prio else None) or (step[0] if step else None) or (read[0] if read else None)
        out: dict = {"workflowId": workflow_id, "studyInstanceUID": uid}
        if prio:
            out["priorityTier"] = prio[1]
            out["priorityScore"] = prio[2]
            out["priorityUpdatedAt"] = prio[3]
        if step:
            out["step"] = step[1]
            out["ruleIds"] = json.loads(step[2])
            out["deadline"] = step[3]
            out["stepChangedAt"] = step[4]
        if read:
            out["readState"] = read[1]
            out["readStateChangedAt"] = read[2]
        return out

    def close(self) -> None:
        self._db.close()
