"""Issue #1864: the submission check flags a feature PR that adds a setting, repair notice or setup warning without
Home Assistant's assistant helper covering it (``check_setup`` / ``explain_setting`` in ``assistant_helper.py``)."""

from __future__ import annotations

from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parent.parent


def _prompt() -> str:
    wf = yaml.safe_load((_ROOT / ".github/workflows/submission-check.yml").read_text(encoding="utf-8"))
    step = next(s for s in wf["jobs"]["ai-review"]["steps"] if "claude-code-action" in s.get("uses", ""))
    return step["with"]["prompt"]


def test_the_prompt_asks_for_assistant_helper_coverage_on_pull_requests():
    prompt = _prompt()
    assert (_ROOT / "custom_components" / "climate_advisor" / "assistant_helper.py").is_file()
    for needle in (
        "custom_components/climate_advisor/assistant_helper.py",
        "check_setup / explain_setting",
        "excluded with a reason",
        "repair",
        "setup warning",
        '"for_maintainer"',
        "Assistant helper:",
        "Issue #1864",
    ):
        assert needle in prompt, needle
    assert "${{" not in prompt


def test_the_prompt_asks_for_a_guide_and_a_describe_field_for_new_features():
    """Issue #1943: a new feature, entity, service or live state needs a feature guide and, for a live state, a
    describe_zone field, or an exclusion with a reason."""
    prompt = _prompt()
    for needle in (
        "FEATURE_GUIDES",
        "describe_zone field",
        "services.yaml",
        'strings.json "entity"',
        "live state",
        "Issue #1943",
    ):
        assert needle in prompt, needle


def test_the_pr_template_and_claude_md_say_the_same():
    template = (_ROOT / ".github" / "pull_request_template.md").read_text(encoding="utf-8")
    line = next(t for t in template.splitlines() if "Assistant helper" in t)
    assert "FEATURE_GUIDES" in line and "describe_zone" in line and "live state" in line and "excluded" in line
    rules = (_ROOT / "claude.md").read_text(encoding="utf-8")
    assert "also gets a `describe_zone` field" in rules and "assistant_refresh_gate.py" in rules


def test_the_scope_page_says_the_same():
    page = (_ROOT / "docs" / "scope-and-extensions.md").read_text(encoding="utf-8")
    assert "assistant helper" in page and "check_setup" in page and "excluded with a reason" in page
