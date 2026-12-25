"""Issue #1864: the PR template, claude.md and the scope page ask how the assistant helper covers a change."""

from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


def test_the_pr_template_and_claude_md_say_the_same():
    template = (_ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    line = next(t for t in template.splitlines() if "Assistant helper" in t)
    assert "FEATURE_GUIDES" in line and "describe_zone" in line and "live state" in line and "excluded" in line
    rules = (_ROOT / "claude.md").read_text(encoding="utf-8")
    assert "also gets a `describe_zone` field" in rules


def test_the_scope_page_says_the_same():
    page = (_ROOT / "docs" / "scope-and-extensions.md").read_text(encoding="utf-8")
    assert "assistant helper" in page and "check_setup" in page and "excluded with a reason" in page
