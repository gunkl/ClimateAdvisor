#!/usr/bin/env python3
"""No AI as a contributor: fail when a commit in a pull request is authored or co-authored by an AI (claude.md).

GitHub lists every commit author, committer and ``Co-Authored-By:`` name as a contributor. The owner's rule
(2026-12-22) is that only people, or a generic CI bot (``github-actions[bot]``, ``dependabot[bot]``), appear there:
"claude" became a listed contributor through merge commits made under a container's default identity
``Claude <noreply@anthropic.com>``, automated jobs committing as ``claude[bot]`` and one ``Co-Authored-By`` trailer.

The check reads only the commits in ``BASE..HEAD`` (a pull request's own commits, merges included), never all of
``main``: past history keeps such commits by the owner's decision. A commit fails when its author or committer name or
email, or the value of a ``Co-Authored-By:`` line in its message, contains one of ``AI_PATTERNS`` (case-insensitive),
unless the identity is one of ``ALLOWED_BOTS``. A ``Co-Authored-By`` naming a person passes.

Usage::

    python tools/check_commit_identity.py --base origin/main [--head HEAD]

Exit 0: every commit passes. Exit 1: the failing commits, each with how to fix it. Exit 2: git could not read the range.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass

AI_PATTERNS = ("claude", "anthropic", "copilot", "openai", "chatgpt", "codex", "gemini", "cursor")
# Generic automation identities that may author or commit (names, lowercase). They match no pattern today; listing
# them keeps them allowed if a broader pattern is ever added.
ALLOWED_BOTS = frozenset({"github-actions[bot]", "dependabot[bot]"})

_FIELD, _RECORD = "\x1f", "\x1e"
_TRAILER = re.compile(r"^\s*co-authored-by\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_NAME_EMAIL = re.compile(r"^(.*?)\s*<([^>]*)>$")


@dataclass(frozen=True)
class Commit:
    sha: str
    author: tuple[str, str]
    committer: tuple[str, str]
    message: str

    @property
    def subject(self) -> str:
        return self.message.splitlines()[0] if self.message else ""


def looks_like_ai(name: str, email: str) -> bool:
    """True when ``name``/``email`` contain an AI pattern and are not an allowed CI bot."""
    if name.strip().lower() in ALLOWED_BOTS:
        return False
    text = f"{name} {email}".lower()
    return any(p in text for p in AI_PATTERNS)


def _split_identity(value: str) -> tuple[str, str]:
    m = _NAME_EMAIL.match(value.strip())
    return (m.group(1), m.group(2)) if m else (value.strip(), "")


def read_commits(base: str, head: str, cwd: str | None = None) -> list[Commit]:
    """Every commit in ``base..head`` (merges included), oldest first. Raises ``RuntimeError`` if git fails."""
    fmt = _FIELD.join(("%H", "%an", "%ae", "%cn", "%ce", "%B")) + _RECORD
    proc = subprocess.run(
        ["git", "log", "--reverse", f"--format={fmt}", f"{base}..{head}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git log {base}..{head} failed")
    commits = []
    for record in proc.stdout.split(_RECORD):
        record = record.lstrip("\n")
        if not record:
            continue
        sha, an, ae, cn, ce, body = record.split(_FIELD, 5)
        commits.append(Commit(sha, (an, ae), (cn, ce), body.strip()))
    return commits


def problems(commit: Commit) -> list[str]:
    """Plain-English reasons ``commit`` credits an AI as a contributor (empty when it passes)."""
    out = []
    for role, (name, email) in (("author", commit.author), ("committer", commit.committer)):
        if looks_like_ai(name, email):
            out.append(
                f'its {role} is "{name} <{email}>", an AI identity. Fix: set your own identity '
                "(git config user.name / user.email) and re-create the commit with "
                "`git commit --amend --no-edit --reset-author` (the last commit), or "
                "`git rebase -r <base> --exec 'git commit --amend --no-edit --reset-author'` "
                "(older commits and merges)."
            )
    for value in _TRAILER.findall(commit.message):
        if looks_like_ai(*_split_identity(value)):
            out.append(
                f'its message has the trailer "Co-Authored-By: {value}". Fix: remove that line with '
                "`git commit --amend` (the last commit) or by rewording the commit in "
                "`git rebase -r -i <base>` (older commits)."
            )
    return out


def check(base: str, head: str, cwd: str | None = None) -> tuple[int, list[str]]:
    """Return (number of commits read, report lines for failing commits)."""
    commits = read_commits(base, head, cwd)
    lines = []
    for commit in commits:
        for reason in problems(commit):
            lines.append(f"Commit {commit.sha[:12]} ({commit.subject!r}): {reason}")
    return len(commits), lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", required=True, help="the pull request's base commit or branch")
    ap.add_argument("--head", default="HEAD", help="the pull request's head commit (default HEAD)")
    ns = ap.parse_args(argv)
    try:
        count, lines = check(ns.base, ns.head)
    except RuntimeError as exc:
        print(f"Could not read the commits {ns.base}..{ns.head}: {exc}", file=sys.stderr)
        return 2
    if lines:
        print(f"{len(lines)} problem(s) in {count} commit(s) of {ns.base}..{ns.head}.")
        print("This project credits no AI as a contributor: commits are authored and committed by a person (or")
        print("github-actions[bot] / dependabot[bot]) and carry no Co-Authored-By line naming an AI (claude.md).")
        print("PR descriptions and comments may still say they were generated by Claude Code.\n")
        for line in lines:
            print(f"- {line}")
        return 1
    print(f"OK: no AI author, committer or Co-Authored-By in {count} commit(s) of {ns.base}..{ns.head}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
