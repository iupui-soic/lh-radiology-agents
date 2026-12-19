"""#209: no CI job asks Docker Hub for its image.

Docker Hub allows an address 100 free downloads in 6 hours and then refuses it. Before each job the
runner asks the registry whether its copy of the job's image is current, and a refused address is
refused that too, so every job fails in two seconds without running. That left main red on
2026-12-08 and 2026-12-12.

So every job image and service is named on a public copy of Docker Hub, through the
DOCKER_HUB_COPY variable in .gitlab-ci.yml. A short name such as `python:3.11-slim` means Docker
Hub. A new job that names its image that way would bring the problem back with nothing to say so,
and this check fails on it.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ci_names_every_library_test import load_ci  # noqa: E402  the CI file with its includes

REPO_ROOT = Path(__file__).resolve().parents[2]
_DOCKER_HUB = {"docker.io", "index.docker.io", "registry-1.docker.io", "registry.hub.docker.com"}
_VARIABLE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")


def _values(block) -> dict:
    """A `variables:` block as name to text. GitLab also takes {value: ..., description: ...}."""
    if not isinstance(block, dict):
        return {}
    return {name: str(value.get("value", "") if isinstance(value, dict) else value)
            for name, value in block.items()}


def images(ci: dict) -> list[tuple[str, str]]:
    """Every (where, image name) the CI file gives, with the variables the file sets filled in:
    the image and the services of each job, of each hidden template, of `default:` and of the top
    level."""
    shared = _values(ci.get("variables"))
    found = []
    blocks = [("the top level", ci)] + [(name, block) for name, block in ci.items()]
    for where, block in blocks:
        if not isinstance(block, dict):
            continue
        values = shared if block is ci else {**shared, **_values(block.get("variables"))}
        services = block.get("services")
        for entry in [block.get("image")] + (services if type(services) is list else []):
            name = entry.get("name") if isinstance(entry, dict) else entry
            if isinstance(name, str):
                found.append((where, _VARIABLE.sub(
                    lambda m: values.get(m.group(1) or m.group(2), m.group(0)), name)))
    return found


def asks_docker_hub(image: str) -> bool:
    """True when a pull of this name goes to Docker Hub. Docker reads the part before the first
    slash as a registry only when it has a dot or a port in it, or is localhost. Anything else is
    a Docker Hub name. A name that starts with a variable the CI file does not set (GitLab's own
    $CI_REGISTRY_IMAGE, say) cannot be judged from here and is let through."""
    first, slash, _ = image.partition("/")
    if "$" in first:
        return False
    names_a_registry = bool(slash) and ("." in first or ":" in first or first == "localhost")
    return not names_a_registry or first in _DOCKER_HUB


def test_no_job_image_or_service_comes_from_docker_hub():
    found = images(load_ci(REPO_ROOT))
    # The scan really read the file: job images, and the services of the two jobs that have one.
    assert len(found) >= 10, found
    offenders = sorted({f"{where}: {image}" for where, image in found if asks_docker_hub(image)})
    assert not offenders, (
        "These CI images come from Docker Hub, whose pull limit fails every job once the runner's "
        "address is over it (#209). Name each one on the public copy instead, for example "
        "$DOCKER_HUB_COPY/library/python:3.11-slim (an official image sits under library/):\n  "
        + "\n  ".join(offenders))


@pytest.mark.parametrize("image", [
    "python:3.11-slim",
    "hapiproject/hapi:v7.4.0",
    "docker:dind@sha256:e8faad5a8dc5279dff929afc5449f2791736912fff9f99351d742db2fad01b4c",
    "library/python:3.11-slim",
    "docker.io/library/python:3.11-slim",
    "registry-1.docker.io/hapiproject/hapi:v7.4.0",
])
def test_a_docker_hub_name_is_recognised(image):
    assert asks_docker_hub(image)


@pytest.mark.parametrize("image", [
    "mirror.gcr.io/library/python:3.11-slim",
    "mirror.gcr.io/library/docker:latest@sha256:e8faad5a8dc5279dff929afc5449f2791736912fff9f99",
    "registry.gitlab.com/security-products/semgrep:6",
    "localhost:5000/python:3.11-slim",
    "localhost/python:3.11-slim",
    "$CI_REGISTRY_IMAGE/orchestrator:main",
])
def test_a_name_on_another_registry_is_let_through(image):
    assert not asks_docker_hub(image)


def test_the_scan_finds_images_wherever_a_ci_file_can_name_them():
    ci = {
        "variables": {"DOCKER_HUB_COPY": "mirror.gcr.io", "PY": {"value": "python:3.11-slim"}},
        "image": "alpine:3",
        "services": ["redis:7"],
        "default": {"image": {"name": "${DOCKER_HUB_COPY}/library/node:20"}},
        ".template": {"image": "$DOCKER_HUB_COPY/library/docker:latest",
                      "services": [{"name": "$DOCKER_HUB_COPY/library/docker:dind", "alias": "docker"}]},
        "a-job": {"image": "$PY", "services": ["postgres:16", {"name": "hapiproject/hapi:v7.4.0"}]},
        "back-on-docker-hub": {"variables": {"DOCKER_HUB_COPY": "docker.io"},
                               "image": "$DOCKER_HUB_COPY/library/python:3.11-slim"},
        "no-image": {"script": ["true"]},
    }
    found = images(ci)
    assert sorted(found) == sorted([
        ("the top level", "alpine:3"),
        ("the top level", "redis:7"),
        ("default", "mirror.gcr.io/library/node:20"),
        (".template", "mirror.gcr.io/library/docker:latest"),
        (".template", "mirror.gcr.io/library/docker:dind"),
        ("a-job", "python:3.11-slim"),
        ("a-job", "postgres:16"),
        ("a-job", "hapiproject/hapi:v7.4.0"),
        ("back-on-docker-hub", "docker.io/library/python:3.11-slim"),
    ])
    assert sorted(where for where, image in found if asks_docker_hub(image)) == [
        "a-job", "a-job", "a-job", "back-on-docker-hub", "the top level", "the top level"]
