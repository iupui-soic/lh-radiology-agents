"""Exercise the audit without Orthanc, a network connection or an installed HTTP client."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# The same way as the other tests of this folder, so that a plain `pytest scripts/tests` finds it too.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import audit_registry_selection as audit  # noqa: E402


@pytest.mark.parametrize("modality", ["NM", "PT", "XA"])
def test_generic_only(modality):
    row, = audit.audit([{"modality": modality, "studyDescription": "Routine"}])
    assert row["generalOnly"] and not row["selectsNothing"]


def test_new_registry_fallback_is_picked_up(monkeypatch):
    monkeypatch.setitem(audit._REGISTRY, "ZZ", {"*": ["new-screen"]})
    rows = audit.audit([{"modality": m, "studyDescription": "CT head"} for m in ("ZZ", "ZZ,CT", "XX")])
    assert [r["modality"] for r in rows if r["generalOnly"]] == ["ZZ"]
    assert [r["modality"] for r in rows if r["selectsNothing"]] == ["XX"]


def test_csv_and_orthanc_print_the_same_table(monkeypatch, tmp_path, capsys):
    path = tmp_path / "names.csv"
    path.write_text('modality,exam_name,extra\nNM,"Scan, routine",x\nNM,"Scan, routine",y\nCT,Head,z\n',
                    encoding="utf-8-sig")
    client = MagicMock()
    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(Client=client))
    monkeypatch.setenv("ORTHANC_BASE_URL", "http://unused.invalid")
    target = tmp_path / "rows.json"
    assert audit.main(["--names", str(path), "--json", str(target)]) == 0
    client.assert_not_called()
    csv_table = capsys.readouterr().out
    assert "generic-nm-screen  <-- generic only" in csv_table
    assert "2/3 studies get only" in csv_table
    csv_rows = json.loads(target.read_text())

    get = client.return_value.__enter__.return_value.get
    get.return_value.json.return_value = [
        {"RequestedTags": {"ModalitiesInStudy": mod}, "MainDicomTags": {"StudyDescription": desc}}
        for mod, desc in [("CT", "Head"), ("NM", "Scan, routine"), ("NM", "Scan, routine")]
    ]
    assert audit.main(["--url", "http://test.invalid/", "--timeout", "7", "--json", str(target)]) == 0
    client.assert_called_once_with(timeout=7)
    get.assert_called_once_with("http://test.invalid/studies", params={"expand": True, "requestedTags": "ModalitiesInStudy"})
    get.return_value.raise_for_status.assert_called_once_with()
    assert capsys.readouterr().out == csv_table
    assert json.loads(target.read_text()) == csv_rows


def test_sample_without_httpx(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "httpx", None)
    sample = Path(audit.__file__).parent / "decisions" / "sample_exam_names.csv"
    assert audit.main(["--names", str(sample)]) == 0
    assert "distinct study names" in capsys.readouterr().out


def test_bad_csv_and_conflicting_sources(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "httpx", None)
    path = tmp_path / "bad.csv"
    path.write_text("modality,description\nNM,Scan\n")
    assert "modality and exam_name" in audit.main(["--names", str(path)])
    with pytest.raises(SystemExit) as exc:
        audit.main(["--names", str(path), "--url", "http://unused.invalid"])
    assert exc.value.code == 2
