"""A study that arrived without its order: the RIS was down, or the order was entered after the images.

Such a study is indexed by its accession number alone, while a signed report names only its order. So
until the order is found, the report matches no study and the study waits for a sign-off that has
already happened. Two things find it: the workflow asks the RIS again (find_order_activity; the
workflow side is in test_late_order_workflow.py), and the poller asks which accession number a
report's order has.
"""
from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("temporalio", reason="orchestrator deps not installed")
from temporalio.testing import ActivityEnvironment  # noqa: E402

from orchestrator import activities, ingress  # noqa: E402
from orchestrator.ingress_store import IngressStore  # noqa: E402

FOUND = {"fhirPatientId": "Patient/p1", "fhirServiceRequestId": "ServiceRequest/o1",
         "priority": "stat", "reasonCode": ["J95.811"], "somethingNew": "not in the contract"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    """The store the ingress and the worker's activities share, on disk as in the container."""
    monkeypatch.setenv("INGRESS_STORE_PATH", str(tmp_path / "ingress.db"))
    monkeypatch.setattr(ingress, "_STORE", IngressStore(str(tmp_path / "ingress.db")))
    yield ingress._STORE
    ingress._STORE.close()


class _Ris:
    """The RIS as the REST client sees it. `down` makes every question raise."""

    def __init__(self, found=None, accessions=None, down=None):
        self.found, self.accessions, self.down, self.asked = found, accessions or {}, down, []

    def _ask(self, what):
        self.asked.append(what)
        if self.down:
            raise self.down

    async def resolve_radiology_order_by_accession(self, accession):
        self._ask(accession)
        return self.found

    async def accession_of_order(self, order_uuid):
        self._ask(order_uuid)
        return self.accessions.get(order_uuid)


def _find(monkeypatch, ris, workflow_id="wf_1", accession="ACC-1"):
    monkeypatch.setattr(activities, "OpenmrsRestClient", lambda: ris)
    return asyncio.run(ActivityEnvironment().run(
        activities.find_order_activity, workflow_id, accession))


# --- the workflow's side: find_order_activity --------------------------------------------------

def test_the_order_found_later_is_what_arrival_would_have_given(monkeypatch, store):
    store.put_index("ACC-1", "wf_1")
    assert _find(monkeypatch, _Ris(FOUND)) == {
        "patient": {"fhirPatientId": "Patient/p1"},
        "order": {"fhirServiceRequestId": "ServiceRequest/o1", "priority": "stat",
                  "reasonCode": ["J95.811"]},
    }
    # ...and the signed report, which names only its order, now finds the study.
    assert ingress._workflow_id_for_report({"serviceRequestRef": "ServiceRequest/o1"}) == "wf_1"
    assert store.workflows_without_order() == set()


def test_a_ris_that_does_not_answer_raises_so_that_temporal_asks_again(monkeypatch, store):
    store.put_index("ACC-1", "wf_1")
    with pytest.raises(ConnectionError):
        _find(monkeypatch, _Ris(down=ConnectionError("the RIS is down")))
    assert store.workflows_without_order() == {"wf_1"}


def test_an_order_the_ris_does_not_have_is_an_answer(monkeypatch, store):
    store.put_index("ACC-1", "wf_1")
    assert _find(monkeypatch, _Ris(found=None)) is None
    assert store.workflows_without_order() == {"wf_1"}


def test_a_later_study_with_the_same_accession_number_keeps_the_report(monkeypatch, store):
    """At arrival the later of two such studies gets the join keys. Finding the order of the earlier
    one afterwards must not take them back. The earlier one still learns its patient and order."""
    store.put_index("ACC-1", "wf_1")
    store.put_index("ACC-1", "wf_later")
    store.put_index("ServiceRequest/o1", "wf_later")
    assert _find(monkeypatch, _Ris(FOUND))["patient"] == {"fhirPatientId": "Patient/p1"}
    assert ingress._workflow_id_for_report({"serviceRequestRef": "ServiceRequest/o1"}) == "wf_later"


# --- the poller's side: a signed report that names an order no study is indexed under ----------

class _Client:
    def __init__(self):
        self.signals = []

    def get_workflow_handle(self, workflow_id):
        signals = self.signals

        class _Handle:
            async def signal(self, signal, report):
                signals.append((workflow_id, signal.__name__, report["diagnosticReportId"]))

        return _Handle()


def _report(order="o1", report_id="DiagnosticReport/r1", status="final", at="2026-01-02T10:00:00Z"):
    return {"diagnosticReportId": report_id, "status": status, "accessionNumber": None,
            "serviceRequestRef": f"ServiceRequest/{order}", "lastUpdatedCursor": at}


def _poll(monkeypatch, ris, *reports):
    monkeypatch.setattr(ingress, "_OPENMRS_REST", ris)
    client = _Client()
    _signalled, failed = asyncio.run(ingress._process_batch(client, list(reports), set()))
    return client.signals, failed


def test_a_signed_report_finds_the_study_that_arrived_without_its_order(monkeypatch, store):
    store.put_index("ACC-1", "wf_1")
    ris = _Ris(accessions={"o1": "ACC-1"})
    assert _poll(monkeypatch, ris, _report()) == (
        [("wf_1", "report_finalized", "DiagnosticReport/r1")], [])
    # The order is indexed now, so an addendum on it finds the study without a second question.
    signals, _ = _poll(monkeypatch, ris, _report(status="amended", at="2026-01-02T11:00:00Z"))
    assert signals == [("wf_1", "report_addended", "DiagnosticReport/r1")]
    assert ris.asked == ["o1"]


def test_a_report_whose_order_cannot_be_looked_up_is_kept_for_the_next_poll(monkeypatch, store):
    """Could not look is not "not ours". Before, the cursor went past such a report for good."""
    store.put_index("ACC-1", "wf_1")
    report = _report()
    signals, failed = _poll(monkeypatch, _Ris(down=ConnectionError("the RIS is down")), report)
    assert (signals, failed) == ([], [report])
    cursor, _ = ingress._advance_cursor("2026-01-02T09:00:00Z", "2026-01-02T12:00:00Z", [report],
                                        set(), failed)
    assert cursor == report["lastUpdatedCursor"]  # the inclusive window returns it again

    signals, failed = _poll(monkeypatch, _Ris(accessions={"o1": "ACC-1"}), report)
    assert signals == [("wf_1", "report_finalized", "DiagnosticReport/r1")] and failed == []


def test_the_ris_is_not_asked_while_every_study_has_its_order(monkeypatch, store):
    """Reports on orders this pipeline never saw are routine, and must stay free."""
    store.put_index("ACC-1", "wf_1")
    store.put_index("ServiceRequest/o1", "wf_1")
    ris = _Ris(down=AssertionError("asked"))
    assert _poll(monkeypatch, ris, _report(order="someone-elses")) == ([], [])
    assert ris.asked == []


@pytest.mark.parametrize("accession", ["ACC-1", "ACC-unknown", None])
def test_a_report_of_no_waiting_study_is_dropped_as_before(monkeypatch, store, accession):
    """ACC-1 belongs to a study that has its order already. An accession number can be reused, so a
    report on another order with the same number is not that study's report."""
    store.put_index("ACC-1", "wf_1")
    store.put_index("ServiceRequest/o1", "wf_1")
    store.put_index("ACC-2", "wf_2")  # waiting without its order, so the RIS is asked
    ris = _Ris(accessions={"o9": accession})
    assert _poll(monkeypatch, ris, _report(order="o9")) == ([], [])
    assert ris.asked == ["o9"]
    assert store.workflows_without_order() == {"wf_2"}
