"""#218: the Python job image holds what the Python jobs install.

The jobs keep their `pip install` lines, and the image built from ci/python.Dockerfile holds the
packages those lines name, so a line finds them present and downloads nothing. That saving goes
away without a sign. A job that starts to install a package the image lacks downloads it on every
run, and so does a job that pins a package differently from the image. Neither turns a pipeline
red, because a job on a stale image is slower, never wrong. This check fails on both.

It also holds the image to never installing the library itself, which changes with every commit.

And it holds the jobs to the image. A new Python job that starts from python:3.11-slim installs
everything again and nothing says so. A job that asks for the image under a name the build does not
push fails before it runs, and so does every job of a fork when the name goes through
$CI_REGISTRY_IMAGE, which in a fork's pipeline is the fork's own registry.
"""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ci_images_skip_docker_hub import _VARIABLE, _values  # noqa: E402
from test_ci_names_every_library_test import (  # noqa: E402  the CI file as GitLab reads it
    _SETTINGS, _commands, _lines, _resolved, load_ci)

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "ci" / "python.Dockerfile"
LIBRARY = "libs/radagent-common"
# Where the build job pushes: $CI_REGISTRY_IMAGE in a pipeline of this project, written out.
PARENT_REGISTRY = "registry.gitlab.com/librehealth/radiology/lh-radiology-agents"
IMAGE_VARIABLE = "PYTHON_JOB_IMAGE"
BUILD_JOB = "ci-python-image"
_REQUIREMENT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([^\]]*)\])?(.*)$")
# pip install options whose value is the next word.
_TAKES_VALUE = {"-r", "--requirement", "-c", "--constraint", "-i", "--index-url",
                "--extra-index-url", "-f", "--find-links", "--target", "-t", "--prefix", "--root"}


def _name(text: str) -> str:
    """A package name as pip compares it: case, `_` and `.` do not count."""
    return re.sub(r"[-_.]+", "-", text).lower()


def _extras(text: str | None) -> set[str]:
    return {extra.strip() for extra in (text or "").split(",") if extra.strip()}


def pip_installs(words: list[str]) -> tuple[dict[str, str], set[str], bool]:
    """What one `pip install` command asks for: the packages by name with their version text ("" when
    none is given), the extras it asks of the library, and whether it installs the library."""
    packages: dict[str, str] = {}
    extras: set[str] = set()
    library = False
    rest = iter(words[2:])
    for word in rest:
        if word in ("-e", "--editable"):
            word = next(rest, "")
        elif word in _TAKES_VALUE:
            next(rest, None)
            continue
        elif word.startswith("-"):
            continue
        match = _REQUIREMENT.match(word.rsplit("/", 1)[-1])
        if not match:
            continue
        if "/" in word or word.startswith("."):  # a folder of this repository, not a package name
            if _name(match.group(1)) == "radagent-common":
                library = True
                extras |= _extras(match.group(2))
            continue
        if _name(match.group(1)) == "radagent-common":
            library = True
        packages[_name(match.group(1))] = match.group(3).strip()
    return packages, extras, library


def job_installs(ci: dict) -> dict[str, tuple[dict[str, str], set[str]]]:
    """For each job that runs `pip install`: the packages it names and the library extras it asks."""
    found: dict[str, tuple[dict[str, str], set[str]]] = {}
    for name, job in ci.items():
        if name.startswith(".") or not isinstance(job, dict):
            continue
        packages: dict[str, str] = {}
        extras: set[str] = set()
        for key in ("before_script", "script"):
            for line in _lines(ci, _resolved(ci, name, key)):
                for words in _commands(line):
                    if words[:2] == ["pip", "install"]:
                        more, asked, _ = pip_installs(words)
                        packages.update(more)
                        extras |= asked
        if packages or extras:
            found[name] = (packages, extras)
    return found


def image_installs(dockerfile: str, pyproject: dict) -> tuple[dict[str, str], set[str], bool]:
    """What the Dockerfile installs: the packages on its pip lines plus the library's requirements
    for the extras it reads from pyproject.toml, those extras, and whether it installs the library."""
    packages: dict[str, str] = {}
    library = False
    for line in dockerfile.replace("\\\n", " ").splitlines():
        if not line.startswith("RUN "):
            continue
        for words in _commands(line[4:]):
            if words[:2] == ["pip", "install"]:
                more, _, installs_library = pip_installs(words)
                packages.update(more)
                library = library or installs_library
    reads = re.search(r"for e in \(([^)]*)\)", dockerfile)
    extras = set(re.findall(r"['\"]([\w-]+)['\"]", reads.group(1))) if reads else set()
    project = pyproject["project"]
    requirements = list(project["dependencies"])
    for extra in extras:
        requirements += project["optional-dependencies"][extra]
    for requirement in requirements:
        match = _REQUIREMENT.match(requirement)
        packages.setdefault(_name(match.group(1)), match.group(3).strip())
    return packages, extras, library


def python_jobs(ci: dict) -> set[str]:
    """The jobs that run `pip` or `python`: the ones the Python job image is for."""
    found = set()
    for name, job in ci.items():
        if name.startswith(".") or name in _SETTINGS or not isinstance(job, dict):
            continue
        for key in ("before_script", "script"):
            for line in _lines(ci, _resolved(ci, name, key)):
                if any(words[0] in ("pip", "python") for words in _commands(line)):
                    found.add(name)
    return found


def job_image(ci: dict, name: str) -> str | None:
    """The image a job starts from, with the variables the CI file sets filled in: its own, else
    the one of a template it extends, else the file's default."""
    image = _resolved(ci, name, "image")
    if image is None:
        default = ci.get("default")
        image = (default.get("image") if isinstance(default, dict) else None) or ci.get("image")
    image = image.get("name") if isinstance(image, dict) else image
    if not isinstance(image, str):
        return None
    values = {**_values(ci.get("variables")), **_values(_resolved(ci, name, "variables"))}
    return _VARIABLE.sub(lambda m: values.get(m.group(1) or m.group(2), m.group(0)), image)


def jobs_on_another_image(ci: dict) -> list[str]:
    """The Python jobs that do not start from the Python job image, each with its own image."""
    expected = _values(ci.get("variables")).get(IMAGE_VARIABLE)
    return sorted(f"{job}: {job_image(ci, job)}" for job in python_jobs(ci)
                  if job_image(ci, job) != expected)


def naming_problems(ci: dict) -> list[str]:
    """Why a job would not find the image under the name the jobs use. Empty when it would."""
    name = _values(ci.get("variables")).get(IMAGE_VARIABLE)
    if not name:
        return [f"the CI file sets no {IMAGE_VARIABLE}"]
    if "$" in name:
        return [f"{IMAGE_VARIABLE} is {name}. Write the full path: a variable such as "
                "$CI_REGISTRY_IMAGE is the fork's own registry in a fork's pipeline"]
    problems = []
    build = ci.get(BUILD_JOB) or {}
    repository, _, tag = name.rpartition(":")
    pushed_to = f"{PARENT_REGISTRY}/{_values(build.get('variables')).get('IMAGE_NAME')}"
    if repository != pushed_to:
        problems.append(f"the jobs ask for {repository} and {BUILD_JOB} pushes to {pushed_to}")
    pushes = [_values(rule.get("variables")).get("PUBLISH_TAGS", "").split()
              for rule in build.get("rules") or [] if isinstance(rule, dict)]
    pushes = [tags for tags in pushes if tags]
    if not pushes:
        problems.append(f"no rule of {BUILD_JOB} pushes the image")
    problems += [f"the jobs ask for the tag {tag} and a rule of {BUILD_JOB} pushes only "
                 + " ".join(tags) for tags in pushes if tag not in tags]
    return list(dict.fromkeys(problems))  # two rules that push the same tags say it once


def _repository():
    ci = load_ci(REPO_ROOT)
    pyproject = tomllib.loads((REPO_ROOT / LIBRARY / "pyproject.toml").read_text())
    return job_installs(ci), image_installs(DOCKERFILE.read_text(), pyproject)


def test_the_scan_reads_the_jobs_and_the_dockerfile():
    jobs, (image, extras, _) = _repository()
    assert len(jobs) >= 10, sorted(jobs)
    assert jobs["ris-poller-tests"][0]["temporalio"] == "==1.29.0"
    assert jobs["ris-poller-tests"][1] == {"a2a", "otel", "imaging"}
    assert extras == {"a2a", "otel", "imaging"}
    assert image["a2a-sdk"] == "==1.0.3" and "pytest" in image and "numpy" in image


def test_the_image_holds_every_package_a_job_installs():
    jobs, (image, _, _) = _repository()
    missing = sorted(f"{job}: {package}" for job, (packages, _) in jobs.items()
                     for package in packages if package not in image)
    assert not missing, (
        "These jobs install a package that ci/python.Dockerfile does not, so they download it on "
        "every run (#218). Add it to the pip line there:\n  " + "\n  ".join(missing))


def test_a_job_pins_a_package_as_the_image_does():
    jobs, (image, _, _) = _repository()
    differing = sorted(
        f"{job}: {package}{version}, and the image has {package}{image[package] or ' with no pin'}"
        for job, (packages, _) in jobs.items() for package, version in packages.items()
        if version.startswith("==") and package in image and image[package] != version)
    assert not differing, (
        "These jobs pin a package to a version the image does not hold, so they install it again "
        "on every run (#218). Give ci/python.Dockerfile the same pin:\n  " + "\n  ".join(differing))


def test_a_job_asks_only_for_library_extras_the_image_installs():
    jobs, (_, extras, _) = _repository()
    missing = sorted(f"{job}: [{extra}]" for job, (_, asked) in jobs.items()
                     for extra in asked - extras)
    assert not missing, (
        "These jobs install a library extra whose packages ci/python.Dockerfile does not hold "
        "(#218). Add the extra to the list it reads from pyproject.toml:\n  " + "\n  ".join(missing))


def test_the_image_never_installs_the_library():
    _, (_, _, library) = _repository()
    assert not library, (
        "ci/python.Dockerfile installs radagent-common. The library changes with every commit, so "
        "an image that holds it would hand the jobs an old copy (#218).")


def test_a_pip_line_is_read_the_way_pip_reads_it():
    packages, extras, library = pip_installs(
        ["pip", "install", "-q", "-e", "libs/radagent-common[a2a,otel]", "temporalio==1.29.0",
         "PyYAML", "-r", "requirements.txt", "--no-cache-dir", "a2a-sdk[http-server]==1.0.3",
         "opentelemetry_api>=1.20"])
    assert packages == {"temporalio": "==1.29.0", "pyyaml": "", "a2a-sdk": "==1.0.3",
                        "opentelemetry-api": ">=1.20"}
    assert extras == {"a2a", "otel"} and library
    assert pip_installs(["pip", "install", "radagent-common"])[2]
    assert not pip_installs(["pip", "install", "pytest", "./somewhere/else"])[2]


def test_a_missing_package_a_different_pin_and_the_library_are_each_seen():
    pyproject = {"project": {"dependencies": ["httpx>=0.27"],
                             "optional-dependencies": {"a2a": ["a2a-sdk[http-server]==1.0.3"],
                                                       "otel": ["opentelemetry-api>=1.20"]}}}
    dockerfile = ("FROM python:3.11-slim\n"
                  "RUN python -c \"... for e in ('a2a',) ...\" > /tmp/r.txt \\\n"
                  " && pip install --no-cache-dir -r /tmp/r.txt \"temporalio==1.29.0\" pytest \\\n"
                  " && pip check\n"
                  "RUN pip install -e libs/radagent-common\n")
    image, extras, library = image_installs(dockerfile, pyproject)
    assert image == {"temporalio": "==1.29.0", "pytest": "", "httpx": ">=0.27", "a2a-sdk": "==1.0.3"}
    assert extras == {"a2a"} and library
    ci = {"a-job": {"script": ["pip install -e \"libs/radagent-common[a2a,otel]\" "
                               "\"temporalio==1.30.0\" pytest uvicorn"]},
          ".hidden": {"script": ["pip install boto3"]},
          "no-pip": {"script": ["npm ci"]}}
    jobs = job_installs(ci)
    assert jobs == {"a-job": ({"temporalio": "==1.30.0", "pytest": "", "uvicorn": ""},
                              {"a2a", "otel"})}
    packages, asked = jobs["a-job"]
    assert [p for p in packages if p not in image] == ["uvicorn"]
    assert packages["temporalio"] != image["temporalio"]
    assert asked - extras == {"otel"}


def test_every_python_job_starts_from_the_python_job_image():
    ci = load_ci(REPO_ROOT)
    jobs = python_jobs(ci)
    # The scan really read the file: the test jobs, and the one job that runs python without pip.
    assert len(jobs) >= 12 and "agent-version-bumps" in jobs, sorted(jobs)
    assert "ohif-extension-tests" not in jobs
    elsewhere = jobs_on_another_image(ci)
    assert not elsewhere, (
        "These jobs run pip or python and do not start from the Python job image, so they install "
        f"every package again on every run (#218). Give each `image: ${IMAGE_VARIABLE}`:\n  "
        + "\n  ".join(elsewhere))


def test_the_jobs_ask_for_the_image_where_the_build_pushes_it():
    problems = naming_problems(load_ci(REPO_ROOT))
    assert not problems, (
        "The Python jobs would fail before they run, because the image is not where they look for "
        "it (#218):\n  " + "\n  ".join(problems))


def _made_up_ci(**changes) -> dict:
    ci = {
        "variables": {"DOCKER_HUB_COPY": "mirror.gcr.io",
                      IMAGE_VARIABLE: f"{PARENT_REGISTRY}/ci-python:main"},
        ".rules": {"rules": [{"if": "$CI_COMMIT_BRANCH"}]},
        ".python": {"image": f"${IMAGE_VARIABLE}"},
        "installs": {"extends": ".rules", "image": f"${IMAGE_VARIABLE}",
                     "script": ["pip install pytest", "python -m pytest -q"]},
        "runs-python": {"extends": [".rules", ".python"],
                        "script": ["command -v git >/dev/null || apt-get install -y git",
                                   "python scripts/check.py"]},
        "node": {"image": "$DOCKER_HUB_COPY/library/node:20", "script": ["npm ci", "npm test"]},
        BUILD_JOB: {"variables": {"IMAGE_NAME": "ci-python"},
                    "script": ["docker build -f ci/python.Dockerfile ."],
                    "rules": [{"if": "schedule", "variables": {"PUBLISH_TAGS": "main"}},
                              {"if": "main", "variables": {"PUBLISH_TAGS": "main"}},
                              {"if": "merge request"}]},
    }
    ci.update(changes)
    return ci


def test_a_made_up_file_that_is_right_has_nothing_to_report():
    ci = _made_up_ci()
    assert python_jobs(ci) == {"installs", "runs-python"}
    assert job_image(ci, "runs-python") == f"{PARENT_REGISTRY}/ci-python:main"
    assert job_image(ci, "node") == "mirror.gcr.io/library/node:20"
    assert jobs_on_another_image(ci) == [] and naming_problems(ci) == []


def test_a_python_job_on_another_image_is_seen():
    slim = "$DOCKER_HUB_COPY/library/python:3.11-slim"
    ci = _made_up_ci(new={"image": slim, "script": ["pip install pytest"]},
                     bare={"script": ["python -m pytest"]})
    assert jobs_on_another_image(ci) == ["bare: None",
                                         "new: mirror.gcr.io/library/python:3.11-slim"]
    # The file's default image counts for a job that names none.
    ci = _made_up_ci(default={"image": {"name": slim}}, bare={"script": ["python -m pytest"]})
    assert jobs_on_another_image(ci) == ["bare: mirror.gcr.io/library/python:3.11-slim"]
    # A job variable of the same name wins over the file's, as it does in GitLab.
    ci = _made_up_ci(own={"image": f"${IMAGE_VARIABLE}", "script": ["pip install pytest"],
                          "variables": {IMAGE_VARIABLE: "python:3.11-slim"}})
    assert jobs_on_another_image(ci) == ["own: python:3.11-slim"]


@pytest.mark.parametrize("change, said", [
    ({"variables": {IMAGE_VARIABLE: "$CI_REGISTRY_IMAGE/ci-python:main"}}, "fork"),
    ({"variables": {IMAGE_VARIABLE: f"{PARENT_REGISTRY}/python-ci:main"}}, "pushes to"),
    ({"variables": {IMAGE_VARIABLE: "registry.gitlab.com/someone/a-fork/ci-python:main"}},
     "pushes to"),
    ({"variables": {IMAGE_VARIABLE: f"{PARENT_REGISTRY}/ci-python:latest"}}, "the tag latest"),
    ({"variables": {}}, "sets no"),
    ({BUILD_JOB: {"variables": {"IMAGE_NAME": "ci-python"}, "rules": [{"if": "merge request"}]}},
     "no rule"),
    ({BUILD_JOB: {"variables": {"IMAGE_NAME": "ci-python"},
                  "rules": [{"if": "schedule", "variables": {"PUBLISH_TAGS": "weekly"}},
                            {"if": "main", "variables": {"PUBLISH_TAGS": "main"}}]}},
     "pushes only weekly"),
])
def test_a_name_the_jobs_would_not_find_is_seen(change, said):
    problems = naming_problems(_made_up_ci(**change))
    assert len(problems) == 1 and said in problems[0], problems
