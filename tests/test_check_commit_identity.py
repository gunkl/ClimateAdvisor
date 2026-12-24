"""No AI as a contributor (claude.md, owner rule 2026-12-22): ``tools/check_commit_identity.py`` and its wiring.

Each case builds a throwaway git repository, adds commits on a branch off ``main`` and runs the check over
``main..branch``, the range a pull request has.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tools import check_commit_identity as cci

_ROOT = Path(__file__).resolve().parents[1]
HUMAN = ("David S.", "gunkl@users.noreply.github.com")
CLAUDE = ("Claude", "noreply@anthropic.com")
CLAUDE_BOT = ("claude[bot]", "41898282+claude[bot]@users.noreply.github.com")
ACTIONS_BOT = ("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com")
DEPENDABOT = ("dependabot[bot]", "49699333+dependabot[bot]@users.noreply.github.com")


def _git(repo: Path, *args: str, ident: tuple[str, str] = HUMAN) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": ident[0],
        "GIT_AUTHOR_EMAIL": ident[1],
        "GIT_COMMITTER_NAME": ident[0],
        "GIT_COMMITTER_EMAIL": ident[1],
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    proc = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
    # past history on main keeps an AI commit (owner decision: no rewrite); the PR range must not see it
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "old merge", ident=CLAUDE)
    _git(tmp_path, "checkout", "-q", "-b", "pr")
    return tmp_path


def _commit(repo: Path, message: str, ident: tuple[str, str] = HUMAN) -> None:
    _git(repo, "commit", "-q", "--allow-empty", "-m", message, ident=ident)


def _run(repo: Path) -> tuple[int, list[str]]:
    return cci.check("main", "pr", cwd=str(repo))


def test_human_commit_passes_and_main_history_is_not_read(repo):
    _commit(repo, "Fix #1: a human change")
    count, lines = _run(repo)
    assert (count, lines) == (1, [])  # only the PR's commit; the old AI commit on main is outside the range


def test_merge_commit_made_under_claude_identity_fails(repo):
    _git(repo, "checkout", "-q", "-b", "side", "main")
    _commit(repo, "side change")
    _git(repo, "checkout", "-q", "pr")
    _commit(repo, "pr change")
    _git(repo, "merge", "-q", "--no-ff", "side", "-m", "Merge side", ident=CLAUDE)
    count, lines = _run(repo)
    assert count == 3  # side, pr and the merge: merge commits are read too
    assert len(lines) == 2  # author and committer of the merge
    assert all("'Merge side'" in line and "noreply@anthropic.com" in line for line in lines)
    assert "--reset-author" in lines[0]


def test_claude_bot_author_fails_even_with_a_human_committer(repo):
    _git(repo, "commit", "-q", "--allow-empty", "-m", "Docs refresh", f"--author={CLAUDE_BOT[0]} <{CLAUDE_BOT[1]}>")
    _, lines = _run(repo)
    assert len(lines) == 1 and "its author is" in lines[0] and "claude[bot]" in lines[0]


@pytest.mark.parametrize("ident", [ACTIONS_BOT, DEPENDABOT], ids=["github-actions", "dependabot"])
def test_generic_ci_bots_pass(repo, ident):
    _commit(repo, "Bump something", ident=ident)
    assert _run(repo)[1] == []


def test_co_authored_by_claude_fails(repo):
    _commit(repo, "Fix #2: change\n\nCo-Authored-By: Claude Opus <noreply@anthropic.com>")
    _, lines = _run(repo)
    assert len(lines) == 1 and "Co-Authored-By: Claude Opus <noreply@anthropic.com>" in lines[0]
    assert "remove that line" in lines[0]


def test_co_authored_by_lowercase_copilot_fails(repo):
    _commit(repo, "Fix #3\n\nco-authored-by: Copilot <175728472+Copilot@users.noreply.github.com>")
    assert len(_run(repo)[1]) == 1


def test_co_authored_by_a_human_passes(repo):
    _commit(repo, "Fix #4: pair work\n\nCo-Authored-By: Jane Doe <jane@example.com>")
    assert _run(repo)[1] == []


def test_main_exit_codes(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    _commit(repo, "ok")
    assert cci.main(["--base", "main", "--head", "pr"]) == 0
    _commit(repo, "bad", ident=CLAUDE)
    assert cci.main(["--base", "main", "--head", "pr"]) == 1
    out = capsys.readouterr().out
    assert "credits no AI as a contributor" in out and "Commit " in out
    assert cci.main(["--base", "no-such-ref", "--head", "pr"]) == 2


@pytest.mark.parametrize(
    ("name", "email", "expected"),
    [
        ("David S.", "gunkl@users.noreply.github.com", False),
        ("Claude", "noreply@anthropic.com", True),
        ("someone", "x@openai.com", True),
        ("Cursor Agent", "cursoragent@cursor.com", True),
        ("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com", False),
    ],
)
def test_looks_like_ai(name, email, expected):
    assert cci.looks_like_ai(name, email) is expected


# -- the wiring ------------------------------------------------------------------------------------------------------


def _workflow(name: str) -> dict:
    return yaml.safe_load((_ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def test_every_claude_code_action_step_commits_as_github_actions_bot():
    """claude-code-action's default bot_name is claude[bot]; every use overrides it so no commit names Claude."""
    found = 0
    for path in sorted((_ROOT / ".github/workflows").glob("*.yml")):
        for job in _workflow(path.name)["jobs"].values():
            for step in job.get("steps", []):
                if "anthropics/claude-code-action" in step.get("uses", ""):
                    found += 1
                    assert step["with"]["bot_name"] == "github-actions[bot]", path.name
                    assert str(step["with"]["bot_id"]) == "41898282", path.name
    assert found >= 3


def test_validate_runs_the_check_on_the_pull_request_range():
    steps = _workflow("validate.yml")["jobs"]["isolated"]["steps"]
    checkout = steps[0]
    assert checkout["with"]["fetch-depth"] == 0
    step = next(s for s in steps if "check_commit_identity.py" in s.get("run", ""))
    assert step["if"] == "github.event_name == 'pull_request'"
    assert "github.event.pull_request.base.sha" in step["run"] and "github.event.pull_request.head.sha" in step["run"]
