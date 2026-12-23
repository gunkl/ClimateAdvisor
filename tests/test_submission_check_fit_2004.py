"""Issues #2004 / #2008: the automatic reply answers what the person wants, and never repeats a workaround they use."""

from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[1]


def _flat(path: str) -> str:
    return " ".join((_ROOT / path).read_text(encoding="utf-8").split())


def test_the_prompt_answers_the_need_and_not_a_keyword():
    wf = yaml.safe_load((_ROOT / ".github/workflows/submission-check.yml").read_text(encoding="utf-8"))
    step = next(s for s in wf["jobs"]["ai-review"]["steps"] if "claude-code-action" in s.get("uses", ""))
    prompt = " ".join(step["with"]["prompt"].split())
    for needle in (
        "Answer the result the person wants at home, not a keyword",
        "Never suggest a workaround they say they already use",
        "When they say a suggestion doesn't fit, believe them",
        "Never repurpose a setting that means something else",
        "give the corrected one",
    ):
        assert needle in prompt, needle


def test_the_scope_page_knows_temperatures_can_follow_a_schedule():
    page = _flat("docs/scope-and-extensions.md")
    schedules = page[page.index("- **Schedules:**") : page.index("- **Costing:**")]
    assert "temperatures are entities too" in schedules
    assert "**Comfort periods (#2004):**" in schedules and "**Planned (#2008), not built yet:**" in schedules
    docs = _flat("docs/configuration-options.md")
    for heading in ("Wake-up time and Bedtime as entities", "Different temperatures through the day"):
        assert heading in schedules and heading in docs
