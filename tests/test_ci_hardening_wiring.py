"""CI security hardening (2026-11-30 audit, group B): pin the workflow settings that keep untrusted text and tokens
apart, so removing one fails a test instead of passing CI silently.

Occupant first: nothing here changes a house. These are repository and CI guards: which Actions code runs, who can
start the write-capable Claude agent, which pull requests the fork check runs for, and that the validation script
never prints what it thinks is a secret.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from tools import validate

_ROOT = Path(__file__).resolve().parent.parent
_WF_DIR = _ROOT / ".github/workflows"
_WORKFLOWS = {p.name: p.read_text(encoding="utf-8") for p in sorted(_WF_DIR.glob("*.yml"))}


def _load(name: str) -> dict:
    return yaml.safe_load(_WORKFLOWS[name])


def _steps():
    for name, text in _WORKFLOWS.items():
        for job_id, job in (yaml.safe_load(text).get("jobs") or {}).items():
            for step in job.get("steps") or []:
                yield name, job_id, step


def test_every_action_is_pinned_to_a_full_commit_sha():
    """B1: a tag or branch can be moved to new code; a 40-character commit cannot. Local actions (./) are exempt."""
    unpinned = [
        f"{name}:{job}:{step['uses']}"
        for name, job, step in _steps()
        if "uses" in step
        and not step["uses"].startswith("./")
        and not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", step["uses"])
    ]
    assert unpinned == []


def test_every_checkout_drops_its_credentials():
    """B2: nothing in CI pushes through the checkout's token (claude-code-action sets its own; badges pushes from a
    fresh repository), so no clone keeps a token an agent or a later step could read."""
    kept = [
        f"{name}:{job}"
        for name, job, step in _steps()
        if str(step.get("uses", "")).startswith("actions/checkout@")
        and (step.get("with") or {}).get("persist-credentials") is not False
    ]
    assert kept == []


def test_the_token_exchange_test_workflow_is_gone():
    """B3: it minted an Anthropic token on every push."""
    assert "anthropic-wif-test.yml" not in _WORKFLOWS
    assert not any("anthropic-wif-test" in text for text in _WORKFLOWS.values())


def test_the_claude_assistant_starts_only_for_text_written_by_the_owner():
    """B4: both the actor and the author of the text that carries "@claude" must be the repository owner, for each
    event the workflow listens to."""
    cond = _load("claude.yml")["jobs"]["claude"]["if"]
    assert cond.lstrip().startswith("github.actor == github.repository_owner &&")
    for event, author in [
        ("issue_comment", "github.event.comment.user.login"),
        ("pull_request_review_comment", "github.event.comment.user.login"),
        ("pull_request_review", "github.event.review.user.login"),
        ("issues", "github.event.issue.user.login"),
    ]:
        clause = next(line for line in cond.splitlines() if f"github.event_name == '{event}'" in line)
        assert f"{author} == github.repository_owner" in clause, event
    wf = _load("claude.yml")
    events = set((wf.get("on") or wf.get(True)).keys())
    assert events == {"issue_comment", "pull_request_review_comment", "issues", "pull_request_review"}


def test_the_fork_submission_check_runs_only_for_pull_requests_into_main():
    """B6: pull_request_target runs the base branch's copy of the workflow; old branches carry older copies."""
    wf = _load("submission-check.yml")
    on = wf.get("on") or wf.get(True)
    assert on["pull_request_target"]["branches"] == ["main"]


def test_the_gitleaks_download_is_verified_and_retried():
    """B10: the binary is checked against its published SHA-256 before it runs, and a network blip is retried rather
    than failing the required lint job."""
    step = next(s for _, _, s in _steps() if s.get("name") == "Secret scan (gitleaks)")
    assert re.fullmatch(r"[0-9a-f]{64}", step["env"]["GITLEAKS_SHA256"])
    assert "sha256sum -c -" in step["run"] and "--retry" in step["run"]
    assert "--redact" in step["run"]


def test_the_secret_scan_never_prints_the_matched_text(tmp_path):
    """B10: tools/validate.py reports where a possible secret is, never the text itself."""
    planted = "token:" + "Q7v" * 10  # the scan flags a quoted string that names a token and is assigned
    (tmp_path / "mod.py").write_text(f'header = "{planted}"\n', encoding="utf-8")
    result = validate.check_secrets(str(tmp_path))
    assert result.warnings, "the planted value must be flagged"
    assert all(planted not in w and "Q7vQ7v" not in w for w in result.warnings)
    assert any("mod.py:1" in w for w in result.warnings)
