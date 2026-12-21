"""Run gitleaks over exactly the files CI's fresh checkout would hold (Issue #1971).

CI scans a clean checkout: the files git tracks. ``gitleaks dir .`` run in a working tree also scans what git ignores
(``.deploy.env``, ``.pytest_cache``, ``reports/``, virtual environments), which CI never has, so a local run would fail
on files that are not in the repository. This copies the tracked files plus the untracked files that are not ignored
(``git ls-files -co --exclude-standard``: what a commit of the whole tree would add) into a temporary directory and
runs the same command CI runs there, from the root of the copy, with this repository's ``.gitleaks.toml``::

    gitleaks dir . --config .gitleaks.toml --redact --no-banner --exit-code 1

Standard library only. Exit code: gitleaks' own (0 clean, 1 leaks found), 2 when git or gitleaks cannot be run.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def ci_visible_files(repo: Path, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> list[str]:
    """Repo-relative paths of the tracked files plus the untracked, not-ignored ones, without duplicates."""
    proc = run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=repo, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    names = proc.stdout.decode("utf-8").split("\0")
    return sorted({n for n in names if n})


def stage(repo: Path, dest: Path, files: Sequence[str]) -> int:
    """Copy ``files`` into ``dest`` keeping their relative paths; skip any that no longer exist. Returns the count."""
    copied = 0
    for rel in files:
        src = repo / rel
        if src.is_symlink() or not src.is_file():  # deleted in the working tree, a submodule, or a link
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        copied += 1
    return copied


def main(
    argv: Sequence[str] | None = None,
    *,
    repo: Path = REPO,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=".gitleaks.toml", help="gitleaks config, relative to the repository root")
    args = parser.parse_args(argv)

    exe = which("gitleaks")
    if exe is None:
        print("gitleaks not found on PATH", file=sys.stderr)
        return 2
    config = (repo / args.config).resolve()
    try:
        files = ci_visible_files(repo, run)
    except (OSError, RuntimeError) as exc:
        print(f"cannot list the files git would commit: {exc}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="ca-gitleaks-") as tmp:
        count = stage(repo, Path(tmp), files)
        print(f"gitleaks: scanning {count} files (tracked plus untracked, not ignored), as CI's checkout would hold")
        cmd = [exe, "dir", ".", "--config", str(config), "--redact", "--no-banner", "--exit-code", "1"]
        return run(cmd, cwd=tmp, check=False, env=os.environ.copy()).returncode


if __name__ == "__main__":
    sys.exit(main())
