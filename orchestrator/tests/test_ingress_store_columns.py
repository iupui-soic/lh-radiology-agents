"""The ingress store's columns on a fresh file and on an older one (#205).

`failed_signals.signal` was added by a migration only, so every NEW store also ran the ALTER, and
the ingress and two worker activities opening a new file at the same moment could race on it
("duplicate column name: signal"). A fresh store now has the column from `_SCHEMA`, and a racing
ALTER that finds the column already added is not an error.
"""
from __future__ import annotations

import sqlite3

import pytest

import orchestrator.ingress_store as ingress_store
from orchestrator.ingress_store import IngressStore, KIND_SIGNOFF_DROP


def _columns(db_path: str, table: str) -> set[str]:
    con = sqlite3.connect(db_path)
    try:
        return {row[1] for row in con.execute(f"PRAGMA table_info({table})")}
    finally:
        con.close()


def test_a_fresh_store_has_the_signal_column_without_running_alter(tmp_path, monkeypatch):
    statements: list[str] = []
    real_connect = sqlite3.connect

    def traced(*args, **kwargs):
        con = real_connect(*args, **kwargs)
        con.set_trace_callback(statements.append)
        return con

    monkeypatch.setattr(ingress_store.sqlite3, "connect", traced)
    path = str(tmp_path / "fresh.sqlite")
    IngressStore(path).close()
    assert any("CREATE TABLE IF NOT EXISTS failed_signals" in s for s in statements)  # trace works
    assert not [s for s in statements if s.lstrip().upper().startswith("ALTER")]
    assert "signal" in _columns(path, "failed_signals")
    assert "kind" in _columns(path, "dead_letters")


def test_a_store_from_before_both_columns_still_gains_them(tmp_path):
    path = str(tmp_path / "old.sqlite")
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE failed_signals (
            report_id    TEXT PRIMARY KEY,
            workflow_id  TEXT NOT NULL,
            first_seen   TEXT NOT NULL,
            last_attempt TEXT NOT NULL,
            attempts     INTEGER NOT NULL DEFAULT 1
        );
        INSERT INTO failed_signals VALUES ('DiagnosticReport/9', 'wf_old', 't0', 't1', 2);
        CREATE TABLE dead_letters (
            report_id   TEXT PRIMARY KEY,
            workflow_id TEXT NOT NULL,
            attempts    INTEGER NOT NULL,
            reason      TEXT NOT NULL,
            dropped_at  TEXT NOT NULL
        );
    """)
    old.commit()
    old.close()
    IngressStore(path).close()
    assert "signal" in _columns(path, "failed_signals")
    assert "kind" in _columns(path, "dead_letters")
    con = sqlite3.connect(path)
    try:
        assert con.execute("SELECT signal FROM failed_signals").fetchall() == [("final",)]
    finally:
        con.close()
    assert KIND_SIGNOFF_DROP  # the dead_letters default stays the pre-#54 meaning


class _StaleTableInfo:
    """A connection whose PRAGMA answer predates a column another process has just added."""

    def __init__(self, con):
        self._con = con

    def execute(self, sql, *args):
        if sql.startswith("PRAGMA table_info"):
            return iter(())
        return self._con.execute(sql, *args)


def test_a_racing_alter_that_finds_the_column_added_is_not_an_error(tmp_path):
    store = IngressStore(str(tmp_path / "race.sqlite"))
    real = store._db
    try:
        store._db = _StaleTableInfo(real)
        store._add_column("failed_signals", "signal", "signal TEXT NOT NULL DEFAULT 'final'")
        store._add_column("dead_letters", "kind", f"kind TEXT NOT NULL DEFAULT '{KIND_SIGNOFF_DROP}'")
        with pytest.raises(sqlite3.OperationalError):   # any other failure still surfaces
            store._add_column("no_such_table", "x", "x TEXT")
    finally:
        store._db = real
        store.close()
