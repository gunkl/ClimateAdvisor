"""Issues #2004 / #2008: the scope page knows that temperatures can follow a schedule."""

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def _flat(path: str) -> str:
    return " ".join((_ROOT / path).read_text(encoding="utf-8").split())


def test_the_scope_page_knows_temperatures_can_follow_a_schedule():
    page = _flat("docs/scope-and-extensions.md")
    schedules = page[page.index("- **Schedules:**") : page.index("- **Costing:**")]
    assert "temperatures are entities too" in schedules
    assert "**Comfort periods (#2004):**" in schedules and "**Awake Schedule (#2008):**" in schedules
    docs = _flat("docs/configuration-options.md")
    for heading in ("Wake-up time and Bedtime as entities", "Different temperatures through the day"):
        assert heading in schedules and heading in docs
