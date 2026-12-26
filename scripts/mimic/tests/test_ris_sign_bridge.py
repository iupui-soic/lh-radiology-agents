"""Regression tests for the ris-sign-bridge defect batch (#89/#90/#91).

The bridge shipped as an untested workaround (d210810); these pin the three failure modes the
post-merge audit filed, each of which corrupts or drops a HUMAN sign -- the single event the
whole post-sign pipeline hangs off:
  - #89: `find_seeded_report` picking the AI pre-sign draft (basedOn the same ServiceRequest)
    when fhir2's unspecified bundle order serves it first -- flipping an AI draft to `final`
    forges a human sign. Pinned with the draft FIRST in the bundle, the order that hides the
    bug on today's stack (which happens to serve oldest-first).
  - #90: a transient resolve miss (ETL not finished, fhir2 hiccup) permanently blacklisting the
    report_id in-memory -- the sign was silently lost until a container restart. Retries are
    forever; the log re-fires every MISS_LOG_EVERY attempts so a stuck sign stays visible.
  - #91: the fhir2 1024-char conclusion cap (live-bisected: 1024 -> 200, 1025 -> 422) applied
    SILENTLY and from the WRONG END. The clamp is now the seed path's (report_text, shared with
    load_cohort): keep FINDINGS onward, else the tail where IMPRESSION lives (#42) -- and the
    bridge prefixes an in-band marker and logs the cut.
"""
import sys
import pathlib
import types
from datetime import datetime

import httpx
import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import ris_sign_bridge as bridge  # noqa: E402
import signed_text  # noqa: E402
from omrs_client import OmrsClient  # noqa: E402
from report_text import FHIR2_CONCLUSION_MAX, clamp_conclusion, html_to_lines  # noqa: E402


# --- fakes -----------------------------------------------------------------

class _FakeClient:
    """The OmrsClient touchpoints bridge_cycle uses, scriptable per test. `observations` is the
    chart's Observations by reference, and `writes` the fhir2 writes in the order they were made."""

    def __init__(self, order=None, fhir_id=None, report=None, observations=None):
        self.order = order
        self.fhir_id = fhir_id
        self.report = report if report is not None else {"status": "preliminary"}
        self.observations = dict(observations or {})
        self.put_calls = []
        self.writes = []

    def order_for_accession(self, accession):
        return self.order

    def find_seeded_report(self, patient_uuid, order_uuid):
        return self.fhir_id

    def _fget(self, path, params=None):
        if path == "Observation":
            page = list(self.observations.items())[:int(params.get("_count", 10))]  # oldest first
            return {"entry": [{"resource": dict(o, id=ref.split("/")[1])} for ref, o in page]}
        if path.startswith("Observation/"):
            return self.observations[path]
        return dict(self.report)

    def _fpost(self, res, body):
        ref = f"{res}/text-{len(self.writes) + 1}"
        self.observations[ref] = body
        self.writes.append(("POST", ref))
        return dict(body, id=ref.split("/")[1])

    def _fput(self, res, rid, body):
        self.put_calls.append((rid, body))
        self.writes.append(("PUT", f"{res}/{rid}"))
        return body

    def _fdelete(self, path):
        del self.observations[path]
        self.writes.append(("DELETE", path))


def _rows(monkeypatch, rows):
    monkeypatch.setattr(bridge, "completed_reports", lambda conn: rows)


# The last field is the sign instant (#110), coalesce(date_changed, date_created) from the RIS row.
SIGNED_AT = datetime(2026, 8, 7, 19, 11, 38)
ROW = (7, "<p>Pneumothorax.</p>", "s123", "Jake", "Doctor", "prov-uuid-1", SIGNED_AT)


# --- module import stays collectable in the pymysql-less CI lane ------------

def test_no_module_scope_pymysql_import():
    # The mimic-etl-tests lane deliberately installs no pymysql (DB-path-only dependency);
    # a module-scope import interrupted collection of the WHOLE suite. The dep must load
    # lazily, inside connect() -- same treatment omrs_client gives it.
    assert "pymysql" not in bridge.__dict__, \
        "pymysql leaked back to module scope; the CI lane cannot collect this module"


# --- #90: a resolve miss is retried, not blacklisted -----------------------

def test_transient_order_miss_is_retried_and_bridges_on_recovery(monkeypatch, capsys):
    c = _FakeClient(order=None, fhir_id="dr-1")
    bridged, missing = set(), {}
    _rows(monkeypatch, [ROW])

    bridge.bridge_cycle(None, c, bridged, missing)          # miss: order not resolvable yet
    assert 7 not in bridged, "a miss must not join the done-set (the old permanent skip, #90)"
    assert missing[7] == 1

    c.order = {"patient_uuid": "p", "order_uuid": "o"}      # the ETL catches up
    bridge.bridge_cycle(None, c, bridged, missing)
    assert 7 in bridged and 7 not in missing
    assert c.put_calls and c.put_calls[0][0] == "dr-1"


def test_seeded_report_miss_is_retried_too(monkeypatch):
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id=None)
    bridged, missing = set(), {}
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, bridged, missing)
    assert 7 not in bridged and missing[7] == 1
    c.fhir_id = "dr-1"
    bridge.bridge_cycle(None, c, bridged, missing)
    assert 7 in bridged and c.put_calls


def test_stuck_miss_relogs_on_the_nth_attempt(monkeypatch, capsys):
    # One line ever is functionally silence for the bridge's highest-consequence state (a lost
    # human sign); one line per 10s poll is spam. Pin the compromise: first attempt and every
    # MISS_LOG_EVERY-th after it.
    c = _FakeClient(order=None)
    bridged, missing = set(), {}
    _rows(monkeypatch, [ROW])
    for _ in range(bridge.MISS_LOG_EVERY + 1):
        bridge.bridge_cycle(None, c, bridged, missing)
    out = capsys.readouterr().out
    assert out.count("no order for s123") == 2, "expected attempt 1 and attempt MISS_LOG_EVERY"
    assert "(attempt 1)" in out and f"(attempt {bridge.MISS_LOG_EVERY})" in out


def test_our_own_previous_write_short_circuits_quietly(monkeypatch, capsys):
    # The idempotence the final-skip exists for (#102 AC2): a final whose conclusion is
    # byte-identical to what we would write is our own earlier flip -- done, no PUT, no log.
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "final", "conclusion": "Pneumothorax."})
    bridged, missing = set(), {}
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, bridged, missing)
    assert 7 in bridged and not c.put_calls
    assert capsys.readouterr().out == "", "our own write must not spam the log per cycle"


# --- #102: a stale seeded final is never a silent drop ----------------------


STALE = {"status": "final", "conclusion": "the 454-char seeded cohort narrative"}


def test_stale_final_is_refused_loudly_with_both_lengths(monkeypatch, capsys):
    # The live loss: report 42 / s50279568 -- seeded final from a rehearsal finalize, signed
    # body only in the RIS, bridge log empty. Default behaviour is still "never overwrite a
    # final", but now it says so, names the report, and gives both lengths.
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report=dict(STALE))
    bridged, missing = set(), {}
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, bridged, missing)
    out = capsys.readouterr().out
    assert not c.put_calls, "default must not overwrite a final report"
    assert "REFUSING" in out and "s123" in out
    assert f"{len(STALE['conclusion'])} chars stored" in out
    assert f"{len('Pneumothorax.')} signed" in out
    assert "restage" in out and "BRIDGE_OVERWRITE_STALE_FINAL" in out, \
        "the line must name both remedies"
    assert 7 not in bridged, \
        "a refused stale final must keep retrying so a restage bridges without a restart"


def test_stale_final_relogs_on_cadence_not_every_cycle(monkeypatch, capsys):
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report=dict(STALE))
    bridged, missing = set(), {}
    _rows(monkeypatch, [ROW])
    for _ in range(bridge.MISS_LOG_EVERY + 1):
        bridge.bridge_cycle(None, c, bridged, missing)
    out = capsys.readouterr().out
    assert out.count("REFUSING") == 2, "expected attempt 1 and attempt MISS_LOG_EVERY only"


def test_stale_final_bridges_after_an_operator_restage(monkeypatch):
    # report_seeder.py restage returns the seed to preliminary; the refused sign must then
    # bridge on the very next cycle, no container restart (#102 AC4's other half).
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report=dict(STALE))
    bridged, missing = set(), {}
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, bridged, missing)
    assert not c.put_calls
    c.report = {"status": "preliminary"}
    bridge.bridge_cycle(None, c, bridged, missing)
    assert 7 in bridged and c.put_calls, "the restaged seed must accept the retried sign"
    (_, body), = c.put_calls
    assert body["conclusion"] == "Pneumothorax." and body["status"] == "final"


def test_stale_final_is_projected_over_when_the_flag_says_so(monkeypatch, capsys):
    monkeypatch.setattr(bridge, "OVERWRITE_STALE_FINAL", True)
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report=dict(STALE))
    bridged, missing = set(), {}
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, bridged, missing)
    (_, body), = c.put_calls
    assert body["conclusion"] == "Pneumothorax." and body["status"] == "final"
    assert 7 in bridged
    out = capsys.readouterr().out
    assert "projecting the human sign over it" in out, "an overwrite must never be silent either"


def test_our_own_prefixpoint_mangled_final_is_reprojected_clean(monkeypatch, capsys):
    # The s56689183 class: a TinyMCE-pasted body reached the RIS row double-encoded, and the
    # pre-fixpoint strip_html stored a half-stripped conclusion (outer tags gone, inner
    # entities unescaped back into literal tags). Running the FIXED strip over that stored
    # text lands exactly on today's projection -- proof it is our own old write, not a stale
    # rehearsal finalize -- so the bridge re-projects it clean instead of refusing.
    mangled_row = (9, "<p>&lt;p&gt;FINDINGS: Pneumothorax.&lt;/p&gt;</p>", "s124",
                   "Wei", "Chen", "prov-2", SIGNED_AT)
    prefixpoint_stored = "<p>FINDINGS: Pneumothorax.</p>"  # what the old one-pass strip wrote
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-9",
                    report={"status": "final", "conclusion": prefixpoint_stored})
    bridged, missing = set(), {}
    _rows(monkeypatch, [mangled_row])
    bridge.bridge_cycle(None, c, bridged, missing)
    (_, body), = c.put_calls
    assert body["conclusion"] == "FINDINGS: Pneumothorax." and body["status"] == "final"
    assert 9 in bridged
    out = capsys.readouterr().out
    assert "re-projecting it clean" in out, "a self-repair must say so"
    assert "REFUSING" not in out and "projecting the human sign over it" not in out, \
        "the repair must not read as a stale refusal or a flag-forced overwrite"


def test_a_foreign_final_that_strips_differently_is_still_refused(monkeypatch, capsys):
    # The guard the repair must never loosen: a stored text that is NOT a markup-variant of
    # this body (here, the seeded narrative wrapped in tags) strips to ITSELF, not to the
    # projection -- refuse, exactly as before.
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "final",
                            "conclusion": "<p>the seeded cohort narrative</p>"})
    bridged, missing = set(), {}
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, bridged, missing)
    assert not c.put_calls and 7 not in bridged
    assert "REFUSING" in capsys.readouterr().out


def test_our_own_truncated_write_still_reads_as_ours(monkeypatch):
    # The comparison is "modulo strip_html and the #91 marker" by construction: what we compare
    # against is the marker-prefixed clamp we would write today. Pin it so a marker change
    # cannot silently reclassify every past truncated write as stale.
    long_body = "HISTORY: dyspnea. " * 100 + "FINDINGS: " + "w" * 1500 + " IMPRESSION: large ptx."
    from report_text import strip_html
    stripped = strip_html(long_body)
    clamped, cut = clamp_conclusion(stripped, reserve=len(bridge.TRUNCATION_MARKER))
    assert cut is True
    ours = bridge.TRUNCATION_MARKER + clamped
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "final", "conclusion": ours})
    bridged = set()
    _rows(monkeypatch, [(7, long_body, "s123", "Jake", "Doctor", "prov-uuid-1", SIGNED_AT)])
    bridge.bridge_cycle(None, c, bridged, {})
    assert 7 in bridged and not c.put_calls


# --- #91: the shared clamp keeps the reading end, marked and logged ---------

def test_clamp_is_pure_and_reports_truncation(capsys):
    text, cut = clamp_conclusion("x" * 2000)
    assert cut is True and len(text) == FHIR2_CONCLUSION_MAX
    assert capsys.readouterr().out == "", "clamp_conclusion must not log; the caller owns that"


def test_clamp_short_text_untouched():
    assert clamp_conclusion("FINDINGS: ok. IMPRESSION: ok.") == ("FINDINGS: ok. IMPRESSION: ok.", False)


def test_reserve_is_charged_only_when_truncating():
    # A 1000-char body fits the 1024 cap raw; reserving marker room must not cut it anyway.
    text, cut = clamp_conclusion("y" * 1000, reserve=89)
    assert (text, cut) == ("y" * 1000, False)
    # Over the cap, the reserve comes out of the kept budget so marker + text fit the column.
    text, cut = clamp_conclusion("y" * 1025, reserve=89)
    assert cut is True and len(text) == FHIR2_CONCLUSION_MAX - 89


def test_clamp_drops_preamble_keeps_findings_and_impression():
    preamble = "WET READ: prelim note. " * 50   # pushes the total past the 1024 cap
    body = "FINDINGS: effusion. IMPRESSION: effusion."
    text, cut = clamp_conclusion(preamble + body)
    assert (text, cut) == (body, True), "FINDINGS onward fits -- preamble goes, IMPRESSION stays"


def test_clamp_keeps_tail_when_findings_alone_too_long():
    text = "FINDINGS: " + "z" * 2000 + " IMPRESSION: pneumothorax."
    out, cut = clamp_conclusion(text)
    assert cut is True and out.endswith("IMPRESSION: pneumothorax.")
    assert len(out) == FHIR2_CONCLUSION_MAX


def test_bridge_writes_marker_prefixed_tail(monkeypatch):
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1")
    long_body = "HISTORY: dyspnea. " * 100 + "FINDINGS: " + "w" * 1500 + " IMPRESSION: large pneumothorax."
    _rows(monkeypatch, [(7, long_body, "s123", "Jake", "Doctor", "prov-uuid-1", SIGNED_AT)])
    bridge.bridge_cycle(None, c, set(), {})
    (_, body), = c.put_calls
    assert body["status"] == "final"
    assert body["conclusion"].startswith(bridge.TRUNCATION_MARKER), "the cut must be visible in-band (#91)"
    assert body["conclusion"].endswith("IMPRESSION: large pneumothorax."), \
        "the clamp must keep the reading end -- IMPRESSION is what verification parses"
    assert len(body["conclusion"]) <= FHIR2_CONCLUSION_MAX


def test_bridge_logs_the_cut(monkeypatch, capsys):
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1")
    _rows(monkeypatch, [(7, "v" * 3000, "s123", "Jake", "Doctor", "prov-uuid-1", SIGNED_AT)])
    bridge.bridge_cycle(None, c, set(), {})
    assert "caps conclusion" in capsys.readouterr().out


def test_bridge_short_body_gets_no_marker(monkeypatch):
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1")
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {})
    (_, body), = c.put_calls
    assert bridge.TRUNCATION_MARKER not in body["conclusion"]
    assert body["conclusion"] == "Pneumothorax."


# --- #93: the signer reaches the bridged resource ---------------------------


def test_bridge_stamps_the_signer_as_performer(monkeypatch):
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1")
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {})
    (_, body), = c.put_calls
    assert body["performer"] == [{"reference": "Practitioner/prov-uuid-1",
                                  "display": "Jake Doctor"}], \
        "a UI sign attributes the report; the bridged equivalent must too (#93)"


def test_missing_interpreter_still_bridges_without_performer(monkeypatch, capsys):
    # Losing the sign would be worse than losing the attribution: an interpreter-less
    # COMPLETED row still flips, unstamped, and the log line says so.
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1")
    _rows(monkeypatch, [(7, "Pneumothorax.", "s123", None, None, None, SIGNED_AT)])
    bridge.bridge_cycle(None, c, set(), {})
    (_, body), = c.put_calls
    assert body["status"] == "final"
    assert "performer" not in body
    assert "UNKNOWN: no interpreter recorded" in capsys.readouterr().out


# --- #110: the flip restamps the sign instant -------------------------------

def test_bridge_restamps_issued_with_the_sign_instant(monkeypatch):
    # The flip reuses the study's SEEDED report, so without a restamp `issued` keeps the ETL
    # seed's timestamp. The #70 hosted run produced a report signed 2026-08-07 carrying an
    # issued of 2026-07-24, and docs/signoff-link.md maps issued -> the poller's signedAt.
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "preliminary", "issued": "2026-07-24T02:14:10.000+00:00"})
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {})
    (_, body), = c.put_calls
    assert body["issued"] == "2026-08-07T19:11:38.000+00:00", \
        "issued must carry the sign instant, not the seed's timestamp (#110)"


def test_bridge_leaves_issued_alone_when_the_row_carries_no_timestamp(monkeypatch):
    # Both columns null is not a reason to invent a sign time: keep the seed value, which is at
    # least a real timestamp, rather than stamping "now" and calling a bridge cycle the read.
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "preliminary", "issued": "2026-07-24T02:14:10.000+00:00"})
    _rows(monkeypatch, [(7, "Pneumothorax.", "s123", "Jake", "Doctor", "prov-uuid-1", None)])
    bridge.bridge_cycle(None, c, set(), {})
    (_, body), = c.put_calls
    assert body["issued"] == "2026-07-24T02:14:10.000+00:00"
    assert body["status"] == "final", "a missing timestamp must never cost the sign itself"


def test_fhir_instant_formats_a_naive_datetime_as_utc():
    assert bridge._fhir_instant(datetime(2026, 8, 7, 19, 11, 38)) == "2026-08-07T19:11:38.000+00:00"
    assert bridge._fhir_instant(None) is None


# --- #89: the AI pre-sign draft is never the sign target --------------------

PRESIGN = "e3641471-3f25-57b4-ab27-a3ebc66e481e"


def _bundle(*resources):
    return {"entry": [{"resource": r} for r in resources]}


def _dr(rid, code=None, based_on="ServiceRequest/o"):
    r = {"id": rid, "basedOn": [{"reference": based_on}]}
    if code:
        r["code"] = {"coding": [{"code": code}]}
    return r


def _client_with_bundle(monkeypatch, bundle, ris_answers=None):
    """`ris_answers` maps a report id to what the RIS answers for it: a status, or the privilege it
    names in a 403. The RIS knows no other id."""
    def ris(url, params=None):
        answer = (ris_answers or {}).get(url.rsplit("/radiologyreport/", 1)[1], 404)
        status, missing = (403, answer) if isinstance(answer, str) else (answer, "")
        return httpx.Response(status, request=httpx.Request("GET", url),
                              json={"error": {"message": f"[Privileges required: {missing}]"}})

    c = OmrsClient()
    monkeypatch.setattr(c, "_fget", lambda path, params=None: bundle)
    monkeypatch.setattr(c, "_http", types.SimpleNamespace(get=ris))
    return c


def test_draft_first_in_bundle_is_skipped(monkeypatch):
    # The dangerous ordering: fhir2's bundle order is unspecified, and if the draft comes first
    # the old first-match code flipped the AI draft to final -- a forged human sign (#89).
    c = _client_with_bundle(monkeypatch, _bundle(_dr("draft-1", code=PRESIGN), _dr("seeded-1")))
    assert c.find_seeded_report("p", "o") == "seeded-1"


def test_only_a_draft_matches_nothing(monkeypatch):
    c = _client_with_bundle(monkeypatch, _bundle(_dr("draft-1", code=PRESIGN)))
    assert c.find_seeded_report("p", "o") is None


def test_other_orders_reports_are_ignored(monkeypatch):
    c = _client_with_bundle(monkeypatch, _bundle(
        _dr("other-order", based_on="ServiceRequest/elsewhere"), _dr("seeded-1")))
    assert c.find_seeded_report("p", "o") == "seeded-1"


@pytest.mark.parametrize("answer", [200, "Edit Radiology Reports"], ids=["may edit", "may only read"])
def test_the_ris_copy_of_a_draft_is_skipped(monkeypatch, answer):
    # The RIS saves the radiologist's draft on the same order with the same code as the seed (#164).
    # It is unsigned, and `report_seeder finalize` would call it final.
    bundle = _bundle(_dr("draft-1"), _dr("seeded-1"))
    c = _client_with_bundle(monkeypatch, bundle, {"draft-1": answer})
    assert c.find_seeded_report("p", "o") == "seeded-1"
    c = _client_with_bundle(monkeypatch, _bundle(_dr("draft-1")), {"draft-1": answer})
    assert c.find_seeded_report("p", "o") is None


def test_an_account_that_may_not_read_ris_reports_still_finds_the_seed(monkeypatch):
    c = _client_with_bundle(monkeypatch, _bundle(_dr("seeded-1")), {"seeded-1": "Get Radiology Reports"})
    assert c.find_seeded_report("p", "o") == "seeded-1"


def test_a_ris_that_is_down_is_not_a_no(monkeypatch):
    c = _client_with_bundle(monkeypatch, _bundle(_dr("draft-1"), _dr("seeded-1")), {"draft-1": 503})
    with pytest.raises(httpx.HTTPStatusError):
        c.find_seeded_report("p", "o")


def test_concept_override_env_is_honoured(monkeypatch):
    monkeypatch.setenv("FHIR2_PRESIGN_REPORT_CONCEPT", "custom-concept")
    c = _client_with_bundle(monkeypatch, _bundle(
        _dr("draft-1", code="custom-concept"), _dr("seeded-1")))
    assert c.find_seeded_report("p", "o") == "seeded-1"


# --- #105 Class B: never trade an impression for one that has none ---------

# The exact shape the three host studies arrived in: the head kept, the tail dropped at the
# IMPRESSION header, whitespace runs collapsed. Synthetic text, real shape -- a cohort
# subject's narrative is patient data and never belongs in a fixture.
_SEEDED_FULL = ("INDICATION: Dyspnoea. FINDINGS: Small right apical pneumothorax with no "
                "mediastinal shift. IMPRESSION: Small right apical pneumothorax; recommend "
                "follow-up radiograph.")
_HEAD_ONLY = ("INDICATION: Dyspnoea. FINDINGS: Small right apical pneumothorax with no "
              "mediastinal shift.")
_ROW_HEAD_ONLY = (7, f"<p>{_HEAD_ONLY}</p>", "s123", "Jake", "Doctor", "prov-uuid-1", SIGNED_AT)


def test_a_signed_body_that_lost_its_impression_does_not_overwrite_the_seed(monkeypatch, capsys):
    """The #105 Class B defect, at the only writer that can cause it. Three cohort studies
    reached the host with the impression gone; verification parses `conclusion` and the
    flip-to-final rehearsal cues on that section, so the loss degrades both silently."""
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "preliminary", "conclusion": _SEEDED_FULL})
    bridged, missing = set(), {}
    _rows(monkeypatch, [_ROW_HEAD_ONLY])
    bridge.bridge_cycle(None, c, bridged, missing)
    out = capsys.readouterr().out
    assert not c.put_calls, "the seeded narrative must survive"
    assert "NO IMPRESSION" in out and "s123" in out and "#105" in out
    assert "BRIDGE_ALLOW_IMPRESSION_LOSS" in out and "restage" in out, \
        "the line must name the remedies"
    assert 7 not in bridged, "a refusal must keep retrying, so a corrected re-sign bridges"


def test_a_corrected_re_sign_bridges_without_a_restart(monkeypatch):
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "preliminary", "conclusion": _SEEDED_FULL})
    bridged, missing = set(), {}
    _rows(monkeypatch, [_ROW_HEAD_ONLY])
    bridge.bridge_cycle(None, c, bridged, missing)
    assert not c.put_calls
    _rows(monkeypatch, [(7, f"<p>{_SEEDED_FULL}</p>", "s123", "Jake", "Doctor",
                         "prov-uuid-1", SIGNED_AT)])
    bridge.bridge_cycle(None, c, bridged, missing)
    assert 7 in bridged and c.put_calls, "the corrected sign must land on the next cycle"
    (_, body), = c.put_calls
    assert "IMPRESSION" in body["conclusion"] and body["status"] == "final"


def test_impression_loss_is_projected_when_the_flag_says_so(monkeypatch):
    # A radiologist may genuinely sign a body with no impression; the operator can say so.
    monkeypatch.setattr(bridge, "ALLOW_IMPRESSION_LOSS", True)
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "preliminary", "conclusion": _SEEDED_FULL})
    bridged, missing = set(), {}
    _rows(monkeypatch, [_ROW_HEAD_ONLY])
    bridge.bridge_cycle(None, c, bridged, missing)
    (_, body), = c.put_calls
    assert body["conclusion"] == _HEAD_ONLY and 7 in bridged


def test_the_guard_does_not_block_a_seed_that_never_had_an_impression(monkeypatch):
    # Only a LOSS is refused. A seed with no impression cannot lose one, so the sign lands.
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "preliminary", "conclusion": "FINDINGS: seed."})
    bridged, missing = set(), {}
    _rows(monkeypatch, [_ROW_HEAD_ONLY])
    bridge.bridge_cycle(None, c, bridged, missing)
    assert c.put_calls and 7 in bridged


def test_a_conclusion_header_counts_as_an_impression(monkeypatch):
    # report_body folds CONCLUSION into the impression key; the guard must fold it too, or a
    # report that says CONCLUSION reads as impression-less and is refused for nothing.
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "preliminary", "conclusion": _SEEDED_FULL})
    bridged, missing = set(), {}
    _rows(monkeypatch, [(7, f"<p>{_HEAD_ONLY} CONCLUSION: No pneumothorax.</p>", "s123",
                         "Jake", "Doctor", "prov-uuid-1", SIGNED_AT)])
    bridge.bridge_cycle(None, c, bridged, missing)
    assert c.put_calls and 7 in bridged, "a CONCLUSION section is an impression"


def test_a_clamped_long_body_keeps_its_impression_and_still_bridges(monkeypatch):
    # The clamp keeps the TAIL, so a truncated sign still carries IMPRESSION and must not trip
    # the guard -- otherwise every over-cap report would be refused.
    long_body = "INDICATION: " + ("history " * 200) + _SEEDED_FULL
    assert len(long_body) > FHIR2_CONCLUSION_MAX
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "preliminary", "conclusion": _SEEDED_FULL})
    bridged, missing = set(), {}
    _rows(monkeypatch, [(7, f"<p>{long_body}</p>", "s123", "Jake", "Doctor",
                         "prov-uuid-1", SIGNED_AT)])
    bridge.bridge_cycle(None, c, bridged, missing)
    assert c.put_calls and 7 in bridged
    (_, body), = c.put_calls
    assert "IMPRESSION" in body["conclusion"]


# --- #159: a refused sign is shown on the reading worklist -----------------

class _Resp:
    def __init__(self, status_code=204, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _FakeWorklist:
    """The worklist-api calls WorklistRefusals makes, recorded. `up=False` fails every call.
    A refusal posted or deleted shows on the rows, so a second bridge instance reads it back.
    `get_status` and `delete_status` make the API answer with an error instead (#192): a GET
    that is not a 200 carries the worklist-api's 503 body, and a DELETE that is not a 204
    changes nothing."""

    def __init__(self, rows=None, up=True):
        self.rows = rows if rows is not None else [
            {"accessionNumber": "s123", "studyInstanceUID": "1.2.3", "workflowId": "wf-s123"}]
        self.up = up
        self.get_status, self.delete_status = 200, 204
        self.gets, self.posts, self.deletes = 0, [], []

    def _check(self):
        if not self.up:
            raise ConnectionError("worklist-api is down")

    def get(self, url, timeout):
        self._check()
        self.gets += 1
        if self.get_status != 200:
            return _Resp(self.get_status, {"detail": "Orthanc unreachable: connection refused"})
        return _Resp(200, {"items": self.rows})

    def post(self, url, json, timeout):
        self._check()
        self.posts.append((url, json))
        for row in self.rows:
            if row["studyInstanceUID"] == json["studyInstanceUID"]:
                row.update(step=json["state"], stepReason=json["reason"])
        return _Resp(204)

    def delete(self, url, timeout):
        self._check()
        self.deletes.append(url)
        if self.delete_status != 204:
            return _Resp(self.delete_status)
        for row in self.rows:
            if url.endswith(f"/state/{row['studyInstanceUID']}/refusal"):
                row.pop("step", None)
                row.pop("stepReason", None)
        return _Resp(204)


def _refusals(**kw):
    wl = _FakeWorklist(**kw)
    return wl, bridge.WorklistRefusals("http://wl", http=wl)


def _stale_client():
    return _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                       report=dict(STALE))


def test_a_refused_sign_is_shown_once_with_its_reason_and_no_report_text(monkeypatch):
    wl, refusals = _refusals()
    c = _stale_client()
    _rows(monkeypatch, [ROW])
    bridged, missing = set(), {}
    for _ in range(bridge.MISS_LOG_EVERY + 1):
        bridge.bridge_cycle(None, c, bridged, missing, refusals)
    (url, body), = wl.posts
    assert url == "http://wl/state"
    assert body["studyInstanceUID"] == "1.2.3" and body["workflowId"] == "wf-s123"
    assert body["state"] == "SIGN_REFUSED" and body["reason"] == "stale_final"
    assert "readState" not in body, "a refused sign must not read as a finished read"
    assert "Pneumothorax" not in str(body), "the worklist gets a code, never report text"


def test_the_refusal_is_shown_again_when_its_reason_changes(monkeypatch):
    wl, refusals = _refusals()
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1",
                    report={"status": "preliminary", "conclusion": _SEEDED_FULL})
    _rows(monkeypatch, [_ROW_HEAD_ONLY])
    bridged, missing = set(), {}
    bridge.bridge_cycle(None, c, bridged, missing, refusals)
    c.report = {"status": "final", "conclusion": _SEEDED_FULL}
    bridge.bridge_cycle(None, c, bridged, missing, refusals)
    bridge.bridge_cycle(None, c, bridged, missing, refusals)
    assert [b["reason"] for _, b in wl.posts] == ["impression_missing", "stale_final"]


def test_the_refusal_comes_off_the_row_when_the_sign_lands(monkeypatch):
    wl, refusals = _refusals()
    c = _stale_client()
    _rows(monkeypatch, [ROW])
    bridged, missing = set(), {}
    bridge.bridge_cycle(None, c, bridged, missing, refusals)
    c.report = {"status": "preliminary"}
    bridge.bridge_cycle(None, c, bridged, missing, refusals)
    assert c.put_calls and 7 in bridged
    assert wl.deletes == ["http://wl/state/1.2.3/refusal"]
    assert not refusals.shown


def test_the_refusal_comes_off_the_row_when_its_report_is_voided(monkeypatch):
    # A restage voids the RIS report, so it drops out of the COMPLETED rows.
    wl, refusals = _refusals()
    c = _stale_client()
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {}, refusals)
    _rows(monkeypatch, [])
    bridge.bridge_cycle(None, c, set(), {}, refusals)
    assert wl.deletes == ["http://wl/state/1.2.3/refusal"]


def test_a_sign_that_bridges_first_time_changes_nothing_on_the_worklist(monkeypatch):
    wl, refusals = _refusals()
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1")
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {}, refusals)
    bridge.bridge_cycle(None, c, set(), {}, refusals)
    assert c.put_calls
    assert wl.gets == 1, "only the one start-up read of the refusals already there"
    assert (wl.posts, wl.deletes) == ([], [])


def test_a_refusal_comes_off_when_the_override_lands_after_a_restart(monkeypatch):
    # Setting BRIDGE_OVERWRITE_STALE_FINAL recreates the container: the new bridge has to
    # clear the refusal the old one put up (review of !230).
    wl = _FakeWorklist()
    c = _stale_client()
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {}, bridge.WorklistRefusals("http://wl", http=wl))
    assert wl.rows[0]["step"] == "SIGN_REFUSED"
    monkeypatch.setattr(bridge, "OVERWRITE_STALE_FINAL", True)
    restarted = bridge.WorklistRefusals("http://wl", http=wl)
    bridge.bridge_cycle(None, c, set(), {}, restarted)
    assert c.put_calls
    assert wl.deletes == ["http://wl/state/1.2.3/refusal"]
    assert "step" not in wl.rows[0] and not restarted.shown


def _projected_conclusion(monkeypatch):
    c = _FakeClient(order={"patient_uuid": "p", "order_uuid": "o"}, fhir_id="dr-1")
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {})
    return c.put_calls[0][1]["conclusion"]


def test_a_restarted_bridge_clears_a_refusal_whose_sign_already_landed(monkeypatch):
    # The sign landed while the bridge was down, or the previous container projected it and
    # failed to clear: the next one finds its own conclusion already final.
    wl = _FakeWorklist()
    c = _stale_client()
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {}, bridge.WorklistRefusals("http://wl", http=wl))
    c.report = {"status": "final", "conclusion": _projected_conclusion(monkeypatch)}
    bridged = set()
    bridge.bridge_cycle(None, c, bridged, {}, bridge.WorklistRefusals("http://wl", http=wl))
    assert 7 in bridged and not c.put_calls
    assert wl.deletes == ["http://wl/state/1.2.3/refusal"]


def test_a_clear_asked_for_before_the_worklist_answers_is_done_once_it_does(monkeypatch):
    wl = _FakeWorklist()
    c = _stale_client()
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {}, bridge.WorklistRefusals("http://wl", http=wl))
    c.report = {"status": "final", "conclusion": _projected_conclusion(monkeypatch)}
    wl.up = False
    restarted = bridge.WorklistRefusals("http://wl", http=wl)
    bridged = set()
    bridge.bridge_cycle(None, c, bridged, {}, restarted)
    assert 7 in bridged and not wl.deletes
    wl.up = True
    bridge.bridge_cycle(None, c, bridged, {}, restarted)
    assert wl.deletes == ["http://wl/state/1.2.3/refusal"]
    assert "step" not in wl.rows[0]


def test_a_worklist_outage_never_stops_the_bridge_and_is_retried_on_the_cadence(monkeypatch, capsys):
    wl, refusals = _refusals(up=False)
    c = _stale_client()
    _rows(monkeypatch, [ROW])
    bridged, missing = set(), {}
    for _ in range(bridge.MISS_LOG_EVERY - 1):
        bridge.bridge_cycle(None, c, bridged, missing, refusals)
    assert "could not read the worklist" in capsys.readouterr().out
    wl.up = True
    bridge.bridge_cycle(None, c, bridged, missing, refusals)   # attempt MISS_LOG_EVERY
    assert [b["reason"] for _, b in wl.posts] == ["stale_final"]


def test_a_study_missing_from_the_worklist_is_logged_not_published(monkeypatch, capsys):
    wl, refusals = _refusals(rows=[])
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, _stale_client(), set(), {}, refusals)
    assert not wl.posts
    assert "no worklist row" in capsys.readouterr().out


# --- #192: an error answer from the worklist-api is not an answer ---------

def test_a_503_at_startup_is_not_read_as_no_refusals(monkeypatch, capsys):
    """A stack restart: the bridge comes up before Orthanc, so /worklist answers 503 with a JSON
    body. That used to parse as an empty worklist, and the refusal from before the restart was
    never cleared."""
    wl = _FakeWorklist()
    c = _stale_client()
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {}, bridge.WorklistRefusals("http://wl", http=wl))
    assert wl.rows[0]["step"] == "SIGN_REFUSED"
    monkeypatch.setattr(bridge, "OVERWRITE_STALE_FINAL", True)
    wl.get_status = 503
    restarted = bridge.WorklistRefusals("http://wl", http=wl)
    bridged = set()
    bridge.bridge_cycle(None, c, bridged, {}, restarted)
    assert not restarted.loaded
    assert "the worklist answered 503" in capsys.readouterr().out
    assert c.put_calls and 7 in bridged and not wl.deletes
    wl.get_status = 200
    bridge.bridge_cycle(None, c, bridged, {}, restarted)
    assert restarted.loaded
    assert wl.deletes == ["http://wl/state/1.2.3/refusal"]
    assert "step" not in wl.rows[0] and not restarted.shown


def test_a_503_when_showing_a_refusal_is_retried_not_read_as_no_row(monkeypatch, capsys):
    wl, refusals = _refusals()
    refusals.load()
    wl.get_status = 503
    c = _stale_client()
    _rows(monkeypatch, [ROW])
    bridged, missing = set(), {}
    bridge.bridge_cycle(None, c, bridged, missing, refusals)
    out = capsys.readouterr().out
    assert "could not read the worklist" in out and "no worklist row" not in out
    assert not wl.posts
    wl.get_status = 200
    for _ in range(bridge.MISS_LOG_EVERY - 1):
        bridge.bridge_cycle(None, c, bridged, missing, refusals)
    assert [b["reason"] for _, b in wl.posts] == ["stale_final"]


def test_a_clear_whose_delete_fails_is_sent_again_on_the_cadence(monkeypatch, capsys):
    wl, refusals = _refusals()
    c = _stale_client()
    _rows(monkeypatch, [ROW])
    bridged, missing = set(), {}
    bridge.bridge_cycle(None, c, bridged, missing, refusals)
    wl.delete_status = 503
    c.report = {"status": "preliminary"}
    bridge.bridge_cycle(None, c, bridged, missing, refusals)
    assert 7 in bridged and len(wl.deletes) == 1
    assert "trying again" in capsys.readouterr().out
    wl.delete_status = 204
    for _ in range(bridge.MISS_LOG_EVERY - 1):
        bridge.bridge_cycle(None, c, bridged, missing, refusals)
    assert len(wl.deletes) == 1, "retried on the cadence, not every cycle"
    bridge.bridge_cycle(None, c, bridged, missing, refusals)
    assert len(wl.deletes) == 2
    assert "step" not in wl.rows[0]
    assert "off the worklist now" in capsys.readouterr().out
    for _ in range(bridge.MISS_LOG_EVERY):
        bridge.bridge_cycle(None, c, bridged, missing, refusals)
    assert len(wl.deletes) == 2, "nothing left to retry once it is off"


def test_a_pending_clear_never_takes_off_a_refusal_shown_after_it():
    """The DELETE failed, then the study was refused again before the retry: the retry is for
    the old refusal and must not remove the new one."""
    wl, refusals = _refusals()
    refusals.load()
    refusals.refused("s123", "stale_final")
    wl.delete_status = 503
    refusals.cleared("s123")
    wl.delete_status = 204
    refusals.refused("s123", "impression_missing")
    for _ in range(bridge.MISS_LOG_EVERY):
        refusals.retry_clears()
    assert len(wl.deletes) == 1
    assert wl.rows[0]["step"] == "SIGN_REFUSED"
    assert refusals.shown == {"s123": ("1.2.3", "impression_missing")}


# --- #168: a report too long for `conclusion` reaches fhir2 whole --------------------------------

# About 1,900 characters as the RIS editor stores it, with the part the clamp cuts at the top.
LONG_HTML = ("<p>INDICATION: Chest pain.</p>\r\n<p>FINDINGS:<br />The first line.<br />"
             + "The lungs are clear. " * 80 + "</p>\r\n<p>IMPRESSION: No acute finding.</p>")
LONG_ROW = (7, LONG_HTML, "s123", "Jake", "Doctor", "prov-uuid-1", SIGNED_AT)
ORDER = {"patient_uuid": "pat-1", "order_uuid": "o"}
A_LAB = {"resourceType": "Observation", "code": {"coding": [{"code": "a-lab-concept"}]}}


def _signed(text="An earlier sign.", when="2026-08-07T19:11:38+00:00"):
    """A stored text as fhir2 gives it back: the time of SIGNED_AT, without the milliseconds."""
    return {"resourceType": "Observation", "valueString": text, "effectiveDateTime": when,
            "code": {"coding": [{"code": signed_text.DEFAULT_CONCEPT}]}}


def _refusal(status):
    request = httpx.Request("POST", "http://fhir2/Observation")
    return httpx.HTTPStatusError("refused", request=request,
                                 response=httpx.Response(status, request=request))


def _failing(c, method, errors):
    """Make `c`'s method raise each error in turn, and then work again."""
    real, pending = getattr(c, method), list(errors)

    def call(*args):
        if pending:
            raise pending.pop(0)
        return real(*args)
    setattr(c, method, call)


@pytest.fixture
def no_waiting(monkeypatch):
    waits = []
    monkeypatch.setattr(bridge.time, "sleep", waits.append)
    return waits


def test_a_long_report_is_stored_whole_before_it_turns_final(monkeypatch, capsys):
    """The poller starts verification on the flip to final, so the text has to be there first."""
    c = _FakeClient(order=ORDER, fhir_id="dr-1")
    _rows(monkeypatch, [LONG_ROW])
    bridge.bridge_cycle(None, c, set(), {})
    assert c.writes == [("POST", "Observation/text-1"), ("PUT", "DiagnosticReport/dr-1")]
    (_, report), = c.put_calls
    assert report["result"] == [{"reference": "Observation/text-1"}] and report["status"] == "final"
    assert report["conclusion"].startswith(bridge.TRUNCATION_MARKER)
    assert "The first line." not in report["conclusion"], "the body must be one the clamp really cuts"
    assert c.observations["Observation/text-1"] == {
        "resourceType": "Observation", "status": "final",
        "code": {"coding": [{"code": "5c2e9d5a-1aa7-5cfd-930c-264a0c7118ab"}],
                 "text": "Signed radiology report text"},
        "subject": {"reference": "Patient/pat-1"},
        "effectiveDateTime": "2026-08-07T19:11:38.000+00:00",
        "valueString": html_to_lines(LONG_HTML)}
    assert "INDICATION: Chest pain.\n\nFINDINGS:\nThe first line.\n" in html_to_lines(LONG_HTML)
    out = capsys.readouterr().out
    assert "the full text is Observation/text-1" in out
    assert "Chest pain" not in out, "the log names the report, never its text"


def test_a_report_that_fits_is_not_stored_twice(monkeypatch):
    c = _FakeClient(order=ORDER, fhir_id="dr-1")
    _rows(monkeypatch, [ROW])
    bridge.bridge_cycle(None, c, set(), {})
    assert c.writes == [("PUT", "DiagnosticReport/dr-1")]
    assert "result" not in c.put_calls[0][1]


def test_a_failed_save_does_not_leave_a_copy_of_the_text_each_cycle(monkeypatch):
    """Also for a patient with more long reports than fhir2 puts on its first page."""
    c = _FakeClient(order=ORDER, fhir_id="dr-1",
                    observations={f"Observation/old-{i}": _signed(f"Report {i}.") for i in range(12)})
    _failing(c, "_fput", [_refusal(500), _refusal(500)])
    _rows(monkeypatch, [LONG_ROW])
    bridged = set()
    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            bridge.bridge_cycle(None, c, bridged, {})
    bridge.bridge_cycle(None, c, bridged, {})
    assert [w for w in c.writes if w[0] == "POST"] == [("POST", "Observation/text-1")]
    assert c.put_calls[0][1]["result"] == [{"reference": "Observation/text-1"}] and 7 in bridged


def test_a_full_text_fhir2_keeps_refusing_never_costs_the_sign(monkeypatch, capsys, no_waiting):
    """422 is what the live server answers when the concept was never provisioned."""
    c = _FakeClient(order=ORDER, fhir_id="dr-1")
    _failing(c, "_fpost", [_refusal(422)] * 9)
    _rows(monkeypatch, [LONG_ROW])
    bridged = set()
    bridge.bridge_cycle(None, c, bridged, {})
    (_, report), = c.put_calls
    assert 7 in bridged and report["status"] == "final" and "result" not in report
    assert report["conclusion"].startswith(bridge.TRUNCATION_MARKER)
    assert no_waiting == [bridge.FULL_TEXT_RETRY_SECONDS] * 2, "three tries, then the sign lands"
    out = capsys.readouterr().out
    assert out.count("HTTP 422") == 3 and "verification sees a partial body" in out


def test_a_5xx_for_the_full_text_is_an_outage_and_the_sign_waits_for_it(monkeypatch, capsys, no_waiting):
    """Three 5xx answers are OpenMRS restarting, not a refusal. A sign that landed cut then would
    stay cut: a report that is final with our own conclusion is never tried again."""
    c = _FakeClient(order=ORDER, fhir_id="dr-1")
    _failing(c, "_fpost", [_refusal(503)] * bridge.FULL_TEXT_TRIES)
    _rows(monkeypatch, [LONG_ROW])
    bridged, missing = set(), {}
    bridge.bridge_cycle(None, c, bridged, missing)
    assert not c.put_calls and not bridged, "a 5xx must not turn the report final without its text"
    out = capsys.readouterr().out
    assert out.count("HTTP 503") == bridge.FULL_TEXT_TRIES + 1 and "the sign waits for it" in out
    assert "partial body" not in out
    bridge.bridge_cycle(None, c, bridged, missing)
    assert 7 in bridged and 7 not in missing
    assert c.put_calls[0][1]["result"] == [{"reference": "Observation/text-1"}]


def test_a_sign_waiting_for_its_full_text_does_not_hold_back_the_next_report(monkeypatch, no_waiting):
    c = _FakeClient(order=ORDER, fhir_id="dr-1")
    _failing(c, "_fpost", [_refusal(502)] * bridge.FULL_TEXT_TRIES)
    _rows(monkeypatch, [LONG_ROW, (8,) + ROW[1:]])
    bridged = set()
    bridge.bridge_cycle(None, c, bridged, {})
    assert bridged == {8} and c.writes == [("PUT", "DiagnosticReport/dr-1")]


def test_an_outage_that_outlasts_the_wait_lands_the_sign_cut(monkeypatch, capsys, no_waiting):
    """A lost sign is worse than a cut one, so the wait for the full text has an end."""
    c = _FakeClient(order=ORDER, fhir_id="dr-1")
    cycles = bridge.FULL_TEXT_OUTAGE_CYCLES
    _failing(c, "_fpost", [_refusal(500)] * (bridge.FULL_TEXT_TRIES * cycles))
    _rows(monkeypatch, [LONG_ROW])
    bridged, missing = set(), {}
    for _ in range(cycles - 1):
        bridge.bridge_cycle(None, c, bridged, missing)
    assert not c.put_calls and not bridged
    bridge.bridge_cycle(None, c, bridged, missing)
    (_, report), = c.put_calls
    assert 7 in bridged and report["status"] == "final" and "result" not in report
    assert report["conclusion"].startswith(bridge.TRUNCATION_MARKER)
    assert "verification sees a partial body" in capsys.readouterr().out


def test_a_refusal_on_the_last_try_still_lands_the_sign_cut(monkeypatch, no_waiting):
    """The last answer decides: two 5xx and then a 422 is fhir2 refusing the text."""
    c = _FakeClient(order=ORDER, fhir_id="dr-1")
    _failing(c, "_fpost", [_refusal(503), _refusal(503), _refusal(422)])
    _rows(monkeypatch, [LONG_ROW])
    bridged = set()
    bridge.bridge_cycle(None, c, bridged, {})
    assert 7 in bridged and "result" not in c.put_calls[0][1]


def test_one_refusal_is_not_the_last_word(monkeypatch, no_waiting):
    """The hosted run had a lone 401 in the middle of a good run (docs/signoff-link.md)."""
    c = _FakeClient(order=ORDER, fhir_id="dr-1")
    _failing(c, "_fpost", [_refusal(401)])
    _rows(monkeypatch, [LONG_ROW])
    bridge.bridge_cycle(None, c, set(), {})
    assert c.put_calls[0][1]["result"] == [{"reference": "Observation/text-1"}]


def test_an_outage_leaves_the_whole_report_for_the_next_cycle(monkeypatch):
    c = _FakeClient(order=ORDER, fhir_id="dr-1")
    _failing(c, "_fpost", [httpx.ConnectError("down")])
    _rows(monkeypatch, [LONG_ROW])
    bridged = set()
    with pytest.raises(httpx.ConnectError):
        bridge.bridge_cycle(None, c, bridged, {})
    assert not c.put_calls and not bridged, "an outage must not turn the report final without its text"
    bridge.bridge_cycle(None, c, bridged, {})
    assert 7 in bridged and c.put_calls[0][1]["result"] == [{"reference": "Observation/text-1"}]


@pytest.mark.parametrize("row, new", [(ROW, []), (LONG_ROW, ["Observation/text-1"])],
                         ids=["the new report fits", "the new report is long"])
def test_a_new_sign_replaces_the_text_of_the_last_one(monkeypatch, row, new):
    """The old text goes off the report with the same save, and is voided only after it. A result
    that is not ours stays."""
    c = _FakeClient(order=ORDER, fhir_id="dr-1",
                    observations={"Observation/old": _signed(), "Observation/lab": A_LAB},
                    report={"status": "preliminary", "result": [{"reference": "Observation/old"},
                                                                {"reference": "Observation/lab"}]})
    _rows(monkeypatch, [row])
    bridge.bridge_cycle(None, c, set(), {})
    assert [r["reference"] for r in c.put_calls[0][1]["result"]] == ["Observation/lab", *new]
    assert c.writes[-2:] == [("PUT", "DiagnosticReport/dr-1"), ("DELETE", "Observation/old")]
    assert "Observation/lab" in c.observations


def test_the_same_words_signed_for_two_studies_are_stored_twice(monkeypatch):
    """One shared Observation would disappear from both reports when one study is restaged."""
    other = {"Observation/other-study": _signed(html_to_lines(LONG_HTML), "2026-08-07T18:02:00+00:00")}
    c = _FakeClient(order=ORDER, fhir_id="dr-1", observations=other)
    _rows(monkeypatch, [LONG_ROW])
    bridge.bridge_cycle(None, c, set(), {})
    assert c.put_calls[0][1]["result"] == [{"reference": "Observation/text-1"}]


def test_a_sign_without_a_time_reuses_its_text_by_the_words_alone(monkeypatch):
    c = _FakeClient(order=ORDER, fhir_id="dr-1")
    _failing(c, "_fput", [_refusal(500)])
    _rows(monkeypatch, [(*LONG_ROW[:-1], None)])
    with pytest.raises(httpx.HTTPStatusError):
        bridge.bridge_cycle(None, c, set(), {})
    bridge.bridge_cycle(None, c, set(), {})
    assert [w for w in c.writes if w[0] == "POST"] == [("POST", "Observation/text-1")]


def test_a_text_the_report_already_links_is_kept(monkeypatch):
    """It is found and linked again, so it must not be voided as the old one."""
    c = _FakeClient(order=ORDER, fhir_id="dr-1",
                    observations={"Observation/old": _signed(html_to_lines(LONG_HTML))},
                    report={"status": "preliminary", "result": [{"reference": "Observation/old"}]})
    _rows(monkeypatch, [LONG_ROW])
    bridge.bridge_cycle(None, c, set(), {})
    assert c.put_calls[0][1]["result"] == [{"reference": "Observation/old"}]
    assert c.writes == [("PUT", "DiagnosticReport/dr-1")] and "Observation/old" in c.observations


def test_an_old_text_that_cannot_be_voided_does_not_stop_the_bridge(monkeypatch, capsys):
    c = _FakeClient(order=ORDER, fhir_id="dr-1", observations={"Observation/old": _signed()},
                    report={"status": "preliminary", "result": [{"reference": "Observation/old"}]})
    _failing(c, "_fdelete", [_refusal(403)])
    _rows(monkeypatch, [ROW])
    bridged = set()
    bridge.bridge_cycle(None, c, bridged, {})
    assert 7 in bridged and "could not void the old signed text Observation/old" in capsys.readouterr().out


def test_the_marker_wording_is_frozen():
    """A final report is recognised as our own work by its exact conclusion. A new wording would
    turn every long report signed before it into a refused stale final."""
    assert bridge.TRUNCATION_MARKER == ("[TRUNCATED BY ris-sign-bridge: fhir2 caps conclusion at "
                                        "1024 chars; full text in RIS] ")
