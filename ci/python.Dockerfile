# The image the Python CI jobs start from (#218): python:3.11-slim, git, and the third-party
# packages those jobs install. A job's own `pip install` line then finds them present and only
# links the library. This image never holds the library itself, which changes with every commit.
#
# A job on an old copy of this image is slower, never wrong. Its `pip install` line still runs,
# and it installs whatever the image lacks or holds at a version the commit no longer accepts. So
# a merge request that changes a dependency needs no new image first.
#
# The price: a package with no pin stays at the version of the last build, where a job used to get
# the newest release every time. ci-python-image in ci/images.gitlab-ci.yml builds this again when
# this file or the library's pyproject.toml changes on main, and once a week on a schedule.
#
# Build from the REPO ROOT, as that job does:
#   docker build -f ci/python.Dockerfile -t ci-python .
FROM python:3.11-slim

# Quiet pip in every job that starts here: no lookup for a newer pip, and no warning about
# installing as root in a container that is thrown away.
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

# git: scripts-tests and agent-version-bumps read this repository's history.
RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

# The library's requirements are read from its own pyproject.toml, so this file cannot drift from
# it: the core dependencies and the a2a, otel and imaging extras, with the pins it states. The
# names on the pip line are what the jobs in .gitlab-ci.yml install beside the library.
# scripts/tests/test_ci_python_image.py fails when a job installs a package this image lacks, or
# pins one differently.
COPY libs/radagent-common/pyproject.toml /tmp/radagent-common/pyproject.toml
RUN python -c "import tomllib; p = tomllib.load(open('/tmp/radagent-common/pyproject.toml', 'rb'))['project']; print('\n'.join(p['dependencies'] + [r for e in ('a2a', 'otel', 'imaging') for r in p['optional-dependencies'][e]]))" > /tmp/library-requirements.txt \
 && pip install --no-cache-dir -r /tmp/library-requirements.txt \
      "temporalio==1.29.0" fastapi uvicorn httpx pytest pytest-asyncio pyyaml jsonschema pydicom numpy \
 && pip check \
 && rm -rf /tmp/radagent-common /tmp/library-requirements.txt

# The build fails here, and not in a job a week later, when a package did not arrive or the library
# did.
RUN git --version \
 && python -c "import a2a, fastapi, httpx, jsonschema, numpy, opentelemetry.sdk, pydantic, pydicom, pytest, pytest_asyncio, temporalio, uvicorn, yaml" \
 && ! python -c "import radagent_common" 2>/dev/null
