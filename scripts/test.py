#!/usr/bin/env python3
"""Single entry point for the Climate Advisor test suites (Issue #1126).

    python scripts/test.py [unit|ha|all] [pytest args...]
    python scripts/test.py check [--list] [--only STEP] [--skip STEP] [--changed] [--tier unit|ha] [-- pytest args]

* ``check``: every check the CI pull-request gate runs (lint, secret scans, unit and real-HA tiers, typing and
  coverage ratchets, Node and browser checks), from the manifest ``scripts/ci_checks.toml`` (Issue #1971). This is what
  the pre-push hook runs. Any flag that narrows it prints "SUBSET RUN". Details: ``scripts/ci_check.py``.
* ``unit``: ``tests/`` against stubbed Home Assistant (dependency group ``test``).
* ``ha``:   ``tests_ha/`` against the real Home Assistant (dependency group ``test-ha``).
* ``all``:  both, in that order (default).

Environment knobs for the unit tier:

* ``CA_UNIT_WORKERS``: number of pytest-xdist workers (``auto`` for all cores). Unset or ``0`` runs
  serially (the local default).
* ``CA_UNIT_SHARD``: ``K/N`` runs only the Kth of N duration-balanced slices of the collected tests (CI runs
  ten, ``unit (K/10)``, as parallel jobs), passed to pytest as ``--ca-shard K/N`` (see ``tools/pytest_shard.py``).
  Unset runs everything.
* ``CA_UNIT_SHARDS``: ``N`` (local) runs all N slices at once as separate pytest processes, each with
  ``CA_UNIT_WORKERS`` workers, prefixes each slice's output with ``[K/N]`` and prints each slice's wall time.
  Total processes = N x workers: on a RAM-limited machine keep that near the ``CA_UNIT_WORKERS`` you use today
  (e.g. ``CA_UNIT_SHARDS=4 CA_UNIT_WORKERS=2`` instead of ``CA_UNIT_WORKERS=8``).

Environment knobs for the ha tier:

* ``CA_HA_WORKERS``: number of pytest-xdist workers (``auto`` for all cores). Unset or ``0``
  runs serially (the local default; CI sets ``4``).
* ``CA_HA_SHARD``: ``K/N`` runs only the Kth of N slices of the tier, passed as ``--ca-shard K/N`` (CI runs four
  slices as parallel ``ha-real (K/4)`` jobs; see ``tools/pytest_shard.py``). Unset runs everything.
* ``CA_HA_SHARDS``: ``N`` (local, not on Windows) runs all N of those slices at once as separate pytest processes, each
  with ``CA_HA_WORKERS`` workers, prefixed ``[K/N]`` and timed like ``CA_UNIT_SHARDS``. Recommended local run (owner
  decision, #1480): ``CA_HA_SHARDS=4 CA_HA_WORKERS=2`` (CI's four slices, ~90 s on a 24-core / 31 GB machine). More
  than ~8 processes in total is slower, not faster (timings in ``docs/DEVELOPMENT.md``).
* ``CA_COMPONENT_ROOT``: directory holding an alternate ``custom_components/climate_advisor``
  tree. Used by ``scripts/revert_proof.py`` to run the tests against an old commit; a Windows
  path is translated for WSL.

The two tiers can never share an environment (the real-HA plugin auto-loads into any
pytest run, while ``tests/conftest.py`` stubs homeassistant), so each gets its own
uv-managed venv. Real Home Assistant imports the Unix-only ``fcntl``; on Windows the ha
tier therefore runs inside WSL (distro from ``CA_WSL_DISTRO``, default ``Ubuntu``).

Standard library only. Extra arguments are passed through to pytest.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TIERS = ("unit", "ha", "all")

UNIT_ARGS = ["-W", "error::pytest.PytestUnraisableExceptionWarning", "-W", "error::RuntimeWarning"]
HA_ARGS = ["-c", "tests_ha/pytest.ini", "--rootdir=tests_ha"]

UV_INSTALL_WINDOWS = "python -m pip install --user uv   (or: winget install --id=astral-sh.uv -e)"
UV_INSTALL_UNIX = "curl -LsSf https://astral.sh/uv/install.sh | sh"


def _uv_cmd() -> list[str] | None:
    """Return the command prefix that runs uv, or None when uv is not installed."""
    exe = shutil.which("uv")
    if exe:
        return [exe]
    # `pip install --user uv` may leave the scripts dir off PATH; the module still works.
    probe = subprocess.run([sys.executable, "-m", "uv", "--version"], capture_output=True, check=False)
    if probe.returncode == 0:
        return [sys.executable, "-m", "uv"]
    return None


def _local_cmd(group: str, venv: str, pytest_args: list[str]) -> tuple[list[str], dict[str, str]] | None:
    """The ``uv run ... pytest`` command and environment for one tier; None (after a message) without uv."""
    uv = _uv_cmd()
    if uv is None:
        install = UV_INSTALL_WINDOWS if os.name == "nt" else UV_INSTALL_UNIX
        print(f"uv is not installed. Install it with: {install}", file=sys.stderr)
        return None
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(REPO / venv)}
    return [*uv, "run", "--locked", "--only-group", group, "pytest", *pytest_args], env


def _run_local(group: str, venv: str, pytest_args: list[str]) -> int:
    if (local := _local_cmd(group, venv, pytest_args)) is None:
        return 2
    cmd, env = local
    print(f"+ [{venv}] {shlex.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=REPO, env=env, check=False).returncode


def _shard_count(var: str) -> int | None:
    """``N`` from ``CA_UNIT_SHARDS`` / ``CA_HA_SHARDS``; None when unset or ``0``. Exits 2 on a bad value."""
    raw = os.environ.get(var, "").strip()
    if raw in ("", "0"):
        return None
    if not raw.isdigit():
        print(f"{var} must be a whole number of slices, got {raw!r}", file=sys.stderr)
        raise SystemExit(2)
    single = var[:-1]  # CA_UNIT_SHARDS -> CA_UNIT_SHARD
    if os.environ.get(single, "").strip():
        print(f"Set {var} (all slices at once) or {single} (one slice), not both", file=sys.stderr)
        raise SystemExit(2)
    return int(raw)


def _run_shards(tier: str, group: str, venv: str, total: int, pytest_args: list[str]) -> int:
    """``CA_UNIT_SHARDS`` / ``CA_HA_SHARDS``: every slice at once, one pytest process each, output prefixed and timed.

    Slice K gets ``--ca-shard K/N``, the same split as CI's ``CA_*_SHARD=K/N`` jobs
    (``tools/pytest_shard.py``), so a local slice runs exactly the tests of the matching CI job.

    With ``COVERAGE_FILE`` set (a ``--cov`` run), slice K writes ``$COVERAGE_FILE.K`` instead, so the slices do not
    overwrite one another, and the slices' data are combined into ``$COVERAGE_FILE`` at the end (Issue #1644).
    """
    if (local := _local_cmd(group, venv, ["--version"])) is None:
        return 2
    _, env = local
    # Sync the venv once up front so the slices do not all race to install it.
    if subprocess.run([*_uv_cmd(), "sync", "--locked", "--only-group", group], cwd=REPO, env=env).returncode:
        return 2
    lock = threading.Lock()
    codes: dict[int, int] = {}
    walls: dict[int, float] = {}

    cov_file = os.environ.get("COVERAGE_FILE", "").strip()

    def run(k: int) -> None:
        cmd, env = _local_cmd(group, venv, [*pytest_args, "--ca-shard", f"{k}/{total}"])
        if cov_file:
            env = {**env, "COVERAGE_FILE": f"{cov_file}.{k}"}
        start = time.monotonic()
        proc = subprocess.Popen(
            cmd, cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
        )
        for line in proc.stdout:
            with lock:
                print(f"[{k}/{total}] {line}", end="", flush=True)
        codes[k] = proc.wait()
        walls[k] = time.monotonic() - start

    print(f"+ [{venv}] {total} slices at once: pytest {shlex.join(pytest_args)} --ca-shard K/{total}", flush=True)
    start = time.monotonic()
    threads = [threading.Thread(target=run, args=(k,)) for k in range(1, total + 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print(f"\n{tier} tier in {total} slices: {time.monotonic() - start:.0f}s wall")
    for k in range(1, total + 1):
        print(f"  [{k}/{total}] {'passed' if codes[k] == 0 else f'FAILED (exit {codes[k]})'} in {walls[k]:.0f}s")
    if cov_file:
        parts = [f"{cov_file}.{k}" for k in range(1, total + 1) if (REPO / f"{cov_file}.{k}").is_file()]
        if parts:
            combine = [*_uv_cmd(), "run", "--locked", "--only-group", group, "coverage", "combine"]
            combine += [f"--data-file={cov_file}", *parts]
            print(f"+ [{venv}] {shlex.join(combine)}", flush=True)
            subprocess.run(combine, cwd=REPO, env=env, check=False)
    return next((c for c in codes.values() if c), 0)


def _ha_env_passthrough() -> dict[str, str]:
    """Env vars that steer the ha tier (see module docstring)."""
    return {k: os.environ[k] for k in ("CA_COMPONENT_ROOT",) if os.environ.get(k)}


def _worker_args(env_var: str = "CA_HA_WORKERS") -> list[str]:
    """``-n <workers>`` from an environment knob; unset or ``0`` means serial."""
    workers = os.environ.get(env_var, "").strip()
    return [] if workers in ("", "0") else ["-n", workers]


def _run_ha_in_wsl(pytest_args: list[str]) -> int:
    if shutil.which("wsl") is None:
        print(
            "The real-HA tier cannot run natively on Windows (Home Assistant imports the Unix-only "
            "'fcntl') and WSL is not available. Install WSL: wsl --install -d Ubuntu",
            file=sys.stderr,
        )
        return 2
    distro = os.environ.get("CA_WSL_DISTRO", "Ubuntu")
    probe = subprocess.run(["wsl", "-d", distro, "--", "true"], capture_output=True, check=False)
    if probe.returncode != 0:
        print(
            f"WSL distro '{distro}' is not usable (real Home Assistant needs Linux: it imports 'fcntl'). "
            "Install it with `wsl --install -d Ubuntu` or point CA_WSL_DISTRO at an existing distro.",
            file=sys.stderr,
        )
        return 2
    conv = subprocess.run(
        ["wsl", "-d", distro, "--", "wslpath", "-a", str(REPO).replace("\\", "/")],
        capture_output=True,
        text=True,
        check=False,
    )
    wsl_repo = conv.stdout.strip()
    if conv.returncode != 0 or not wsl_repo:
        print(f"Could not translate {REPO} with wslpath in distro '{distro}'.", file=sys.stderr)
        return 2
    exports = ""
    for key, value in _ha_env_passthrough().items():
        if key == "CA_COMPONENT_ROOT":
            tr = subprocess.run(
                ["wsl", "-d", distro, "--", "wslpath", "-a", value.replace("\\", "/")],
                capture_output=True,
                text=True,
                check=False,
            )
            value = tr.stdout.strip() or value
        exports += f"export {key}={shlex.quote(value)}; "
    script = (
        'export PATH="$HOME/.local/bin:$PATH"; '
        # Keep bytecode on the ext4 home: the /mnt/c mount is slow for pycache writes.
        'export PYTHONPYCACHEPREFIX="$HOME/.cache/climate-advisor/pycache"; '
        f"{exports}"
        "if ! command -v uv >/dev/null 2>&1; then "
        f'echo "uv is not installed in WSL. Install it with: {UV_INSTALL_UNIX}" >&2; exit 2; fi; '
        'export UV_PROJECT_ENVIRONMENT="$HOME/.cache/climate-advisor/venv-test-ha"; '
        f"cd {shlex.quote(wsl_repo)} && "
        f"uv run --locked --only-group test-ha pytest {shlex.join(pytest_args)}"
    )
    print(f"+ [wsl:{distro}] {script}", flush=True)
    return subprocess.run(["wsl", "-d", distro, "--", "bash", "-lc", script], check=False).returncode


def run_ha(extra: list[str]) -> int:
    # Default to the whole tier unless the caller named a test path or node id.
    targets = [] if any(a.startswith("tests_ha") or "::" in a for a in extra) else ["tests_ha/"]
    shards = _shard_count("CA_HA_SHARDS")
    shard = os.environ.get("CA_HA_SHARD", "").strip()
    args = [*HA_ARGS, *_worker_args(), *targets, *extra]
    if os.name == "nt":
        if shards:
            print("CA_HA_SHARDS is not supported on Windows (WSL); use CA_HA_WORKERS or CA_HA_SHARD.", file=sys.stderr)
            return 2
        return _run_ha_in_wsl([*args, *(["--ca-shard", shard] if shard else [])])
    env_extra = _ha_env_passthrough()
    if env_extra:
        os.environ.update(env_extra)
    if shards:
        return _run_shards("ha", "test-ha", ".venv-test-ha", shards, args)
    return _run_local("test-ha", ".venv-test-ha", [*args, *(["--ca-shard", shard] if shard else [])])


def run_unit(extra: list[str]) -> int:
    # Default to the whole suite unless the caller named a test path or node id.
    targets = [] if any(a.startswith("tests") or a.endswith(".py") or "::" in a for a in extra) else ["tests/"]
    args = [*targets, *UNIT_ARGS, *_worker_args("CA_UNIT_WORKERS"), *extra]
    if shards := _shard_count("CA_UNIT_SHARDS"):
        return _run_shards("unit", "test", ".venv-test", shards, args)
    shard = os.environ.get("CA_UNIT_SHARD", "").strip()
    return _run_local("test", ".venv-test", [*args, *(["--ca-shard", shard] if shard else [])])


def missing_test_paths(argv: list[str]) -> list[str]:
    """Test paths in ``argv`` that do not exist (Issue #1978).

    A path is an argument whose file part (before ``::``) starts with ``tests`` or ends in ``.py``, the same rule
    ``run_unit`` uses to spot a named target. With workers on, pytest-xdist drops pytest's own "file or directory
    not found" error and reports only "no tests ran", so the runner names the missing path itself.
    """
    missing = []
    for arg in argv:
        if arg.startswith("-"):
            continue
        path = arg.split("::", 1)[0]
        if (path.startswith("tests") or path.endswith(".py")) and not (REPO / path).exists():
            missing.append(arg)
    return missing


def run_check(argv: list[str]) -> int:
    """``check``: the CI pull-request gate, run locally (scripts/ci_check.py, manifest scripts/ci_checks.toml)."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ci_check  # noqa: PLC0415 (standard library only, loaded just for `check`)

    return ci_check.run_check(argv, _uv_cmd)


def main(argv: list[str]) -> int:
    if argv and argv[0] == "check":
        return run_check(argv[1:])
    tier = "all"
    if argv and argv[0] in TIERS:
        tier, argv = argv[0], argv[1:]
    if missing := missing_test_paths(argv):
        for arg in missing:
            print(f"Test path not found: {arg}", file=sys.stderr)
        return 4  # pytest's own exit code for a usage error
    codes: list[int] = []
    if tier in ("unit", "all"):
        codes.append(run_unit(argv))
    if tier in ("ha", "all"):
        codes.append(run_ha(argv))
    return next((c for c in codes if c), 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
