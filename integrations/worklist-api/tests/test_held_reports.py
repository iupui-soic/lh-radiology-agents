"""Signed reports on hold, for the radiologist who signed them (#227): held_reports.py and what the
inbox makes of it.

The step store is the real one. Orthanc and the RIS are fakes that count what they are asked, and the
last group runs the real RecordReader against an httpx transport that answers like the RIS.
"""
from __future__ import annotations

import asyncio
import re

import httpx
import pytest
from fastapi.testclient import TestClient

import held_reports
from ack import Caller, Proof
from held_reports import HeldReports
from inbox import RecordReader
from main import create_app
from store import PriorityStore

ME, OTHER = "prov-me", "prov-other"
SINCE = "2026-12-26T08:00:00+00:00"
LATER = "2026-12-26T09:30:00+00:00"
PROOF = Proof(cookies={"JSESSIONID": "sess-live"})


class FakeOrthanc:
    def __init__(self, accessions: dict[str, str], error: Exception | None = None):
        self.accessions, self.error = accessions, error
        self.asked: list[str] = []

    async def get_study(self, orthanc_study_id: str) -> dict:
        self.asked.append(orthanc_study_id)
        if self.error:
            raise self.error
        return {"MainDicomTags": {"AccessionNumber": self.accessions.get(orthanc_study_id, "")}}


class FakeRecords:
    """The RIS: who signed the report on each accession number."""

    def __init__(self, signers: dict[str, str], delay: float = 0.0, error: Exception | None = None):
        self.signers, self.delay, self.error = signers, delay, error
        self.asked: list[str] = []

    async def signer(self, accession: str, proof: Proof):
        self.asked.append(accession)
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        who = self.signers.get(accession)
        return (who, f"order-{accession}") if who else None

    async def order_patient(self, order_uuid: str, proof: Proof):
        return {"order-A1": "100-1 - Ana <b>Lima</b>", "order-A2": "100-2 - Ben Okoro"}.get(order_uuid)

    async def order_label(self, order_uuid: str, proof: Proof):
        return "CHEST XRAY", order_uuid.removeprefix("order-")


class FakeIdentity:
    def __init__(self, provider_uuid: str | None = ME):
        self.provider_uuid = provider_uuid

    async def whoami_session(self, jsessionid: str):
        return Caller("Dr Me (5b2c7a90-0000-4000-8000-000000000001)", self.provider_uuid) \
            if jsessionid == "sess-live" else None


class EmptyLedger:
    async def search_ack_tasks_for_owner(self, owner_ref: str, *, count: int = 100) -> list:
        return []


@pytest.fixture()
def store(tmp_path):
    s = PriorityStore(str(tmp_path / "worklist.sqlite"))
    yield s
    s.close()


def _step(store: PriorityStore, n: int, step: str = "HELD", at: str = SINCE) -> None:
    store.put_step_state(f"1.2.{n}", f"wf_study{n}", step, ["laterality-consistency"], None, at, at)


def _ask(held: HeldReports, provider: str = ME):
    return asyncio.run(held.signed_by(provider, PROOF))


# --- rule 1: the radiologist who signed, and nobody else --------------------------------------

def test_each_radiologist_finds_only_the_reports_they_signed_longest_on_hold_first(store):
    _step(store, 1, at=LATER)
    _step(store, 2)
    _step(store, 3)
    held = HeldReports(store, FakeOrthanc({"study1": "A1", "study2": "A2", "study3": "A3"}),
                       FakeRecords({"A1": ME, "A2": ME, "A3": OTHER}))
    assert [(h.workflow_id, h.since, h.order_uuid) for h in _ask(held)] == [
        ("wf_study2", SINCE, "order-A2"), ("wf_study1", LATER, "order-A1")]
    assert [h.workflow_id for h in _ask(held, OTHER)] == ["wf_study3"]
    assert _ask(held, "prov-third") == []


@pytest.mark.parametrize("step", ["AI_DRAFT_READY", "SIGNED", "AWAITING_ACK"])
def test_a_study_that_is_not_on_hold_is_not_listed_and_costs_no_read(store, step):
    _step(store, 1, step)
    orthanc, records = FakeOrthanc({"study1": "A1"}), FakeRecords({"A1": ME})
    assert _ask(HeldReports(store, orthanc, records)) == []
    assert orthanc.asked == [] and records.asked == []


def test_when_the_hold_ends_it_is_gone_at_once(store):
    _step(store, 1)
    held = HeldReports(store, FakeOrthanc({"study1": "A1"}), FakeRecords({"A1": ME}))
    assert len(_ask(held)) == 1
    _step(store, 1, "AWAITING_ACK", LATER)
    assert _ask(held) == []
    assert not held._signers and not held._accessions and not held._nothing_until


# --- what is asked, and how often -------------------------------------------------------------

def test_who_signed_is_asked_once_for_everybody(store):
    _step(store, 1)
    orthanc, records = FakeOrthanc({"study1": "A1"}), FakeRecords({"A1": ME})
    held = HeldReports(store, orthanc, records)
    for provider in (OTHER, ME, ME, OTHER):
        _ask(held, provider)
    assert orthanc.asked == ["study1"] and records.asked == ["A1"]


def test_a_hold_that_starts_again_is_asked_again(store):
    _step(store, 1)
    records = FakeRecords({"A1": OTHER})
    held = HeldReports(store, FakeOrthanc({"study1": "A1"}), records)
    assert _ask(held) == []
    records.signers["A1"] = ME          # the corrected report has another signer
    _step(store, 1, at=LATER)
    assert [h.since for h in _ask(held)] == [LATER]


def test_nothing_found_is_kept_for_that_caller_only_and_asked_again_later(store, monkeypatch):
    """A caller who may not read reports gets nothing for a hold that is somebody's. That answer must
    not hide it from the radiologist who signed, and must not be asked for on every page."""
    _step(store, 1)
    records = FakeRecords({})
    held = HeldReports(store, FakeOrthanc({"study1": "A1"}), records)
    assert _ask(held, "prov-clerk") == [] and _ask(held, "prov-clerk") == []
    assert records.asked == ["A1"]
    records.signers["A1"] = ME
    assert len(_ask(held)) == 1
    held._signers.clear()
    clock = held_reports.time.monotonic() + held_reports.NOTHING_SECONDS + 1
    monkeypatch.setattr(held_reports.time, "monotonic", lambda: clock)
    _ask(held, "prov-clerk")
    assert records.asked == ["A1", "A1", "A1"]


def test_a_blank_accession_number_never_reaches_the_ris(store):
    """The RIS order search answers a blank number with every order it has."""
    _step(store, 1)
    records = FakeRecords({"": ME})
    assert _ask(HeldReports(store, FakeOrthanc({"study1": "  "}), records)) == []
    assert records.asked == []


def test_a_study_orthanc_no_longer_has_is_an_answer(store):
    _step(store, 1)
    gone = httpx.HTTPStatusError("404", request=httpx.Request("GET", "http://orthanc.invalid"),
                                 response=httpx.Response(404))
    assert _ask(HeldReports(store, FakeOrthanc({}, error=gone), FakeRecords({}))) == []


# --- rules 2 and 3: "could not look" is not "none", and nothing waits for it ------------------

@pytest.mark.parametrize("orthanc_error, ris_error", [
    (httpx.ConnectError("refused"), None), (None, httpx.ConnectError("refused"))],
    ids=["orthanc down", "ris down"])
def test_no_answer_is_none_and_is_asked_again(store, orthanc_error, ris_error):
    _step(store, 1)
    orthanc = FakeOrthanc({"study1": "A1"}, error=orthanc_error)
    records = FakeRecords({"A1": ME}, error=ris_error)
    held = HeldReports(store, orthanc, records)
    assert _ask(held) is None
    orthanc.error = records.error = None
    assert len(_ask(held)) == 1


def test_what_was_found_is_shown_even_when_another_hold_could_not_be_checked(store):
    _step(store, 1)
    held = HeldReports(store, FakeOrthanc({"study1": "A1", "study2": "A2"}),
                       FakeRecords({"A1": ME, "A2": OTHER}))
    assert len(_ask(held)) == 1
    _step(store, 2)
    held._records.error = httpx.ConnectError("refused")
    assert len(_ask(held)) == 1                     # mine is known
    assert _ask(held, OTHER) is None                # theirs is not


def test_a_slow_ris_ends_at_the_limit_and_the_next_request_goes_on_from_there(store):
    for n in range(1, 10):
        _step(store, n)
    records = FakeRecords({f"A{n}": ME for n in range(1, 10)}, delay=0.05)
    held = HeldReports(store, FakeOrthanc({f"study{n}": f"A{n}" for n in range(1, 10)}), records,
                       check_seconds=0.08)          # time for the first six reads only
    assert len(_ask(held)) == 6
    assert len(_ask(held)) == 9
    assert _ask(HeldReports(store, held._orthanc, FakeRecords({"A1": ME}, delay=5),
                            check_seconds=0.02)) is None


def test_a_broken_store_costs_the_held_reports_only():
    class Broken:
        def all_step_states(self):
            raise RuntimeError("disk")
    assert _ask(HeldReports(Broken(), FakeOrthanc({}), FakeRecords({}))) is None


# --- the inbox: the count and the list --------------------------------------------------------

@pytest.fixture()
def rig(store, monkeypatch):
    def build(orthanc: FakeOrthanc, records: FakeRecords, provider: str | None = ME) -> TestClient:
        monkeypatch.delenv("CRITCOM_ACK_HMAC_SECRET", raising=False)
        client = TestClient(create_app(orthanc=orthanc, store=store, assignment=object(),
                                       ledger=EmptyLedger(), identity=FakeIdentity(provider),
                                       records=records))
        client.cookies.set("JSESSIONID", "sess-live")
        return client
    return build


def test_the_summary_counts_the_callers_own_holds(rig, store):
    _step(store, 1)
    _step(store, 2)
    client = rig(FakeOrthanc({"study1": "A1", "study2": "A2"}), FakeRecords({"A1": ME, "A2": OTHER}))
    assert client.get("/inbox/summary").json() == {"unacknowledged": 0, "escalated": 0, "held": 1}


def test_the_summary_says_null_when_it_could_not_look(rig, store):
    _step(store, 1)
    client = rig(FakeOrthanc({"study1": "A1"}), FakeRecords({}, error=httpx.ConnectError("refused")))
    assert client.get("/inbox/summary").json() == {"unacknowledged": 0, "escalated": 0, "held": None}


def test_without_a_provider_record_nothing_is_looked_up(rig, store):
    _step(store, 1)
    orthanc = FakeOrthanc({"study1": "A1"})
    client = rig(orthanc, FakeRecords({"A1": ME}), provider=None)
    assert client.get("/inbox/summary").json()["held"] == 0 and orthanc.asked == []


def test_the_page_lists_them_above_the_critical_results_and_opens_the_study_page(rig, store):
    _step(store, 1)
    _step(store, 2)
    client = rig(FakeOrthanc({"study1": "A1", "study2": "A2"}), FakeRecords({"A1": ME, "A2": OTHER}))
    page = client.get("/inbox").text
    assert "<h1 style=\"font-size:1.3em\">Waiting for you</h1>" in page
    assert "1 report you signed is on hold." in page
    assert page.index("Signed reports on hold") < page.index("My critical results")
    rows = re.findall(r"<tr><td>.*?</tr>", page, re.S)
    assert len(rows) == 1 and "CHEST XRAY / accession A1" in rows[0]
    assert "<a href=\"study/wf_study1\">Open</a>" in rows[0]
    assert "Ana &lt;b&gt;Lima&lt;/b&gt;" in rows[0] and "Ben" not in page
    assert "<time datetime=\"2026-12-26T08:00:00+00:00\">" in rows[0]


def test_two_holds_read_as_two(rig, store):
    _step(store, 1)
    _step(store, 2)
    client = rig(FakeOrthanc({"study1": "A1", "study2": "A2"}), FakeRecords({"A1": ME, "A2": ME}))
    assert "2 reports you signed are on hold." in client.get("/inbox").text


def test_with_nothing_on_hold_the_page_reads_as_before(rig):
    page = rig(FakeOrthanc({}), FakeRecords({})).get("/inbox").text
    assert "<h1 style=\"font-size:1.3em\">My critical results</h1>" in page
    assert "on hold" not in page and "Nothing is waiting for your acknowledgement." in page


def test_the_page_says_when_it_could_not_look(rig, store):
    _step(store, 1)
    page = rig(FakeOrthanc({"study1": "A1"}),
               FakeRecords({}, error=httpx.ConnectError("refused"))).get("/inbox").text
    assert "could not be checked just now" in page and "Nothing is waiting" in page


# --- the real reader, against a RIS that answers ------------------------------------------------

_ORDER, _REPORT = "0a11", "0b22"


def _ris(monkeypatch, orders: list | int, report: dict | int = 200) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        answer = {"results": orders} if isinstance(orders, list) else orders
        if "/radiologyreport/" in request.url.path:
            answer = report
        return httpx.Response(answer) if isinstance(answer, int) else httpx.Response(200, json=answer)

    real = httpx.AsyncClient
    monkeypatch.setattr("inbox.httpx.AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return seen


def _signer(accession: str = "ACC-1"):
    reader = RecordReader(base_url="http://openmrs.invalid/ws/rest/v1")
    return asyncio.run(reader.signer(accession, PROOF))


def _order(status: str = "COMPLETED", accession: str = "ACC-1") -> dict:
    return {"uuid": _ORDER, "accessionNumber": accession,
            "report": {"uuid": _REPORT, "status": status}}


_SIGNED = {"principalResultsInterpreter": {"uuid": ME}}


def test_the_signer_is_the_signed_reports_interpreter_read_with_the_callers_session(monkeypatch):
    seen = _ris(monkeypatch, [_order()], _SIGNED)
    assert _signer() == (ME, _ORDER)
    assert [r.url.path for r in seen] == ["/ws/rest/v1/radiologyorder",
                                          f"/ws/rest/v1/radiologyreport/{_REPORT}"]
    assert seen[0].url.params["accessionNumber"] == "ACC-1"
    assert all(r.headers["cookie"] == "JSESSIONID=sess-live" for r in seen)


@pytest.mark.parametrize("orders, report", [
    ([], _SIGNED), ([{"uuid": _ORDER, "accessionNumber": "ACC-1", "report": None}], _SIGNED),
    ([_order("DRAFT")], _SIGNED), ([_order(accession="ACC-2")], _SIGNED),
    ([_order()], {"principalResultsInterpreter": None}), ([_order()], 403), (403, _SIGNED),
], ids=["no order", "no report the caller may read", "still a draft", "another order", "no interpreter",
        "report refused", "orders refused"])
def test_the_ris_answering_that_there_is_no_signed_report_is_none(monkeypatch, orders, report):
    _ris(monkeypatch, orders, report)
    assert _signer() is None


@pytest.mark.parametrize("orders, report", [(401, _SIGNED), (500, _SIGNED), ([_order()], 503)])
def test_the_ris_not_answering_raises(monkeypatch, orders, report):
    _ris(monkeypatch, orders, report)
    with pytest.raises(httpx.HTTPStatusError):
        _signer()
