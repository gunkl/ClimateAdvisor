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


def test_the_scope_page_says_the_same():
    page = (_ROOT / "docs" / "scope-and-extensions.md").read_text(encoding="utf-8")
    assert "assistant helper" in page and "check_setup" in page and "excluded with a reason" in page
