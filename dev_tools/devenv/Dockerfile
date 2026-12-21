# Linux dev image matching GitHub's ubuntu-latest runner for the checks that cannot run on Windows (Issue #1974).
# Built from this directory only (scripts/devenv.py build); nothing from the repo is copied in. Versions come in as
# build args from versions.conf and .python-version. No credentials are used or stored.
ARG UBUNTU_VERSION
FROM ubuntu:${UBUNTU_VERSION}

ARG UV_VERSION
ARG UV_SHA256
ARG NODE_VERSION
ARG NODE_SHA256
ARG GITLEAKS_VERSION
ARG GITLEAKS_SHA256
ARG PLAYWRIGHT_CORE_VERSION
ARG PYTHON_VERSION

ENV DEBIAN_FRONTEND=noninteractive

# git and build tools for any wheel that has to compile.
RUN set -eux; \
    for v in UV_VERSION UV_SHA256 NODE_VERSION NODE_SHA256 GITLEAKS_VERSION GITLEAKS_SHA256 PLAYWRIGHT_CORE_VERSION PYTHON_VERSION; do \
        eval "test -n \"\$$v\" || { echo \"missing build arg $v\" >&2; exit 1; }"; \
    done; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        bash build-essential ca-certificates curl git libffi-dev libssl-dev pkg-config tar unzip xz-utils; \
    rm -rf /var/lib/apt/lists/*

# Google Chrome stable (CI's browser checks use the runner's Chrome).
RUN set -eux; \
    apt-get update; \
    curl -sSfL --retry 3 --retry-all-errors -o /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb; \
    apt-get install -y --no-install-recommends /tmp/chrome.deb; \
    rm -rf /tmp/chrome.deb /var/lib/apt/lists/*

# uv (checksum verified)
RUN set -eux; \
    f="uv-x86_64-unknown-linux-gnu.tar.gz"; \
    curl -sSfL --retry 3 --retry-all-errors -o "/tmp/$f" "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/$f"; \
    echo "${UV_SHA256}  /tmp/$f" | sha256sum -c -; \
    tar -xzf "/tmp/$f" -C /usr/local/bin --strip-components=1 "uv-x86_64-unknown-linux-gnu/uv" "uv-x86_64-unknown-linux-gnu/uvx"; \
    rm -f "/tmp/$f"

# Node (checksum verified; nodejs.org build so the ICU data matches CI's setup-node)
RUN set -eux; \
    f="node-v${NODE_VERSION}-linux-x64.tar.xz"; \
    curl -sSfL --retry 3 --retry-all-errors -o "/tmp/$f" "https://nodejs.org/dist/v${NODE_VERSION}/$f"; \
    echo "${NODE_SHA256}  /tmp/$f" | sha256sum -c -; \
    tar -xJf "/tmp/$f" -C /usr/local --strip-components=1 --no-same-owner; \
    rm -f "/tmp/$f"

# gitleaks (same tarball and checksum as validate.yml)
RUN set -eux; \
    f="gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz"; \
    curl -sSfL --retry 3 --retry-all-errors -o "/tmp/$f" "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/$f"; \
    echo "${GITLEAKS_SHA256}  /tmp/$f" | sha256sum -c -; \
    tar -xzf "/tmp/$f" -C /usr/local/bin gitleaks; \
    rm -f "/tmp/$f"

# Other things the runner image has and the repo's scripts/tests use (jq: scripts/ci_job_times.sh;
# tzdata: libc zone database, so a host TZ such as America/Chicago takes effect, Issue #1970 matrix).
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends jq tzdata; \
    rm -rf /var/lib/apt/lists/*

# Non-root user (uid 1000 matches Docker Desktop bind mounts); the base image's default user is replaced.
RUN set -eux; \
    userdel -r ubuntu 2>/dev/null || true; \
    useradd --create-home --uid 1000 --shell /bin/bash dev; \
    mkdir -p /opt/python /home/dev/.cache; \
    chown -R dev:dev /opt/python /home/dev

COPY --chmod=0755 ca-browser-checks.sh /usr/local/bin/ca-browser-checks

USER dev
# Python lives in the image (so venvs in volumes can point at it); caches live in a volume mounted at ~/.cache.
ENV UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_LINK_MODE=copy \
    UV_NO_PROGRESS=1 \
    PLAYWRIGHT_CORE_VERSION=${PLAYWRIGHT_CORE_VERSION} \
    PYTHONPYCACHEPREFIX=/home/dev/.cache/pycache \
    PYTHONUNBUFFERED=1 \
    RUFF_CACHE_DIR=/home/dev/.cache/ruff \
    MYPY_CACHE_DIR=/home/dev/.cache/mypy \
    NPM_CONFIG_CACHE=/home/dev/.cache/npm \
    PYTEST_ADDOPTS="-o cache_dir=/home/dev/.cache/pytest" \
    PATH=/home/dev/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    CA_DEVENV=1 \
    HOME=/home/dev
RUN uv python install "${PYTHON_VERSION}" \
    && mkdir -p /home/dev/.local/bin \
    && ln -s "$(uv python find "${PYTHON_VERSION}")" /home/dev/.local/bin/python \
    && ln -s python /home/dev/.local/bin/python3 \
    && uv --version && node --version && gitleaks version && google-chrome --version
WORKDIR /work
CMD ["bash"]
