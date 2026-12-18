"""Regression tests for ris-presign-bridge (!107).

The bridge shipped as an untested workaround; these pin the failure modes the
!107 review filed. Each guards a specific way the AI's pre-sign draft can be lost,
duplicated, forged, or overwrite a radiologist's own text -- and one, the paging
wedge, guards the cursor from silently skipping AI drafts past the first page:

  - Module import stays collectable in the mimic-etl-tests lane, which installs
    no pymysql (!107 round 3 point 2, same treatment ris_sign_bridge got in !111).
  - `has_our_stamp` accepts only DiagnosticReports carrying our authorship concept
    -- a radiologist's own preliminary draft (different code) MUST be left alone.
  - `service_request_uuid` returns the order UUID from `basedOn`, or None when
    absent -- a resource with no basedOn is unroutable and must be skipped.
  - `poll_fhir_reports` follows every Bundle `next` link and computes the
    high-water from the MAX `lastUpdated` across ALL entries seen, including
    non-matching ones. This is the !107 round 3 point 1 fix: without it, a page
    with no AI-stamped preliminary would wedge the cursor, and an AI draft with
    an earlier lastUpdated than page 1's max would be skipped forever.
  - `bridge_report` decides insert/update/skip by strict rules -- no duplicate
    row for the same order, no overwrite of a radiologist-touched row, and no
    action on a resource missing the AI stamp or the basedOn ServiceRequest.
  - A draft that could not be written (its order is not in the RIS yet, or the
    write raised) holds the poll at its date and is tried again each cycle, up to
    MAX_TRIES, then given up with one line that names it and the reason (#201).
    Without it the poll moved on and the draft never reached the report form.
"""
import sys
import pathlib

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import ris_presign_bridge as bridge  # noqa: E402


# --- fakes ------------------------------------------------------------------

class _FakeResp:
    """Minimal httpx.Response stand-in for pagination via `next` links."""

    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class _FakeHttp:
    """Serves `_http.get(absolute_url)` -- the second-page-onward path in the
    bridge's paginated poll. The `next` URL is opaque to us here; each call just
    pops the next bundle in the script."""

    def __init__(self, bundles):
        self._bundles = list(bundles)
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        return _FakeResp(self._bundles.pop(0))


class _FakeClient:
    """OmrsClient touchpoints poll_fhir_reports uses.

    First page comes through `_fget(path, params)` (auth + base URL from the client's
    own config); subsequent pages come through `_http.get(absolute_url)` because the
    fhir2 `next` link is absolute and already carries its cursor in the query string.
    """

    def __init__(self, first_page, next_pages=()):
        self._first_page = first_page
        self._http = _FakeHttp(next_pages)
        self.fget_calls = []

    def _fget(self, path, params=None):
        self.fget_calls.append((path, dict(params or {})))
        return self._first_page


def _drop_sql(monkeypatch, name):
    """Replace a SQL helper so tests never touch pymysql. Any call becomes a
    scripted return value or an assertion trap."""
    def _refuse(*a, **k):
        raise AssertionError(f"{name} was called but the test did not script it")
    monkeypatch.setattr(bridge, name, _refuse)


# --- CI collectability (!107 round 3 point 2) -------------------------------

def test_no_module_scope_pymysql_import():
    # The mimic-etl-tests lane installs no pymysql. A module-scope import would
    # ImportError at collection time and take the whole suite down with it, same
    # bug ris_sign_bridge fixed in !111. Bridge must load lazily inside connect_db().
    assert "pymysql" not in bridge.__dict__, \
        "pymysql leaked back to module scope; the CI lane cannot collect this module"


# --- has_our_stamp: accept our concept, reject anything else ----------------

def test_has_our_stamp_matches_our_concept():
    r = {"code": {"coding": [{"code": bridge.FHIR2_PRESIGN_REPORT_CONCEPT}]}}
    assert bridge.has_our_stamp(r) is True


def test_has_our_stamp_rejects_human_preliminary():
    # A radiologist's OWN preliminary draft has some other code -- must be left
    # alone (they may be typing their report right now).
    r = {"code": {"coding": [{"code": "some-other-concept-uuid"}]}}
    assert bridge.has_our_stamp(r) is False


def test_has_our_stamp_rejects_missing_code():
    assert bridge.has_our_stamp({}) is False
    assert bridge.has_our_stamp({"code": {}}) is False
    assert bridge.has_our_stamp({"code": {"coding": []}}) is False


# --- service_request_uuid: basedOn parsing ----------------------------------

def test_service_request_uuid_parses_basedOn():
    r = {"basedOn": [{"reference": "ServiceRequest/abc-123"}]}
    assert bridge.service_request_uuid(r) == "abc-123"


def test_service_request_uuid_returns_none_when_missing():
    # No basedOn at all: an orphaned test result or global observation, unroutable.
    assert bridge.service_request_uuid({}) is None
    assert bridge.service_request_uuid({"basedOn": []}) is None


def test_service_request_uuid_ignores_non_service_request_refs():
    # A basedOn with a different resource type (e.g. CarePlan) is not our join key.
    r = {"basedOn": [{"reference": "CarePlan/xyz"}]}
    assert bridge.service_request_uuid(r) is None


def test_service_request_uuid_picks_first_service_request_when_mixed():
    r = {"basedOn": [
        {"reference": "CarePlan/xyz"},
        {"reference": "ServiceRequest/order-1"},
        {"reference": "ServiceRequest/order-2"},
    ]}
    assert bridge.service_request_uuid(r) == "order-1"


# --- poll_fhir_reports: cursor advances past no-match pages (!107 round 3 point 1) -

def _entry(**kw):
    """Shorthand builder for a Bundle entry."""
    r = {"resourceType": "DiagnosticReport"}
    r.update(kw)
    return {"resource": r}


def _ai_preliminary(fhir_id, order_uuid, when, conclusion="AI text"):
    return _entry(
        id=fhir_id,
        status="preliminary",
        code={"coding": [{"code": bridge.FHIR2_PRESIGN_REPORT_CONCEPT}]},
        basedOn=[{"reference": f"ServiceRequest/{order_uuid}"}],
        conclusion=conclusion,
        meta={"lastUpdated": when},
    )


def _final(when):
    """A `final` DiagnosticReport (not ours to bridge) -- shows up in the raw
    stream and must still move the cursor forward."""
    return _entry(status="final", meta={"lastUpdated": when})


def test_poll_advances_cursor_from_raw_bundle_even_when_no_matches():
    # The whole page is finals -- the pre-fix bridge would have refetched this
    # same page every 10s forever because the filtered list was empty. Post-fix
    # the cursor jumps to the latest raw entry.
    page = {"entry": [_final("2026-08-06T10:00:00Z"), _final("2026-08-06T11:00:00Z")]}
    c = _FakeClient(first_page=page)

    matching, high_water = bridge.poll_fhir_reports(c, "2026-08-06T00:00:00Z")

    assert matching == []
    assert high_water == "2026-08-06T11:00:00Z", \
        "cursor must advance from raw entries so a no-match page cannot wedge the poll"


def test_poll_follows_next_link_and_finds_page2_ai_draft():
    # Page 1 is all finals with LATER timestamps; page 2 has the AI draft with an
    # EARLIER timestamp. Without following the `next` link, the AI draft on page
    # 2 would be missed AND the cursor would sail past it (past page 1's max),
    # dropping the draft permanently. Follow the link and match it.
    page1 = {
        "entry": [
            _final("2026-08-06T10:00:00Z"),
            _final("2026-08-06T11:00:00Z"),
            _final("2026-08-06T12:00:00Z"),
        ],
        "link": [{"relation": "next",
                  "url": "http://openmrs:8080/openmrs/ws/fhir2/R4/DiagnosticReport?page=2"}],
    }
    page2 = {"entry": [_ai_preliminary("ai-1", "order-1", "2026-08-06T09:00:00Z")]}

    c = _FakeClient(first_page=page1, next_pages=[page2])
    matching, high_water = bridge.poll_fhir_reports(c, "2026-08-06T00:00:00Z")

    assert len(matching) == 1 and matching[0]["id"] == "ai-1", \
        "AI draft on page 2 must be found, not skipped"
    assert high_water == "2026-08-06T12:00:00Z", \
        "high-water is the MAX across ALL pages, not the last page's max"
    assert len(c._http.calls) == 1, "next link should have been followed exactly once"


def test_poll_stops_at_page_without_next_link():
    # Absent `next` means the last page -- do not keep hammering.
    page = {"entry": [_ai_preliminary("ai-1", "order-1", "2026-08-06T09:00:00Z")]}
    c = _FakeClient(first_page=page)
    matching, high_water = bridge.poll_fhir_reports(c, "2026-08-06T00:00:00Z")
    assert len(matching) == 1
    assert high_water == "2026-08-06T09:00:00Z"
    assert c._http.calls == [], "no next link -> no follow-up fetch"


def test_poll_filters_human_preliminary_but_still_advances_cursor():
    # A radiologist's OWN preliminary draft is preliminary but carries the wrong
    # concept code -- must be excluded from `matching` and must NOT be overwritten
    # in the DB. It still counts toward the high-water though.
    page = {"entry": [
        _entry(
            id="human-1", status="preliminary",
            code={"coding": [{"code": "some-radiologist-concept"}]},
            basedOn=[{"reference": "ServiceRequest/order-9"}],
            conclusion="Radiologist wrote this by hand",
            meta={"lastUpdated": "2026-08-06T15:00:00Z"},
        ),
    ]}
    c = _FakeClient(first_page=page)

    matching, high_water = bridge.poll_fhir_reports(c, "2026-08-06T00:00:00Z")
    assert matching == [], "a human draft must never end up in the AI-bridge queue"
    assert high_water == "2026-08-06T15:00:00Z", "still moves the cursor -- otherwise re-fetch"


def test_poll_cursor_never_moves_backward():
    # A resource with a lastUpdated OLDER than the incoming cursor must not drag
    # the high-water backward -- otherwise a duplicate refetch on the next cycle.
    page = {"entry": [_final("2026-01-01T00:00:00Z")]}
    c = _FakeClient(first_page=page)
    matching, high_water = bridge.poll_fhir_reports(c, "2026-08-06T00:00:00Z")
    assert matching == []
    assert high_water == "2026-08-06T00:00:00Z", "cursor must be monotonic"


# --- bridge_report: the write branches ---------------------------------------

def _ai_resource(fhir_id="fhir-1", order_uuid="order-1", conclusion="AI impression text"):
    return {
        "id": fhir_id,
        "conclusion": conclusion,
        "basedOn": [{"reference": f"ServiceRequest/{order_uuid}"}],
    }


def test_bridge_report_inserts_when_no_row_exists(monkeypatch):
    # The primary happy path: order resolves, no existing row -> INSERT DRAFT with
    # our conclusion + service_user_id as creator.
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report", lambda conn, oid: None)
    insert_calls = []
    monkeypatch.setattr(bridge, "insert_draft",
                        lambda conn, oid, body, uid: insert_calls.append((oid, body, uid)) or 99)
    _drop_sql(monkeypatch, "update_draft_body")

    outcome = bridge.bridge_report(conn=None, c=None, resource=_ai_resource(), service_user_id=7)

    assert insert_calls == [(42, "AI impression text", 7)]
    assert "insert" in outcome and "report_id=99" in outcome and "order_id=42" in outcome


def test_bridge_report_updates_when_empty_draft(monkeypatch):
    # A DRAFT row with no body -- the module-side UI created it (e.g. user opened
    # the report form) but nobody has typed anything. Safe to fill in.
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report", lambda conn, oid: (5, "DRAFT", None, 7, None))
    update_calls = []
    monkeypatch.setattr(bridge, "update_draft_body",
                        lambda conn, rid, body, uid: update_calls.append((rid, body, uid)))
    _drop_sql(monkeypatch, "insert_draft")

    outcome = bridge.bridge_report(conn=None, c=None, resource=_ai_resource(), service_user_id=7)

    assert update_calls == [(5, "AI impression text", 7)]
    assert "update" in outcome and "report_id=5" in outcome


def test_bridge_report_skip_touched_when_radiologist_typed(monkeypatch):
    # A DRAFT row with existing text -- radiologist has typed something even if
    # they have not hit Complete. HANDS OFF: never overwrite their own work.
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report",
                        lambda conn, oid: (5, "DRAFT", "Radiologist typed this by hand", 99, 99))
    _drop_sql(monkeypatch, "insert_draft")
    _drop_sql(monkeypatch, "update_draft_body")

    outcome = bridge.bridge_report(conn=None, c=None, resource=_ai_resource(), service_user_id=7)

    assert "skip-touched" in outcome and "report_id=5" in outcome


def test_bridge_report_skip_touched_when_status_past_draft(monkeypatch):
    # Anything past DRAFT (COMPLETED, whatever) means the radiologist has already
    # signed off; never touch a signed row even if the body is somehow empty.
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report",
                        lambda conn, oid: (5, "COMPLETED", "", 7, 7))
    _drop_sql(monkeypatch, "insert_draft")
    _drop_sql(monkeypatch, "update_draft_body")

    outcome = bridge.bridge_report(conn=None, c=None, resource=_ai_resource(), service_user_id=7)

    assert "skip-touched" in outcome and "status=COMPLETED" in outcome


def test_bridge_report_noop_when_same_text_already_there(monkeypatch):
    # Our own previous write is still in place -- the idempotent path. Poll cycles
    # after the first INSERT hit this over and over, must not spam UPDATEs.
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report",
                        lambda conn, oid: (5, "DRAFT", "AI impression text", 7, 7))
    _drop_sql(monkeypatch, "insert_draft")
    _drop_sql(monkeypatch, "update_draft_body")

    outcome = bridge.bridge_report(conn=None, c=None, resource=_ai_resource(), service_user_id=7)

    assert "noop-same-text" in outcome and "report_id=5" in outcome


def test_bridge_report_no_order_when_unresolvable(monkeypatch):
    # ServiceRequest uuid does not resolve to a mariadb orders.order_id -- ETL not
    # caught up yet, or a voided order. Skip; retries on future poll cycles.
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: None)
    _drop_sql(monkeypatch, "existing_report")
    _drop_sql(monkeypatch, "insert_draft")
    _drop_sql(monkeypatch, "update_draft_body")

    outcome = bridge.bridge_report(conn=None, c=None, resource=_ai_resource(order_uuid="ghost-order"),
                                   service_user_id=7)

    assert "no-order" in outcome and "sr=ghost-order" in outcome


def test_bridge_report_skip_empty_conclusion(monkeypatch):
    # A DiagnosticReport with our stamp but no conclusion text -- unusable, skip.
    _drop_sql(monkeypatch, "order_id_for_uuid")
    _drop_sql(monkeypatch, "existing_report")
    _drop_sql(monkeypatch, "insert_draft")
    _drop_sql(monkeypatch, "update_draft_body")

    outcome = bridge.bridge_report(conn=None, c=None,
                                   resource=_ai_resource(conclusion=""),
                                   service_user_id=7)

    assert "skip-empty" in outcome


def test_bridge_report_skip_no_basedOn(monkeypatch):
    # A resource with our stamp but no basedOn -- unroutable to an order, skip.
    _drop_sql(monkeypatch, "order_id_for_uuid")
    _drop_sql(monkeypatch, "existing_report")
    _drop_sql(monkeypatch, "insert_draft")
    _drop_sql(monkeypatch, "update_draft_body")

    r = {"id": "fhir-1", "conclusion": "AI text"}   # no basedOn
    outcome = bridge.bridge_report(conn=None, c=None, resource=r, service_user_id=7)

    assert "skip-no-basedOn" in outcome


# --- #100: the body is written verbatim, no truncation ----------------------
#
# This block briefly pinned a 240-char clamp, from when OpenMRS core validated
# RadiologyReport.body against hibernate metadata reporting its default of 255. lh-radiology!91
# removed that cap. These pin the reversal, so a truncation cannot creep back in unnoticed.

def test_a_long_conclusion_is_written_verbatim(monkeypatch):
    """A realistic impression is far longer than the old 240-char cap. It must reach the
    Diagnosis field whole: a silently shortened impression reads as the AI's entire opinion,
    and the radiologist signs it."""
    long_text = ("Large left-sided pneumothorax with associated mediastinal shift. " * 12).strip()
    assert len(long_text) > 240
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report", lambda conn, oid: None)
    written = []
    monkeypatch.setattr(bridge, "insert_draft",
                        lambda conn, oid, body, uid: written.append(body) or 99)
    _drop_sql(monkeypatch, "update_draft_body")

    bridge.bridge_report(conn=None, c=None, resource=_ai_resource(conclusion=long_text),
                         service_user_id=7)

    assert written == [long_text]


def test_no_truncation_marker_is_ever_appended(monkeypatch):
    """Guards the specific regression: an in-band marker in a clinical field the radiologist is
    about to sign."""
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report", lambda conn, oid: None)
    written = []
    monkeypatch.setattr(bridge, "insert_draft",
                        lambda conn, oid, body, uid: written.append(body) or 99)
    _drop_sql(monkeypatch, "update_draft_body")

    bridge.bridge_report(conn=None, c=None, resource=_ai_resource(conclusion="z" * 5000),
                         service_user_id=7)

    assert written[0] == "z" * 5000
    assert "truncat" not in written[0].lower()


def test_a_long_row_we_already_wrote_reads_as_noop_not_as_a_radiologist_edit(monkeypatch):
    """Whatever the bridge writes must compare equal when it reads the row back next cycle. If a
    transform were ever applied on write but not on compare, every later cycle would report
    skip-touched, which is the bridge claiming a radiologist edited a row it wrote itself."""
    long_text = "w" * 5000
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report", lambda conn, oid: (5, "DRAFT", long_text, 7, 7))
    _drop_sql(monkeypatch, "insert_draft")
    _drop_sql(monkeypatch, "update_draft_body")

    outcome = bridge.bridge_report(conn=None, c=None, resource=_ai_resource(conclusion=long_text),
                                   service_user_id=7)

    assert "noop-same-text" in outcome
    assert "skip-touched" not in outcome


def test_bridge_report_refreshes_our_own_stale_draft(monkeypatch):
    # A DRAFT this bridge wrote earlier, whose impression has since changed (#106). Deciding on
    # the body alone read this as radiologist-authored and backed off forever, so the RIS kept
    # showing a stale AI draft: 30 studies on the demo host sat on the pre-#103 template.
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report",
                        lambda conn, oid: (5, "DRAFT", "Older AI impression", 7, 7))
    update_calls = []
    monkeypatch.setattr(bridge, "update_draft_body",
                        lambda conn, rid, body, uid: update_calls.append((rid, body, uid)))
    _drop_sql(monkeypatch, "insert_draft")

    outcome = bridge.bridge_report(conn=None, c=None, resource=_ai_resource(), service_user_id=7)

    assert update_calls == [(5, "AI impression text", 7)]
    assert "refresh" in outcome and "report_id=5" in outcome


def test_bridge_report_refreshes_our_draft_never_changed_since_insert(monkeypatch):
    # changed_by is NULL on a draft we inserted and never updated: still ours.
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report",
                        lambda conn, oid: (5, "DRAFT", "Older AI impression", 7, None))
    update_calls = []
    monkeypatch.setattr(bridge, "update_draft_body",
                        lambda conn, rid, body, uid: update_calls.append((rid, body, uid)))
    _drop_sql(monkeypatch, "insert_draft")

    outcome = bridge.bridge_report(conn=None, c=None, resource=_ai_resource(), service_user_id=7)

    assert update_calls == [(5, "AI impression text", 7)]
    assert "refresh" in outcome


def test_bridge_report_never_overwrites_a_radiologist_edit_of_our_draft(monkeypatch):
    # We created it, a radiologist then edited it: changed_by is theirs. Hands off -- this is the
    # case the whole creator/changed_by check exists to protect.
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report",
                        lambda conn, oid: (5, "DRAFT", "Radiologist reworded our draft", 7, 99))
    _drop_sql(monkeypatch, "insert_draft")
    _drop_sql(monkeypatch, "update_draft_body")

    outcome = bridge.bridge_report(conn=None, c=None, resource=_ai_resource(), service_user_id=7)

    assert "skip-touched" in outcome and "report_id=5" in outcome


# --- #168: a sectioned draft reaches the report form whole ----------------------------------------

_DRAFT = ("EXAMINATION: Chest radiograph.\n\nINDICATION: Fever & cough.\n\n"
          "FINDINGS:\n[[The lungs are clear.]]\nOpacity <5 mm.\n\nIMPRESSION: Pneumothorax.")
_BODY = ("<p>EXAMINATION: Chest radiograph.</p><p>INDICATION: Fever &amp; cough.</p>"
         "<p>FINDINGS:<br />[[The lungs are clear.]]<br />Opacity &lt;5 mm.</p>"
         "<p>IMPRESSION: Pneumothorax.</p>")


class _Texts:
    """fhir2 answering for the Observations a draft's `result` points to."""

    def __init__(self, texts, concept=bridge.FHIR2_PRESIGN_TEXT_CONCEPT):
        self.texts, self.concept = texts, concept

    def _fget(self, path, params=None):
        if path not in self.texts:
            raise RuntimeError(f"503 for {path}")
        return {"code": {"coding": [{"code": self.concept}]}, "valueString": self.texts[path]}


def _sectioned(fhir_id="fhir-1", when="2026-12-01T00:00:00Z"):
    return {**_ai_resource(fhir_id, conclusion="Pneumothorax."), "meta": {"lastUpdated": when},
            "result": [{"reference": f"Observation/text-of-{fhir_id}"}]}


def _one_row(monkeypatch):
    """The radiology_report table with room for one draft, ours (user 7)."""
    rows = []
    monkeypatch.setattr(bridge, "order_id_for_uuid", lambda conn, u: 42)
    monkeypatch.setattr(bridge, "existing_report", lambda conn, oid: rows[-1] if rows else None)
    monkeypatch.setattr(bridge, "insert_draft",
                        lambda conn, oid, body, uid: rows.append((5, "DRAFT", body, uid, None)) or 5)
    monkeypatch.setattr(bridge, "update_draft_body",
                        lambda conn, rid, body, uid: rows.append((rid, "DRAFT", body, 7, uid)))
    return rows


def test_a_sectioned_draft_fills_the_form_whole_and_is_written_once(monkeypatch):
    rows = _one_row(monkeypatch)
    c = _Texts({"Observation/text-of-fhir-1": _DRAFT})
    assert "insert" in bridge.bridge_report(None, c, _sectioned(), 7)
    assert rows[-1][2] == _BODY, "a paragraph per section, a line per region, and nothing read as a tag"
    assert "noop-same-text" in bridge.bridge_report(None, c, _sectioned(), 7)
    c.texts["Observation/text-of-fhir-1"] = _DRAFT.replace("<5 mm", "7 mm")
    assert "refresh" in bridge.bridge_report(None, c, _sectioned(), 7)
    assert rows[-1][2] == _BODY.replace("&lt;5 mm", "7 mm")


def test_a_text_that_is_not_the_drafts_own_is_not_shown(monkeypatch):
    rows = _one_row(monkeypatch)
    c = _Texts({"Observation/text-of-fhir-1": _DRAFT}, concept="another-concept")
    bridge.bridge_report(None, c, _sectioned(), 7)
    assert rows[-1][2] == "Pneumothorax."


def test_a_draft_whose_text_cannot_be_read_is_left_alone_and_tried_again(monkeypatch, capsys):
    """Its conclusion is only the last section, and would replace the whole draft in the form."""
    rows = _one_row(monkeypatch)
    c = _Texts({"Observation/text-of-fhir-1": _DRAFT})
    down, works = _sectioned("fhir-2", "2026-12-02T00:00:00Z"), _sectioned(when="2026-12-03T00:00:00Z")
    moved_to = bridge.bridge_all(None, c, [down, works], "2026-12-04T00:00:00Z", 7)
    assert moved_to == "2026-12-02T00:00:00Z", "the next poll starts at the draft that failed"
    assert [row[2] for row in rows] == [_BODY], "one draft's trouble does not hold up another"
    assert "fhir-2: ERROR" in capsys.readouterr().out
    c.texts["Observation/text-of-fhir-2"] = _DRAFT
    assert bridge.bridge_all(None, c, [down, works], "2026-12-04T00:00:00Z", 7) == "2026-12-04T00:00:00Z"


# --- #201: a draft that could not be written is tried again, a bounded number of times ----------
#
# These run the poll and the write together, against a fake fhir2 and a fake database that answer
# the calls the bridge really makes. The fake fhir2 honours `_lastUpdated=ge...`, so a poll that
# has moved past a draft does not get it back, which is how the draft was lost before.

T1, T2, T3 = "2026-12-02T00:00:00Z", "2026-12-03T00:00:00Z", "2026-12-04T00:00:00Z"
START = "2026-12-01T00:00:00Z"


class _Fhir:
    """fhir2 answering the poll: every DiagnosticReport at or after the date asked for, one page."""

    def __init__(self, *entries):
        self.entries = list(entries)

    def _fget(self, path, params=None):
        since = params["_lastUpdated"].removeprefix("ge")
        return {"entry": [e for e in self.entries if e["resource"]["meta"]["lastUpdated"] >= since]}


class _Db:
    """The `orders` and `radiology_report` tables behind the pymysql calls the bridge makes."""

    def __init__(self, orders=None):
        self.orders = dict(orders or {})   # order uuid -> order_id
        self.rows = []                     # [report_id, order_id, status, body, creator, changed_by]
        self.broken = False

    def cursor(self):
        return _Cursor(self)

    def ping(self):
        pass

    def bodies(self):
        return [row[3] for row in self.rows]


class _Cursor:
    def __init__(self, db):
        self.db, self._row, self.lastrowid = db, None, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args):
        if self.db.broken:
            raise RuntimeError("(2013, 'Lost connection to MySQL server during query')")
        if sql.startswith("SELECT order_id FROM orders"):
            order_id = self.db.orders.get(args[0])
            self._row = None if order_id is None else (order_id,)
        elif sql.startswith("SELECT report_id"):
            rows = [r for r in self.db.rows if r[1] == args[0]]
            self._row = (rows[-1][0], *rows[-1][2:]) if rows else None
        elif sql.startswith("INSERT INTO radiology_report"):
            order_id, body, creator, _uuid = args
            self.lastrowid = len(self.db.rows) + 1
            self.db.rows.append([self.lastrowid, order_id, "DRAFT", body, creator, None])
        elif sql.startswith("UPDATE radiology_report"):
            body, changed_by, report_id = args
            row = next(r for r in self.db.rows if r[0] == report_id)
            row[3], row[5] = body, changed_by
        else:
            raise AssertionError(f"the fake database does not know this statement: {sql}")

    def fetchone(self):
        return self._row


def _cycles(db, fhir, tries, n=1, cursor=START):
    for _ in range(n):
        cursor = bridge.bridge_cycle(db, fhir, cursor, 7, tries)
    return cursor


def test_a_draft_whose_order_is_not_there_yet_is_written_once_it_is(capsys):
    """The case in #201. The poll used to move on to the newer report, and never asked for this
    draft again."""
    fhir = _Fhir(_ai_preliminary("fhir-1", "order-1", T1), _final(T2))
    db, tries = _Db(), {}

    cursor = _cycles(db, fhir, tries)
    assert cursor == T1, "the poll waits at the draft, not at the newer report after it"
    assert db.rows == []
    assert "fhir-1: no-order (sr=order-1); try 1 of 30" in capsys.readouterr().out

    cursor = _cycles(db, fhir, tries, cursor=cursor)
    assert cursor == T1 and capsys.readouterr().out == "", "a draft that is waiting logs once"

    db.orders["order-1"] = 42
    cursor = _cycles(db, fhir, tries, cursor=cursor)
    assert db.rows == [[1, 42, "DRAFT", "AI text", 7, None]]
    assert cursor == T2 and tries == {}, "and the poll moves on"


def test_a_draft_that_hits_a_database_error_is_tried_again_on_the_next_cycle(capsys):
    fhir = _Fhir(_ai_preliminary("fhir-1", "order-1", T1), _final(T2))
    db, tries = _Db({"order-1": 42}), {}
    db.broken = True

    cursor = _cycles(db, fhir, tries)
    assert cursor == T1 and db.rows == []
    assert "fhir-1: ERROR" in capsys.readouterr().out

    db.broken = False
    assert _cycles(db, fhir, tries, cursor=cursor) == T2
    assert db.bodies() == ["AI text"]


def test_a_draft_that_keeps_failing_is_given_up_with_one_line_that_names_it(monkeypatch, capsys):
    monkeypatch.setattr(bridge, "MAX_TRIES", 3)
    fhir = _Fhir(_ai_preliminary("fhir-1", "ghost-order", T1), _final(T2))
    db, tries = _Db(), {}

    cursor = _cycles(db, fhir, tries, n=2)
    assert cursor == T1 and "GAVE UP" not in capsys.readouterr().out

    cursor = _cycles(db, fhir, tries, cursor=cursor)
    assert cursor == T2, "a draft that is given up no longer holds the poll"
    gave_up = [line for line in capsys.readouterr().out.splitlines() if "GAVE UP" in line]
    assert len(gave_up) == 1
    assert "fhir-1" in gave_up[0] and "3 tries" in gave_up[0]
    assert "no-order (sr=ghost-order)" in gave_up[0], "the line says why"

    assert _cycles(db, fhir, tries, n=3, cursor=cursor) == T2
    assert capsys.readouterr().out == "" and tries == {}, "and nothing is kept about it"
    assert db.rows == []


def test_the_line_for_a_given_up_draft_carries_the_error_it_last_failed_with(monkeypatch, capsys):
    monkeypatch.setattr(bridge, "MAX_TRIES", 2)
    fhir = _Fhir(_ai_preliminary("fhir-1", "order-1", T1))
    db, tries = _Db(), {}

    cursor = _cycles(db, fhir, tries)
    db.orders["order-1"], db.broken = 42, True
    _cycles(db, fhir, tries, cursor=cursor)

    out = capsys.readouterr().out
    assert "fhir-1: no-order (sr=order-1); try 1 of 2" in out
    assert "fhir-1: GAVE UP after 2 tries" in out and "Lost connection" in out.split("GAVE UP")[1]


def test_a_draft_that_waits_says_so_again_when_its_reason_changes(capsys):
    fhir = _Fhir(_ai_preliminary("fhir-1", "order-1", T1))
    db, tries = _Db(), {}

    cursor = _cycles(db, fhir, tries, n=2)
    db.orders["order-1"], db.broken = 42, True
    _cycles(db, fhir, tries, n=2, cursor=cursor)

    lines = [line.strip() for line in capsys.readouterr().out.splitlines()]
    assert [line.split(";")[1].strip() for line in lines] == [
        "try 1 of 30, trying again each cycle", "try 3 of 30, trying again each cycle"]
    assert "no-order" in lines[0] and "ERROR" in lines[1]


def test_a_draft_that_waits_does_not_hold_up_the_drafts_after_it():
    fhir = _Fhir(_ai_preliminary("fhir-1", "ghost-order", T1),
                 _ai_preliminary("fhir-2", "order-2", T2, conclusion="Second draft."))
    db, tries = _Db({"order-2": 43}), {}

    cursor = _cycles(db, fhir, tries, n=3)

    assert cursor == T1, "the poll still waits at the first draft"
    assert db.rows == [[1, 43, "DRAFT", "Second draft.", 7, None]], \
        "the second is written on the first cycle, and reading it again does not write it again"


def test_a_given_up_draft_that_is_still_read_is_still_tried(monkeypatch, capsys):
    """The newest report is read again every cycle, because the poll asks for `ge` its date."""
    monkeypatch.setattr(bridge, "MAX_TRIES", 2)
    fhir = _Fhir(_final(T1), _ai_preliminary("fhir-1", "order-1", T2))
    db, tries = _Db(), {}

    cursor = _cycles(db, fhir, tries, n=5)
    assert cursor == T2
    assert capsys.readouterr().out.count("GAVE UP") == 1, "it is given up once, not every cycle"

    db.orders["order-1"] = 42
    _cycles(db, fhir, tries, cursor=cursor)
    assert db.bodies() == ["AI text"] and tries == {}


def test_a_new_version_of_a_draft_counts_from_one(monkeypatch, capsys):
    monkeypatch.setattr(bridge, "MAX_TRIES", 2)
    draft = _ai_preliminary("fhir-1", "order-1", T1)
    fhir = _Fhir(draft, _final(T2))
    db, tries = _Db(), {}

    cursor = _cycles(db, fhir, tries)
    draft["resource"]["meta"]["lastUpdated"] = T3   # the impression was drafted again
    cursor = _cycles(db, fhir, tries, cursor=cursor)

    assert cursor == T3 and list(tries) == [("fhir-1", T3)]
    assert "GAVE UP" not in capsys.readouterr().out, "one try of each version is not two of one"


def test_a_cycle_with_nothing_to_try_again_moves_the_poll_as_it_always_did(capsys):
    """Every outcome but `no-order` and an error is a final answer, and none of them holds the poll."""
    fhir = _Fhir(
        _ai_preliminary("new", "order-1", T1),
        _ai_preliminary("same", "order-2", T1, conclusion="Already there."),
        _ai_preliminary("typed-over", "order-3", T1),
        _ai_preliminary("signed", "order-4", T1),
        _ai_preliminary("empty", "order-5", T1, conclusion=""),
        _entry(id="nowhere", status="preliminary", conclusion="AI text", meta={"lastUpdated": T1},
               code={"coding": [{"code": bridge.FHIR2_PRESIGN_REPORT_CONCEPT}]}),
        _final(T2),
    )
    db, tries = _Db({f"order-{i}": 40 + i for i in range(1, 6)}), {}
    db.rows = [[1, 42, "DRAFT", "Already there.", 7, None],
               [2, 43, "DRAFT", "The radiologist's own words.", 9, None],
               [3, 44, "COMPLETED", "Signed text.", 9, 9]]

    cursor = _cycles(db, fhir, tries)

    assert cursor == T2 and tries == {}
    out = capsys.readouterr().out
    for tag in ("new: insert", "same: noop-same-text", "typed-over: skip-touched",
                "signed: skip-touched", "empty: skip-empty", "nowhere: skip-no-basedOn"):
        assert tag in out
    assert db.bodies() == ["Already there.", "The radiologist's own words.", "Signed text.", "AI text"]


def test_the_poll_loop_carries_a_waiting_draft_from_one_cycle_to_the_next(monkeypatch, capsys):
    """`main` itself, on the fakes: three cycles, and the order turns up before the third."""
    fhir = _Fhir(_ai_preliminary("fhir-1", "order-1", T1), _final(T2))
    db = _Db()
    cycles = []

    def _sleep(_seconds):
        cycles.append(len(db.rows))
        if len(cycles) == 2:
            db.orders["order-1"] = 42
        if len(cycles) == 3:
            raise KeyboardInterrupt   # the loop only ends when the process does

    monkeypatch.setenv("BRIDGE_START_ISO", START)
    monkeypatch.setattr(bridge, "OmrsClient", lambda: fhir)
    monkeypatch.setattr(bridge, "connect_db", lambda: db)
    monkeypatch.setattr(bridge, "ensure_service_user", lambda conn: 7)
    monkeypatch.setattr(bridge.time, "sleep", _sleep)

    try:
        bridge.main()
    except KeyboardInterrupt:
        pass

    assert cycles == [0, 0, 1], "not written while the order is missing, written once it is there"
    assert db.rows == [[1, 42, "DRAFT", "AI text", 7, None]]
    assert "fhir-1: insert -> report_id=1 order_id=42" in capsys.readouterr().out
