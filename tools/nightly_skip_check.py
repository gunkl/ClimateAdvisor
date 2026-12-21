#!/usr/bin/env python3
"""Should tonight's timezone / unit run happen? Not when ``main`` is unchanged since its last green run (Issue #1970).

The nightly timezone / unit workflow (``.github/workflows/nightly-tz-unit.yml``) runs the whole unit tier in three
zone/unit combinations. Its answer depends only on the code, so a night after which ``main`` is the same commit the
last successful run tested would repeat that answer for nothing: it is skipped, successfully, with one clear log line.
A manual run (``workflow_dispatch``) always runs.

Reads from the environment (set by the workflow):

* ``EVENT_NAME``      ``schedule`` or ``workflow_dispatch``.
* ``GH_REPO``         ``owner/name``.
* ``WORKFLOW_FILE``   the workflow's file name, e.g. ``nightly-tz-unit.yml``.
* ``GH_TOKEN``        the job's ``GITHUB_TOKEN`` (``actions: read``), used by ``gh``.
* ``GITHUB_OUTPUT``   where ``run=true|false`` is written.

The comparison is main's HEAD against the ``head_sha`` of the last successful run of this workflow on ``main``. A run
that skipped itself is also a successful run of the same commit, so a quiet week stays skipped until a commit lands.
If either value cannot be read the run goes ahead: a nightly that fails to decide must test, not stay silent.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable

Runner = Callable[[list[str]], str]


def _gh(args: list[str]) -> str:
    """Run ``gh`` and return its stdout; raises ``subprocess.CalledProcessError`` on a failure."""
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=True).stdout.strip()


def decide(event: str, repo: str, workflow: str, gh: Runner = _gh) -> tuple[bool, str]:
    """``(run, message)``: whether tonight's run should happen, and the one log line saying why."""
    if event == "workflow_dispatch":
        return True, "Running: started by hand (workflow_dispatch always runs)."
    try:
        head = gh(["api", f"repos/{repo}/commits/main", "--jq", ".sha"])
        last = gh(
            [
                "api",
                f"repos/{repo}/actions/workflows/{workflow}/runs?branch=main&status=success&per_page=1",
                "--jq",
                ".workflow_runs[0].head_sha // empty",
            ]
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        return True, f"Running: could not read main's HEAD or the last successful run ({exc}); testing to be safe."
    if not head:
        return True, "Running: main's HEAD commit could not be read; testing to be safe."
    if not last:
        return True, f"Running: no successful run of {workflow} on main yet; main is at {head[:12]}."
    if head == last:
        return False, (
            f"Skipping: main is still at {head[:12]}, the commit the last successful run of {workflow} tested. "
            "Nothing changed, so tonight's result would be the same."
        )
    return True, f"Running: main moved from {last[:12]} (last successful run) to {head[:12]}."


def main() -> int:
    run, message = decide(
        os.environ.get("EVENT_NAME", ""),
        os.environ.get("GH_REPO", ""),
        os.environ.get("WORKFLOW_FILE", ""),
    )
    print(message)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"run={'true' if run else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
