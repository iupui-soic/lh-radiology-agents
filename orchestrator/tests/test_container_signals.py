"""The orchestrator container's command passes a stop on to both of its processes (issue #170).

The container runs `bash -c "worker & uvicorn & ... wait -n ..."`, which makes bash PID 1. PID 1
ignores a SIGTERM it has no handler for, so without a trap a `docker stop` never reached uvicorn
or the worker: docker waited out its 10s timeout and SIGKILLed both (exit 137, no uvicorn
shutdown). These tests run the command exactly as docker-compose.yml writes it, with the worker
and uvicorn swapped for stand-ins that record the SIGTERM they get. bash is not PID 1 here, so
without the trap it would die on the signal and leave both stand-ins running, which is what the
first test catches.

Since #202 the worker may take up to 7 s to stop, to let its running activities finish. No study can
reach the ingress while it is down, and Orthanc gives up on one after about 3.5 s (#47), so the
ingress must not be down for that time: a `docker stop` stops it after the worker, and when it dies on
its own the worker is not waited for.

Parsed with a regex rather than YAML, like test_compose_healthcheck.py: no new CI dep.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKER = "python -m orchestrator.worker"
INGRESS = "uvicorn orchestrator.ingress:app --host 0.0.0.0 --port 8090"

# Records the SIGTERM it gets, takes `drain` seconds to finish, then dies of the signal as uvicorn
# does (re-raising it, so the shell sees 128 + 15). Until then it sleeps like a long-running process.
STAND_IN = """
import os, signal, sys, time
name, out, drain = sys.argv[1], sys.argv[2], float(sys.argv[3])
def on_term(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    open(os.path.join(out, name + ".term"), "w").close()
    time.sleep(drain)
    open(os.path.join(out, name + ".done"), "w").close()
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTERM)
signal.signal(signal.SIGTERM, on_term)
with open(os.path.join(out, name + ".pid"), "w") as f:
    f.write(str(os.getpid()))
while True:
    time.sleep(0.05)
"""

def _bash_has_wait_n() -> bool:
    """The command needs `wait -n`, which bash has since 4.3. macOS ships bash 3.2, where the
    command fails at once and the stand-ins never start, so ask bash rather than only finding
    it (review on !228)."""
    if sys.platform == "win32" or shutil.which("bash") is None:
        return False
    try:
        probe = subprocess.run(["bash", "-c", "true & wait -n"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


needs_bash = pytest.mark.skipif(
    not _bash_has_wait_n(), reason="needs POSIX signals and a bash with `wait -n` (4.3 or later)"
)


def _compose_command() -> str:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    block = re.search(r"^  orchestrator:\n(.*?)(?=^  [a-z][a-z0-9-]*:\n)", text, re.MULTILINE | re.DOTALL)
    assert block, "orchestrator service not found in docker-compose.yml; update the regex here"
    match = re.search(r"^    command: (\[.*\])$", block.group(1), re.MULTILINE)
    assert match, "orchestrator has no exec-form `command: [...]` in docker-compose.yml"
    argv = json.loads(match.group(1))
    assert argv[:2] == ["bash", "-c"], argv
    # `$$` is compose's escape for a literal `$`; the container gets the unescaped string.
    return argv[2].replace("$$", "$")


def _dockerfile_command() -> str:
    text = (ROOT / "orchestrator" / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r"^CMD (\[.*\])$", text, re.MULTILINE)
    assert match, "orchestrator/Dockerfile has no exec-form CMD"
    argv = json.loads(match.group(1))
    assert argv[:2] == ["bash", "-c"], argv
    return argv[2]


def test_the_dockerfile_and_compose_run_the_same_command():
    # The image's CMD is what runs without compose (and what compose falls back to if its
    # `command:` is ever dropped), so the two must not drift.
    assert _dockerfile_command() == _compose_command()


def test_the_command_runs_both_processes():
    command = _compose_command()
    assert WORKER + " &" in command
    assert INGRESS + " &" in command


class _Container:
    """The command under bash, with the worker and uvicorn swapped for stand-ins. `worker_drain` is
    how long the worker takes to stop, as it does while an activity is running (#202)."""

    def __init__(self, tmp_path: Path, worker_drain: float = 0.0):
        self.out = tmp_path
        script = tmp_path / "stand_in.py"
        script.write_text(STAND_IN, encoding="utf-8")

        def stand_in(name: str, drain: float) -> str:
            return " ".join(shlex.quote(part) for part in (sys.executable, str(script), name, str(tmp_path), str(drain)))

        command = _compose_command()
        command = command.replace(WORKER, stand_in("worker", worker_drain)).replace(INGRESS, stand_in("ingress", 0))
        self.bash = subprocess.Popen(["bash", "-c", command])
        deadline = time.monotonic() + 10
        while not all(self._pid_file(n).exists() for n in ("worker", "ingress")):
            assert time.monotonic() < deadline, "the stand-ins never started"
            time.sleep(0.02)
        time.sleep(0.1)  # let bash reach `wait -n`

    def _pid_file(self, name: str) -> Path:
        return self.out / f"{name}.pid"

    def pid(self, name: str) -> int:
        return int(self._pid_file(name).read_text())

    def got_term(self, name: str) -> bool:
        return (self.out / f"{name}.term").exists()

    def finished(self, name: str) -> bool:
        return (self.out / f"{name}.done").exists()

    def running(self, name: str) -> bool:
        try:
            os.kill(self.pid(name), 0)
        except ProcessLookupError:
            return False
        return True

    def exit_code(self) -> int:
        return self.bash.wait(timeout=10)

    def cleanup(self) -> None:
        if self.bash.poll() is None:
            self.bash.kill()
        for name in ("worker", "ingress"):
            try:
                os.kill(self.pid(name), signal.SIGKILL)
            except (OSError, ValueError):
                pass


@pytest.fixture
def container(tmp_path, request):
    c = _Container(tmp_path, worker_drain=getattr(request, "param", 0.0))
    yield c
    c.cleanup()


@needs_bash
def test_docker_stop_reaches_both_processes(container):
    # What `docker stop` does: SIGTERM to PID 1, the shell.
    container.bash.send_signal(signal.SIGTERM)
    assert container.exit_code() == 143
    assert container.got_term("ingress"), "uvicorn never got the SIGTERM, so it cannot shut down cleanly"
    assert container.got_term("worker")


@needs_bash
@pytest.mark.parametrize("container", [3.0], indirect=True)
def test_a_docker_stop_keeps_the_ingress_up_until_the_worker_has_finished(container):
    container.bash.send_signal(signal.SIGTERM)
    deadline = time.monotonic() + 5
    while not container.got_term("worker"):
        assert time.monotonic() < deadline, "the worker never got the SIGTERM"
        time.sleep(0.02)
    time.sleep(0.5)  # the worker is still finishing an activity
    assert container.running("ingress") and not container.got_term("ingress")
    assert container.exit_code() == 143
    assert container.finished("worker"), "the worker was cut off"
    assert container.got_term("ingress")


@needs_bash
@pytest.mark.parametrize("container", [8.0], indirect=True)
def test_the_ingress_stopping_itself_ends_the_container_without_waiting_for_the_worker(container):
    # What _stop_ingress does when the RIS poller dies (#169): SIGTERM to uvicorn alone.
    stopped = time.monotonic()
    os.kill(container.pid("ingress"), signal.SIGTERM)
    assert container.exit_code() == 143  # `restart: unless-stopped` starts it again
    assert time.monotonic() - stopped < 4, "the container waited for the worker while no study could come in"
    assert not container.running("worker"), "the worker outlived the container's command"


@needs_bash
def test_the_worker_dying_stops_the_ingress(container):
    os.kill(container.pid("worker"), signal.SIGTERM)
    assert container.exit_code() == 143
    assert container.got_term("ingress")
