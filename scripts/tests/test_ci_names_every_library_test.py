"""#190: every test file in libs/radagent-common/tests runs in some CI job.

The CI jobs name the shared library's test files one by one, because the jobs install different
extras. So a new file runs in no job until someone adds it to one, and nothing said so:
test_skill_schema_lookup.py ran nowhere from the day it was added. This check fails on that.

A file counts only where a job runs pytest on it, or on a folder that holds it. A name in a
comment, after --ignore or --deselect, or in a command that is not pytest runs nothing, and nor
does a hidden template or a job whose rules never run it.
"""
from __future__ import annotations

import fnmatch
import posixpath
import shlex
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
LIB_TESTS = "libs/radagent-common/tests"

# Top-level keys of a CI file that are settings, not jobs.
_SETTINGS = {"stages", "variables", "workflow", "include", "default", "image", "services",
             "before_script", "after_script", "cache"}
# pytest options whose value is the next word when it is not written with "=".
_TAKES_VALUE = {"-k", "-m", "-p", "-c", "-o", "-W", "-n", "--rootdir", "--junitxml", "--maxfail",
                "--ignore", "--ignore-glob", "--deselect", "--basetemp", "--confcutdir", "--tb",
                "--durations", "--log-level", "--cov", "--cov-report"}
_SEPARATORS = {"&&", "||", ";", "|", "&"}


class _Reference(list):
    """GitLab's `!reference [job, key]`: another job's lines, spliced in."""


class _Loader(yaml.SafeLoader):
    """yaml.safe_load, plus GitLab's !reference tag, which safe_load refuses."""


_Loader.add_constructor(
    "!reference", lambda loader, node: _Reference(loader.construct_sequence(node)))


def _load(text: str) -> dict:
    return yaml.load(text, Loader=_Loader) or {}


def load_ci(root: Path) -> dict:
    """The CI file with the jobs of its local includes merged in, as GitLab reads them."""
    ci = _load((root / ".gitlab-ci.yml").read_text())
    includes = ci.get("include") or []
    for entry in [includes] if isinstance(includes, (str, dict)) else includes:
        local = entry.get("local") if isinstance(entry, dict) else entry
        if isinstance(local, str) and "://" not in local:
            for name, job in _load((root / local.lstrip("/")).read_text()).items():
                ci.setdefault(name, job)
    return ci


def _resolved(ci: dict, name: str, key: str, seen: tuple = ()):
    """A job's key as GitLab resolves it: its own, else from the templates it extends, the last
    one named winning."""
    job = ci.get(name)
    if not isinstance(job, dict) or name in seen:
        return None
    if key in job:
        return job[key]
    parents = job.get("extends") or []
    for parent in reversed([parents] if isinstance(parents, str) else parents):
        value = _resolved(ci, parent, key, seen + (name,))
        if value is not None:
            return value
    return None


def _lines(ci: dict, value) -> list[str]:
    """A script's shell lines: nested lists flattened, a !reference spliced in, and a multi-line
    entry split into its lines (a backslash at the end of a line continues it)."""
    if isinstance(value, _Reference):
        target = ci
        for part in value:
            target = target.get(part) if isinstance(target, dict) else None
        return _lines(ci, target)
    if isinstance(value, list):
        return [line for item in value for line in _lines(ci, item)]
    if value is None:
        return []
    return str(value).replace("\\\n", " ").splitlines()


def _never_runs(ci: dict, name: str) -> bool:
    if _resolved(ci, name, "when") == "never":
        return True
    rules = _resolved(ci, name, "rules")
    return isinstance(rules, list) and bool(rules) and all(
        isinstance(rule, dict) and rule.get("when") == "never" for rule in rules)


def _commands(line: str):
    """The commands on one shell line, as word lists. A comment is dropped."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    words: list[str] = []
    try:
        for token in lexer:
            if token in _SEPARATORS:
                if words:
                    yield words
                words = []
            else:
                words.append(token)
    except ValueError:  # an unbalanced quote: keep what came before it
        pass
    if words:
        yield words


def _cd(cwd: str | None, words: list[str]) -> str | None:
    """The folder after `cd`, from the repository root, or None where this check cannot follow."""
    target = words[1] if len(words) > 1 else ""
    if target in ("$CI_PROJECT_DIR", "${CI_PROJECT_DIR}"):
        return "."
    if cwd is None or not target or target.startswith(("/", "~", "-")) or "$" in target:
        return None
    return posixpath.normpath(posixpath.join(cwd, target))


def _pytest_args(words: list[str]) -> list[str] | None:
    """The arguments of a pytest run, or None when the command is not one."""
    while words and "=" in words[0] and not words[0].startswith("-"):
        words = words[1:]  # VAR=value before the command
    if not words:
        return None
    command = posixpath.basename(words[0])
    if command in ("pytest", "py.test"):
        return words[1:]
    if command.startswith("python") and words[1:3] == ["-m", "pytest"]:
        return words[3:]
    return None


def _ran(cwd: str | None, args: list[str], test_files: list[str]) -> set[str]:
    """The library test files one pytest run collects."""
    if cwd is None:
        return set()
    targets: list[str] = []
    left_out: list[str] = []
    globs: list[str] = []
    i = 0
    while i < len(args):
        word = args[i]
        if word.startswith("-"):
            option, eq, value = word.partition("=")
            if not eq and option in _TAKES_VALUE and i + 1 < len(args):
                i += 1
                value = args[i]
            if option in ("--ignore", "--deselect"):
                left_out.append(value)  # a node id (file::test) names no file, so its file runs
            elif option == "--ignore-glob":
                globs.append(value)
        else:
            targets.append(word.split("::")[0])
        i += 1

    def resolve(path: str) -> str:
        return posixpath.normpath(posixpath.join(cwd, path))

    def holds_the_library(path: str) -> bool:
        return path == "." or path == LIB_TESTS or LIB_TESTS.startswith(path + "/")

    # A bare run collects its folder, but at the root a config may narrow it, so that one counts
    # for nothing: this check would rather fail loudly than pass on a file that does not run.
    ran: set[str] = set()
    for target in [resolve(t) for t in targets] or ([cwd] if cwd != "." else []):
        if holds_the_library(target):
            ran.update(test_files)
        elif posixpath.dirname(target) == LIB_TESTS:
            ran.add(posixpath.basename(target))
    for path in map(resolve, left_out):
        if holds_the_library(path):
            ran.clear()
        elif posixpath.dirname(path) == LIB_TESTS:
            ran.discard(posixpath.basename(path))
    for pattern in globs:
        ran = {f for f in ran if not fnmatch.fnmatch(f"{LIB_TESTS}/{f}", resolve(pattern))}
    return ran & set(test_files)


def unlisted(ci: dict, test_files: list[str]) -> list[str]:
    """The files in `test_files` that no job runs."""
    ran: set[str] = set()
    for name, job in ci.items():
        if name in _SETTINGS or name.startswith(".") or not isinstance(job, dict):
            continue
        if _never_runs(ci, name):
            continue
        cwd: str | None = "."
        for key in ("before_script", "script"):
            value = _resolved(ci, name, key)
            if value is None and key == "before_script":
                value = (ci.get("default") or {}).get("before_script", ci.get("before_script"))
            for line in _lines(ci, value):
                for words in _commands(line):
                    if words[0] == "cd":
                        cwd = _cd(cwd, words)
                        continue
                    args = _pytest_args(words)
                    if args is not None:
                        ran |= _ran(cwd, args, test_files)
    return sorted(set(test_files) - ran)


def test_every_shared_library_test_file_runs_in_some_job():
    files = [p.name for p in (REPO_ROOT / LIB_TESTS).glob("test_*.py")]
    assert files, "found no test files: is the path still right?"
    missing = unlisted(load_ci(REPO_ROOT), files)
    assert missing == [], (
        f"these files in {LIB_TESTS} run in no CI job: {missing}. Add each to the job whose "
        "installed extras it needs (the comment on ris-poller-tests says which).")


def _ci(*script: str, comment: str = "") -> str:
    lines = "\n".join(f"    - {s}" for s in script)
    return f"lane:\n  # {comment}\n  image: python:3.11-slim\n  script:\n{lines}\n"


def _unlisted(ci_text: str, test_files: list[str]) -> list[str]:
    return unlisted(_load(ci_text), test_files)


def test_a_file_no_job_names_is_reported():
    ci = _ci(f"python -m pytest {LIB_TESTS}/test_a.py -q")
    assert _unlisted(ci, ["test_a.py", "test_new.py"]) == ["test_new.py"]


def test_a_name_in_a_comment_is_not_a_job_that_runs_it():
    ci = _ci(f"python -m pytest {LIB_TESTS}/test_a.py -q", comment=f"{LIB_TESTS}/test_new.py runs here too")
    assert _unlisted(ci, ["test_a.py", "test_new.py"]) == ["test_new.py"]


@pytest.mark.parametrize("ci", [
    ("lane:\n  script:\n    - |\n"
     f"      # python -m pytest {LIB_TESTS}/test_new.py, once it passes\n"
     f"      python -m pytest {LIB_TESTS}/test_a.py -q\n"),
    ("lane:\n  script:\n    - |\n"
     f"      python -m pytest {LIB_TESTS}/test_a.py -q  # then {LIB_TESTS}/test_new.py\n"),
])
def test_a_name_in_a_shell_comment_is_not_a_run(ci):
    assert _unlisted(ci, ["test_a.py", "test_new.py"]) == ["test_new.py"]


def test_a_job_that_changes_into_the_library_names_files_from_there():
    ci = _ci("cd libs/radagent-common && python -m pytest tests/test_a.py tests/test_b.py -q")
    assert _unlisted(ci, ["test_a.py", "test_b.py", "test_c.py"]) == ["test_c.py"]


def test_a_change_of_folder_carries_to_the_lines_after_it():
    ci = ("lane:\n  before_script:\n    - cd libs/radagent-common\n  script:\n"
          "    - python -m pytest tests/test_a.py -q\n")
    assert _unlisted(ci, ["test_a.py"]) == []
    ci = _ci("cd libs/radagent-common/tests", "python -m pytest test_a.py -q")
    assert _unlisted(ci, ["test_a.py", "test_b.py"]) == ["test_b.py"]


def test_a_file_of_the_same_name_elsewhere_does_not_count():
    ci = _ci("python -m pytest orchestrator/tests/test_a.py -q",
             "cd agents/x && python -m pytest tests/test_a.py -q")
    assert _unlisted(ci, ["test_a.py"]) == ["test_a.py"]


@pytest.mark.parametrize("script", [
    f"python -m pytest {LIB_TESTS} -q",
    "cd libs/radagent-common && python -m pytest tests -q",
    "cd libs/radagent-common && python -m pytest -q",
])
def test_a_job_that_runs_the_whole_directory_names_every_file(script):
    assert _unlisted(_ci(script), ["test_a.py", "test_b.py"]) == []


def test_a_bare_run_at_the_root_counts_for_nothing():
    assert _unlisted(_ci("python -m pytest -q"), ["test_a.py"]) == ["test_a.py"]


def test_a_folded_multi_line_script_is_read_whole():
    ci = ("lane:\n  script:\n    - >\n      python -m pytest\n"
          f"      {LIB_TESTS}/test_a.py\n      {LIB_TESTS}/test_b.py\n      orchestrator/tests -q\n")
    assert _unlisted(ci, ["test_a.py", "test_b.py"]) == []


@pytest.mark.parametrize("script", [
    f"ruff check {LIB_TESTS} scripts",
    "cd libs/radagent-common && python -m pytest tests/test_a.py && echo lib tests",
    "cd libs/radagent-common && pip install pytest",
])
def test_a_command_that_is_not_pytest_runs_nothing(script):
    ci = _ci(f"python -m pytest {LIB_TESTS}/test_a.py -q", script)
    assert _unlisted(ci, ["test_a.py", "test_b.py"]) == ["test_b.py"]


@pytest.mark.parametrize("script", [
    f"python -m pytest {LIB_TESTS} --ignore={LIB_TESTS}/test_b.py",
    f"python -m pytest {LIB_TESTS} --ignore {LIB_TESTS}/test_b.py",
    f"python -m pytest {LIB_TESTS} --deselect {LIB_TESTS}/test_b.py",
    "cd libs/radagent-common && python -m pytest tests --ignore=tests/test_b.py",
    f"python -m pytest {LIB_TESTS} --ignore-glob=*/test_b.py",
])
def test_a_file_left_out_of_the_run_is_reported(script):
    assert _unlisted(_ci(script), ["test_a.py", "test_b.py"]) == ["test_b.py"]


def test_deselecting_one_test_still_runs_its_file():
    script = f"python -m pytest {LIB_TESTS} --deselect {LIB_TESTS}/test_b.py::test_slow"
    assert _unlisted(_ci(script), ["test_a.py", "test_b.py"]) == []


def test_a_template_runs_only_through_a_job_that_extends_it():
    template = f".lib:\n  script:\n    - python -m pytest {LIB_TESTS}/test_b.py\n"
    assert _unlisted(template + _ci(f"python -m pytest {LIB_TESTS}/test_a.py"),
                     ["test_a.py", "test_b.py"]) == ["test_b.py"]
    assert _unlisted(template + "lane:\n  extends: .lib\n", ["test_b.py"]) == []


def test_a_job_whose_rules_never_run_it_runs_nothing():
    ci = ("lane:\n  rules:\n    - when: never\n  script:\n"
          f"    - python -m pytest {LIB_TESTS}/test_a.py\n")
    assert _unlisted(ci, ["test_a.py"]) == ["test_a.py"]


def test_a_reference_to_another_job_s_script_is_read():
    ci = (f".lib:\n  script:\n    - python -m pytest {LIB_TESTS}/test_a.py\n"
          "lane:\n  script:\n    - !reference [.lib, script]\n")
    assert _unlisted(ci, ["test_a.py"]) == []


def test_a_job_in_a_local_include_counts(tmp_path):
    (tmp_path / "ci").mkdir()
    (tmp_path / ".gitlab-ci.yml").write_text(
        "include:\n  - template: Security/SAST.gitlab-ci.yml\n  - local: ci/more.yml\n")
    (tmp_path / "ci" / "more.yml").write_text(_ci(f"python -m pytest {LIB_TESTS}/test_a.py"))
    assert unlisted(load_ci(tmp_path), ["test_a.py", "test_b.py"]) == ["test_b.py"]
