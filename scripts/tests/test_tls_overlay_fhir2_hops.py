"""#189: under the TLS overlay, every long-running service that calls fhir2 does so over https.

`docker-compose.tls.yml` moved the fhir2 hop of the services that existed when it was written.
Two agents that read fhir2 came later, and so did the two RIS bridges. Nothing said the overlay
had to follow, so on the hosted stack they kept the base file's plain http and its waiver.

These checks read both compose files, so the next service that talks to fhir2 fails here until
the overlay moves it or this file says why it stays.

They also pin how the services trust Caddy's internal CA: one bundle that holds the public roots
as well, never Caddy's root alone, and never a mount of Caddy's own data volume, which holds the
private keys.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE = REPO_ROOT / "docker-compose.yml"
OVERLAY = REPO_ROOT / "docker-compose.tls.yml"
DOC = REPO_ROOT / "docs" / "hosted-tls-overlay.md"
RUNBOOK = REPO_ROOT / "docs" / "showcase-runbook.md"

HTTPS_ROUTE = "https://caddy/openmrs/ws/fhir2/R4"
BUNDLE = "/tls-trust/ca-bundle.crt"
TRUST_MOUNT = "tls-trust:/tls-trust:ro"

# Base services that name fhir2 and stay on plain http under the overlay, each with its reason.
STAYS_ON_HTTP = {
    "referring-role-bootstrap": "a one-shot at stack start; depending on caddy would let a "
                                "`compose run` on it recreate caddy",
}

WAIVERS = ("FHIR2_ALLOW_INSECURE_READ", "FHIR2_ALLOW_INSECURE_WRITE")


class _ComposeLoader(yaml.SafeLoader):
    """Reads compose files, taking `!override` / `!reset` values as plain YAML."""


def _plain(loader, _suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor("!", _plain)


def _services(path: Path) -> dict:
    return yaml.load(path.read_text(), Loader=_ComposeLoader)["services"]


def _env(service: dict) -> dict:
    env = service.get("environment") or {}
    assert isinstance(env, dict), "these files write environment as a mapping"
    return env


def _fhir2_callers() -> list[str]:
    """Every base service whose environment names fhir2: an address, an account or a waiver."""
    return sorted(name for name, service in _services(BASE).items()
                  if any(key.startswith("FHIR2_BASIC_") or key == "FHIR2_BASE_URL" or key in WAIVERS
                         for key in _env(service)))


MOVED = [name for name in _fhir2_callers() if name not in STAYS_ON_HTTP]


def test_the_base_file_still_has_the_callers_this_was_written_for():
    """If this list changes, a service was added or removed: look at the overlay with it."""
    assert _fhir2_callers() == sorted([
        "communications", "ehr-assistant", "impression-generation", "orchestrator",
        "referring-role-bootstrap", "report-verification", "ris-presign-bridge",
        "ris-sign-bridge"])
    assert set(STAYS_ON_HTTP) <= set(_fhir2_callers())


@pytest.mark.parametrize("name", MOVED)
def test_the_overlay_puts_the_fhir2_hop_on_https(name):
    assert _env(_services(OVERLAY).get(name) or {}).get("FHIR2_BASE_URL") == HTTPS_ROUTE


@pytest.mark.parametrize("name", MOVED)
def test_a_waiver_the_base_file_grants_is_withdrawn(name):
    """An empty string is "off" for both guards. A waiver left at "1" would keep plain http
    allowed on a hop that no longer needs it."""
    base, overlay = _env(_services(BASE)[name]), _env(_services(OVERLAY)[name])
    for waiver in WAIVERS:
        if waiver in base:
            assert overlay.get(waiver) == "", f"{name} keeps {waiver} from the base file"


@pytest.mark.parametrize("name", MOVED)
def test_the_service_trusts_the_bundle_and_never_caddys_root_alone(name):
    service = _services(OVERLAY)[name]
    assert _env(service).get("SSL_CERT_FILE") == BUNDLE
    assert TRUST_MOUNT in service.get("volumes", [])
    assert service["depends_on"]["ca-bundle"] == {"condition": "service_completed_successfully"}


def test_only_caddy_and_the_one_shot_mount_caddys_data_volume():
    """That volume holds the private keys of the internal CA and of the public certificate."""
    mounts = {name: [v for v in service.get("volumes", []) if str(v).startswith("caddy-data:")]
              for name, service in _services(OVERLAY).items()}
    assert {name: v for name, v in mounts.items() if v} == {
        "caddy": ["caddy-data:/data"],
        "ca-bundle": ["caddy-data:/caddy-data:ro"],
    }


def test_the_one_shot_runs_the_script_from_the_bridge_image_and_depends_on_nothing():
    one_shot = _services(OVERLAY)["ca-bundle"]
    bridge = _services(BASE)["ris-sign-bridge"]

    assert one_shot["image"] == bridge["image"] and one_shot["build"] == bridge["build"]
    script = one_shot["command"].split()[-1]
    assert (REPO_ROOT / bridge["build"]["context"] / script).is_file()
    assert "tls-trust:/tls-trust" in one_shot["volumes"]
    assert one_shot["restart"] == "no"
    # `compose run` on a one-shot recreates what it depends on, and caddy depends on openmrs.
    assert "depends_on" not in one_shot


def test_the_volume_the_bundle_lives_in_is_declared():
    assert "tls-trust" in yaml.load(OVERLAY.read_text(), Loader=_ComposeLoader)["volumes"]


def test_the_overlay_page_names_every_service_on_the_https_route():
    section = DOC.read_text().split("## How the services ride https in-cluster", 1)[1]
    section = section.split("\n## ", 1)[0]
    for name in MOVED:
        assert f"`{name}`" in section, f"{name} is on https and the page does not say so"
    for name in STAYS_ON_HTTP:
        assert f"`{name}`" in section, f"{name} stays on plain http and the page does not say so"


def test_the_run_book_names_every_service_on_the_https_route():
    """#189's last criterion. The deploy step is where an operator meets the trust bundle, so it
    is the passage that has to say which services ride on it."""
    step = RUNBOOK.read_text().split("run the trust bundle's one-shot", 1)[1]
    step = step.split("```bash", 1)[0]
    for name in MOVED:
        assert f"`{name}`" in step, f"{name} is on https and run-book 6a does not name it"
