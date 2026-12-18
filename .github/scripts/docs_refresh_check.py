"""Nightly docs refresh: is there a release (or pre-release) the docs have not caught up with yet?

The marker ``docs/docs-refresh.json`` names the last release the README, docs and screenshots were refreshed for
(``covered_release``). This script finds the newest published release or pre-release (drafts are ignored) and says
whether a refresh should run: only when that release is newer than the marker and no refresh PR for it is already
open (branch ``docs/refresh-<tag>``). Otherwise the nightly job does nothing.

Writes ``should_run``, ``tag`` and ``previous`` to $GITHUB_OUTPUT (and prints them). Inputs (environment): GH_TOKEN,
GH_REPO; FORCE_TAG (workflow_dispatch: refresh for this tag even when covered). Standard library plus the gh CLI.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

MARKER = Path("docs/docs-refresh.json")
BRANCH_PREFIX = "docs/refresh-"


def newest_release(releases: list[dict]) -> dict | None:
    """The newest published release or pre-release (drafts and unpublished ones ignored)."""
    published = [r for r in releases if not r.get("draft") and r.get("published_at")]
    return max(published, key=lambda r: r["published_at"], default=None)


def decide(releases: list[dict], covered: str | None, open_branches: set[str], force_tag: str = "") -> dict:
    """``{"should_run": bool, "tag": str, "previous": str, "reason": str}``."""
    previous = covered or ""
    if force_tag:
        return {"should_run": True, "tag": force_tag, "previous": previous, "reason": "forced"}
    newest = newest_release(releases)
    if newest is None:
        return {"should_run": False, "tag": "", "previous": previous, "reason": "no published release"}
    tag = newest["tag_name"]
    if tag == covered:
        return {
            "should_run": False,
            "tag": tag,
            "previous": previous,
            "reason": "docs already cover the newest release",
        }
    if BRANCH_PREFIX + tag in open_branches:
        return {"should_run": False, "tag": tag, "previous": previous, "reason": "a refresh PR for it is already open"}
    return {"should_run": True, "tag": tag, "previous": previous, "reason": "new release since the last refresh"}


def _gh_json(*args: str) -> list[dict]:
    out = subprocess.run(["gh", "api", *args], check=True, capture_output=True, text=True).stdout  # noqa: S603, S607
    return json.loads(out or "[]")


def main() -> int:
    repo = os.environ["GH_REPO"]
    covered = json.loads(MARKER.read_text(encoding="utf-8")).get("covered_release") if MARKER.is_file() else None
    releases = _gh_json(f"repos/{repo}/releases?per_page=30")
    pulls = _gh_json(f"repos/{repo}/pulls?state=open&per_page=100")
    open_branches = {p.get("head", {}).get("ref", "") for p in pulls}
    result = decide(releases, covered, open_branches, os.environ.get("FORCE_TAG", "").strip())
    lines = [
        f"should_run={'true' if result['should_run'] else 'false'}",
        f"tag={result['tag']}",
        f"previous={result['previous']}",
    ]
    print("\n".join(lines) + f"\nreason: {result['reason']}")  # noqa: T201
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
