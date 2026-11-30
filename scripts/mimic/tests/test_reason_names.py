"""#157: reason concepts get their official name, and a placeholder left by an earlier load is renamed.

Drives the REAL ensure_diagnosis_concept / ensure_order_reason against a faked database that keeps
concept and concept_name rows, so each test reads back the name the client actually wrote.
"""
import sys
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import bootstrap_radiology_concept as dictionary  # noqa: E402
import icd10_names  # noqa: E402
from omrs_client import OmrsClient  # noqa: E402

PTX = "Postprocedural pneumothorax"


class _Cursor:
    def __init__(self, db):
        self.db = db
        self.lastrowid = 0
        self.rowcount = 0
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        s = " ".join(sql.lower().split())
        self.db.executed.append(s)
        self._row, self.rowcount = None, 0
        if s.startswith("select concept_id from concept where uuid"):
            cid = self.db.concepts.get(params[0])
            self._row = (cid,) if cid else None
        elif s.startswith("insert into concept_name"):
            self.db.names[params[-1]] = params[1]
        elif s.startswith("insert into concept ("):
            self.db.seq += 1
            self.lastrowid = self.db.seq
            self.db.concepts[params[-1]] = self.db.seq
        elif s.startswith("update concept_name set name"):
            # Honour the WHERE clause as written: the placeholder guard counts only if the SQL has it.
            name, uuid, *placeholders = params
            guarded = " and name in " in s
            if uuid in self.db.names and (not guarded or self.db.names[uuid] in placeholders):
                self.db.names[uuid] = name
                self.rowcount = 1
        elif s.startswith("insert into"):  # reference terms and maps
            self.db.seq += 1
            self.lastrowid = self.db.seq

    def fetchone(self):
        return self._row


class _Db:
    def __init__(self):
        self.concepts = {}   # concept uuid -> concept_id
        self.names = {}      # concept_name uuid -> name
        self.seq = 100
        self.executed = []

    def cursor(self):
        return _Cursor(self)


def _client(db: _Db) -> OmrsClient:
    c = OmrsClient()
    c._db = lambda: db
    c._id_by_uuid = lambda table, id_col, uuid: 1
    c._icd10_source_id = lambda cur: 1
    c._same_as_map_type_id = lambda cur: 2
    return c


def _name_uuid(codes):
    return dictionary._u(dictionary.reason_concept_uuid(codes) + ".name.en")


def _already_loaded(db: _Db, codes, name):
    db.seq += 1
    db.concepts[dictionary.reason_concept_uuid(codes)] = db.seq
    db.names[_name_uuid(codes)] = name


def test_name_for_reads_a_code_with_or_without_its_dot():
    assert icd10_names.name_for(["J95.811"]) == PTX
    assert icd10_names.name_for([" j95811 "]) == PTX


def test_name_for_is_empty_when_any_code_has_no_name():
    assert icd10_names.name_for(["X99.999"]) == ""
    assert icd10_names.name_for(["J95.811", "X99.999"]) == ""


def test_a_new_bare_reason_concept_gets_the_official_name():
    db = _Db()
    _client(db).ensure_order_reason(["J95.811"])
    assert db.names[_name_uuid(["J95.811"])] == PTX


def test_a_reason_left_on_its_placeholder_by_an_earlier_load_is_renamed():
    db = _Db()
    _already_loaded(db, ["J95.811"], "Radiology order reason J95.811")
    _client(db).ensure_order_reason(["J95.811"])
    assert db.names[_name_uuid(["J95.811"])] == PTX


def test_the_diagnosis_placeholder_is_renamed_too():
    db = _Db()
    _already_loaded(db, ["J95.811"], "Diagnosis J95.811")
    _client(db).ensure_diagnosis_concept(["J95.811"])
    assert db.names[_name_uuid(["J95.811"])] == PTX


def test_a_name_someone_chose_is_never_replaced():
    db = _Db()
    _already_loaded(db, ["J95.811"], "Pneumothorax after the biopsy")
    _client(db).ensure_order_reason(["J95.811"])
    assert db.names[_name_uuid(["J95.811"])] == "Pneumothorax after the biopsy"


def test_the_cohort_display_wins_over_the_list():
    db = _Db()
    _already_loaded(db, ["J95.811"], "Radiology order reason J95.811")
    _client(db).ensure_order_reason(["J95.811"], display="Iatrogenic pneumothorax")
    assert db.names[_name_uuid(["J95.811"])] == "Iatrogenic pneumothorax"


def test_an_unknown_bare_code_keeps_its_placeholder_and_issues_no_rename():
    db = _Db()
    _client(db).ensure_order_reason(["X99.999"])
    assert db.names[_name_uuid(["X99.999"])] == "Radiology order reason X99.999"
    assert not any(s.startswith("update concept_name") for s in db.executed)


def test_a_second_load_changes_nothing():
    db = _Db()
    c = _client(db)
    c.ensure_order_reason(["J95.811"])
    c.ensure_order_reason(["J95.811"])
    assert db.names == {_name_uuid(["J95.811"]): PTX}
    assert len(db.concepts) == 1
