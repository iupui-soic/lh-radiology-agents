"""Guard: the order page's "Open images" link and the note under it (#162).

The radiology module (o3, #162's change) links "Open images" to `radiology.imagesViewerUrl`, with
the study and the accession filled in, and shows `radiology.imagesViewerNote` under the link. The
referrer bootstrap sets both for this stack: the reading viewer's address, and, while the front
door asks for the shared viewer login, a note saying the viewer asks for its own sign-in.

Lives in `ris-poller-tests` next to test_notification_overview_gp.py for the same reason: a guard
CI never runs is not a guard.
"""
from __future__ import annotations

import importlib.util
import re
import sys
import types
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
BOOTSTRAP_PATH = REPO_ROOT / "docker" / "openmrs" / "bootstrap_referring_role.py"
MODE_PATH = REPO_ROOT / "integrations" / "ohif-extension" / "mode" / "index.js"
EVENT_CLIENT_PATH = REPO_ROOT / "integrations" / "ohif-extension" / "src" / "api" / "eventClient.ts"
COMPOSE_PATH = REPO_ROOT / "docker-compose.yml"
TLS_OVERLAY_PATH = REPO_ROOT / "docker-compose.tls.yml"

URL_GP = "radiology.imagesViewerUrl"
NOTE_GP = "radiology.imagesViewerNote"


def _load_bootstrap_module():
    """Import the bootstrap by path, stubbing pymysql (not installed in this test env; the
    script installs it at container start)."""
    if "pymysql" not in sys.modules:
        stub = types.ModuleType("pymysql")
        stub.Error = Exception
        stub.connections = types.SimpleNamespace(Connection=object)
        sys.modules["pymysql"] = stub
    spec = importlib.util.spec_from_file_location("bootstrap_referring_role", BOOTSTRAP_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load_bootstrap_module()


class FakeDb:
    """`global_property` as a dict. A setting missing from the dict is not registered."""

    def __init__(self, **settings):
        self.settings = dict(settings)
        self.updates: list[tuple] = []
        self.commits = 0
        self.closed = False

    def cursor(self):
        db = self

        class _Cursor:
            _next = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=()):
                if sql == "SELECT property_value FROM global_property WHERE property = %s":
                    (name,) = params
                    self._next = (db.settings[name],) if name in db.settings else None
                elif sql == "UPDATE global_property SET property_value = %s WHERE property = %s":
                    value, name = params
                    assert name in db.settings, "wrote a setting that is not registered"
                    db.settings[name] = value
                    db.updates.append((name, value))
                    self._next = None
                else:
                    raise AssertionError(f"unexpected SQL: {sql}")

            def fetchone(self):
                return self._next

        return _Cursor()

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def _module_settings(url="", note=""):
    return {URL_GP: url, NOTE_GP: note}


def test_a_fresh_module_gets_the_reading_viewer_address():
    db = FakeDb(**_module_settings())
    done = mod.configure_images_viewer(db, shared_login=False)
    assert db.settings[URL_GP] == mod.IMAGES_VIEWER_URL
    assert db.updates == [(URL_GP, mod.IMAGES_VIEWER_URL)]
    assert done == {"url": "set", "note": "kept"}
    assert db.commits == 1


def test_an_operators_address_is_never_overwritten():
    theirs = "https://pacs.example.org/viewer?uid={studyInstanceUid}"
    db = FakeDb(**_module_settings(url=theirs))
    assert mod.configure_images_viewer(db, shared_login=True)["url"] == "kept"
    assert db.settings[URL_GP] == theirs


def test_an_o3_image_without_the_settings_is_skipped_not_failed():
    """The pinned o3 image predates #162: neither setting exists, and nothing is written."""
    db = FakeDb()
    assert mod.configure_images_viewer(db, shared_login=True) == {
        "url": "not registered", "note": "not registered"}
    assert db.updates == []


def test_behind_the_shared_login_the_note_is_written():
    db = FakeDb(**_module_settings(url=mod.IMAGES_VIEWER_URL))
    assert mod.configure_images_viewer(db, shared_login=True) == {"url": "kept", "note": "set"}
    assert db.settings[NOTE_GP] == mod.SHARED_LOGIN_NOTE


def test_without_the_shared_login_our_note_comes_off():
    """The day the front door stops asking for the shared login (#163), the note goes."""
    db = FakeDb(**_module_settings(url=mod.IMAGES_VIEWER_URL, note=mod.SHARED_LOGIN_NOTE))
    assert mod.configure_images_viewer(db, shared_login=False)["note"] == "removed"
    assert db.settings[NOTE_GP] == ""


def test_an_operators_own_note_stays_either_way():
    theirs = "Viewer sign-in: ask the radiology desk."
    for shared_login in (True, False):
        db = FakeDb(**_module_settings(note=theirs))
        assert mod.configure_images_viewer(db, shared_login=shared_login)["note"] == "kept"
        assert db.settings[NOTE_GP] == theirs


def test_a_change_says_when_the_order_page_will_show_it(caplog):
    """The write goes past OpenMRS's settings cache, so the operator is told it shows once the
    cached copy lapses or after a restart, and only when something changed."""
    db = FakeDb(**_module_settings())
    with caplog.at_level("INFO", logger="bootstrap_referring_role"):
        mod.configure_images_viewer(db, shared_login=True)
    assert "OpenMRS caches settings" in caplog.text
    assert f"{mod.SETTING_CACHE_IDLE_SECONDS} s" in caplog.text
    caplog.clear()
    with caplog.at_level("INFO", logger="bootstrap_referring_role"):
        mod.configure_images_viewer(db, shared_login=True)
    assert "OpenMRS caches settings" not in caplog.text


def test_it_is_idempotent():
    """Runs on every `up`; the second run has nothing left to write."""
    db = FakeDb(**_module_settings())
    mod.configure_images_viewer(db, shared_login=True)
    first = list(db.updates)
    mod.configure_images_viewer(db, shared_login=True)
    assert db.updates == first


def test_the_address_is_the_one_the_module_and_the_viewer_expect():
    """The module fills in exactly these two names; a typo leaves a literal brace in the link.
    The path and the query names are the OHIF extension's own reading-viewer link."""
    url = mod.IMAGES_VIEWER_URL
    assert set(re.findall(r"\{(\w+)\}", url)) == {"studyInstanceUid", "accessionNumber"}
    path, _, query = url.partition("?")
    route = re.search(r"mode\.routeName = '(\w+)'", MODE_PATH.read_text())
    assert route and path == "/" + route.group(1)
    names = [pair.split("=")[0] for pair in query.split("&")]
    assert names == ["StudyInstanceUIDs", "accession"]
    viewer_link = EVENT_CLIENT_PATH.read_text()
    assert "new URLSearchParams({ StudyInstanceUIDs: studyInstanceUID })" in viewer_link
    assert "params.set('accession', accessionNumber)" in viewer_link
    assert "return `/read?${params.toString()}`" in viewer_link


class _ComposeLoader(yaml.SafeLoader):
    """Reads compose files, taking `!override` / `!reset` values as plain YAML."""


def _plain(loader, _suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _plain)


def _bootstrap_env(path):
    services = yaml.load(path.read_text(), Loader=_ComposeLoader)["services"]
    return (services.get("referring-role-bootstrap") or {}).get("environment") or {}


def test_only_the_tls_overlay_turns_the_note_on():
    """The base stack serves the viewer with no login, so no note there. The overlay passes the
    bootstrap the front door's own VIEWER_SIGN_IN, which defaults to the shared proxy login."""
    assert "VIEWER_SIGN_IN" not in _bootstrap_env(COMPOSE_PATH)
    assert _bootstrap_env(TLS_OVERLAY_PATH).get("VIEWER_SIGN_IN") == "${VIEWER_SIGN_IN:-shared}"


def test_the_bootstrap_and_the_front_door_read_the_same_sign_in():
    """Caddy and the bootstrap take VIEWER_SIGN_IN with the same default, so the note follows
    the login the viewer really asks for, before and after a host opts into openmrs (#163)."""
    services = yaml.load(TLS_OVERLAY_PATH.read_text(), Loader=_ComposeLoader)["services"]
    caddy = services["caddy"]["environment"]["VIEWER_SIGN_IN"]
    assert caddy == _bootstrap_env(TLS_OVERLAY_PATH)["VIEWER_SIGN_IN"]


def test_viewer_sign_in_shared_is_what_turns_the_note_on(monkeypatch):
    assert mod.viewer_asks_for_shared_login("shared")
    assert mod.viewer_asks_for_shared_login(" Shared ")
    for other in ("openmrs", "", None):
        assert not mod.viewer_asks_for_shared_login(other)
    monkeypatch.setenv("VIEWER_SIGN_IN", "shared")
    assert mod._parse_args([]).viewer_sign_in == "shared"
    monkeypatch.delenv("VIEWER_SIGN_IN")
    assert mod._parse_args([]).viewer_sign_in == ""


def test_main_passes_the_front_doors_sign_in_to_the_bootstrap(monkeypatch):
    seen = {}
    monkeypatch.setattr(mod, "bootstrap", lambda **kwargs: seen.update(kwargs) or 0)
    monkeypatch.setattr(sys, "argv", ["bootstrap_referring_role.py"])
    monkeypatch.setenv("VIEWER_SIGN_IN", "shared")
    assert mod.main() == 0
    assert seen["shared_login"] is True
    monkeypatch.setenv("VIEWER_SIGN_IN", "openmrs")
    mod.main()
    assert seen["shared_login"] is False


def _bootstrap_with(monkeypatch, db, demo_referrers=False, viewer_error=False):
    monkeypatch.setattr(mod, "_connect_with_retry", lambda **kwargs: db)
    monkeypatch.setattr(mod, "grant_role_privileges",
                        lambda conn: {"granted": 0, "present": 1, "missing": 0})
    provisioned = []
    monkeypatch.setattr(mod, "provision_demo_referrers", lambda: provisioned.append(1) or True)
    if viewer_error:
        def failing(conn, shared_login):
            raise mod.pymysql.Error("lost connection")
        monkeypatch.setattr(mod, "configure_images_viewer", failing)
    code = mod.bootstrap(host="h", database="d", user="u", password="",
                         demo_referrers=demo_referrers, shared_login=True)
    return code, provisioned


def test_a_real_bootstrap_run_sets_both_and_closes_the_connection(monkeypatch):
    db = FakeDb(**_module_settings())
    code, _ = _bootstrap_with(monkeypatch, db)
    assert code == 0
    assert db.settings == {URL_GP: mod.IMAGES_VIEWER_URL, NOTE_GP: mod.SHARED_LOGIN_NOTE}
    assert db.closed


def test_a_failed_viewer_setting_fails_the_run_but_not_the_referrer_logins(monkeypatch):
    """Exit 4 so the run shows as failed; the demo logins are still provisioned, because without
    the address the link only falls back to the module's own viewer setting."""
    db = FakeDb(**_module_settings())
    code, provisioned = _bootstrap_with(monkeypatch, db, demo_referrers=True, viewer_error=True)
    assert code == 4
    assert provisioned == [1]
    assert db.closed
