"""Elephant-1 on Modal, in YOUR OWN Modal account (#221).

The project runs no GPU server. A person who wants Elephant-1's answers deploys it in their own
Modal account from this file, pays for their own calls, and gives the address and a proxy token to
whatever calls it: `scripts/decisions/evaluate.py` through the environment, or the RIS through the
"GPU model account" section of My Profile.

    pip install modal
    modal setup                                              # signs this machine in to your account
    modal deploy scripts/decisions/modal_apps/elephant1.py   # the first build takes a while: 18.8 GB
    python scripts/decisions/modal_apps/elephant1.py         # prints the address to give the client

Then make a proxy token in the workspace settings (Proxy Auth Tokens). The address ends in
`/v1/systemone`, and the key is `<token id>.<token secret>`.

Status: written from Modal's pages and the model card, both read on 2026-12-23, and checked against
the released client (modal 1.7.1) as far as importing it goes. Nobody has deployed it yet. The first
deploy is #145's. `docs/decision-models.md` ("Running one on Modal") has the rules and the sources.

Four rules this file keeps, each with a test in `scripts/decisions/tests/test_modal_elephant1.py`:

1. **A Modal Server, not a web function.** Modal has no retention setting. A Server's request and
   answer are never written to disk. A web function's inputs and outputs are kept for up to 7 days.
2. **Auth stays on.** A Server refuses a call that carries no proxy token (401) unless it sets
   `unauthenticated=True`. This file never sets it.
3. **Nothing from a request reaches the logs.** Modal keeps whatever a container writes to stdout or
   stderr, for a Server too (1 day on Starter, 30 days on Team). So the serving process closes both
   before it takes its first request. See `LAUNCHER`.
4. **No Volume and no other store.** The weights are part of the image, so the app has nowhere to
   write a request to. `restrict_modal_access` also keeps the container away from the account's
   other Modal resources.

Send only data with no patient content. Cohort data on Modal is not authorized (run-book 3a, and the
open point on #221).
"""
from __future__ import annotations

import os

import modal

APP_NAME = "lh-radiology-elephant-1"
SERVER_NAME = "Elephant1"

MODEL_REPO = "baselabs/elephant-1"
# The model repository's commit on 2026-12-23. It fixes the weights and also `setup.sh`,
# `constraints.txt` and `serve.patch`, which the image build runs.
MODEL_REVISION = "2e80345f1e41b2c1eaff8ae2538c0ac657210c44"
MODEL_DIR = "/opt/elephant-1"
RUNTIME_DIR = "/opt/runtime"
# The image the model card names for its `setup.sh`.
BASE_IMAGE = "pytorch/pytorch:2.8.0-cuda12.8-cudnn9-devel"

PORT = 8000
# Our own run on 2026-12-02 used 21 GiB on a 48 GB card. An L40S is a 48 GB card. A 24 GB card
# ("L4", "A10") costs less and may fit, but nobody has tried it: set ELEPHANT1_GPU to try.
GPU = os.environ.get("ELEPHANT1_GPU", "L40S")
# Loading 18.8 GB of weights takes far longer than Modal's default of 30 seconds.
STARTUP_TIMEOUT_SECONDS = 900
# Stay up for five minutes after the last call, so a reading session pays for one start.
SCALEDOWN_WINDOW_SECONDS = 300
# One container at most: a mistake in a caller cannot multiply the bill.
MAX_CONTAINERS = 1

# The serving process, run as `python -c LAUNCHER <model dir> <model name> <host> <port>`.
#
# It is the snippet from "Running one ourselves" in docs/decision-models.md (`create_app`, never
# `qev serve`, which starts the wrong engine for this model), with one addition. Once the model is
# loaded it points stdout and stderr at /dev/null, at the file-descriptor level, so that nothing
# this process or its children write can reach Modal's logs: not a request, not an answer, and not
# a traceback that quotes one. A failure while loading is still printed, because it happens first.
# To debug a failing request, comment the two `os.dup2` lines out and send made-up cases only.
LAUNCHER = """\
import os
import sys

model_dir, model_name, host, port = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])

import uvicorn
from qev.engine import DecisionEngine
from qev.server import create_app

engine = DecisionEngine(model_dir, device="cuda:0")
app = create_app(engine, model_name=model_name)
print("model loaded; serving with stdout and stderr closed", flush=True)

sys.stdout.flush()
sys.stderr.flush()
devnull = os.open(os.devnull, os.O_WRONLY)
os.dup2(devnull, 1)
os.dup2(devnull, 2)

uvicorn.run(app, host=host, port=port, access_log=False, log_level="critical")
"""

_DOWNLOAD = (
    "from huggingface_hub import snapshot_download; "
    f"snapshot_download(repo_id={MODEL_REPO!r}, revision={MODEL_REVISION!r}, local_dir={MODEL_DIR!r})"
)

image = (
    modal.Image.from_registry(BASE_IMAGE)
    .apt_install("git")
    .pip_install("huggingface_hub", "hf_xet")
    .env({"HF_XET_HIGH_PERFORMANCE": "1"})
    # The weights first: this layer is the slow one, and it stays cached when a later step changes.
    .run_commands(f'python -c "{_DOWNLOAD}"')
    # The model card's own setup: the pinned runtime (OneJev) with the card's patch. It clones into
    # the working directory and installs from there, so the directory has to stay in the image. The
    # card says the setup needs a CUDA GPU.
    .run_commands(f"mkdir -p {RUNTIME_DIR} && cd {RUNTIME_DIR} && bash {MODEL_DIR}/setup.sh", gpu=GPU)
)

app = modal.App(APP_NAME)


@app.server(
    name=SERVER_NAME,
    image=image,
    gpu=GPU,
    port=PORT,
    startup_timeout=STARTUP_TIMEOUT_SECONDS,
    scaledown_window=SCALEDOWN_WINDOW_SECONDS,
    max_containers=MAX_CONTAINERS,
    restrict_modal_access=True,
)
class Elephant1:
    """The Server. Modal's proxy stands in front of it and checks the proxy token."""

    @modal.enter()
    def start(self) -> None:
        import subprocess
        import sys

        # Modal counts the container as ready only once something listens on the port, so this
        # returns at once and the model loads in the child.
        self._server = subprocess.Popen(
            [sys.executable, "-c", LAUNCHER, MODEL_DIR, MODEL_REPO, "0.0.0.0", str(PORT)])

    @modal.exit()
    def stop(self) -> None:
        self._server.terminate()


def address() -> str:
    """The address a client calls, once the app is deployed in the signed-in account."""
    url = modal.Server.from_name(APP_NAME, SERVER_NAME).get_url()
    if not url:
        raise SystemExit(f"{APP_NAME} has no address yet. Deploy it first: modal deploy {__file__}")
    return url.rstrip("/") + "/v1/systemone"


if __name__ == "__main__":
    print(address())
