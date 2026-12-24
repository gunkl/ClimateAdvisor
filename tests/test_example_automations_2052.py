"""Issue #2052: the assistant gives a working example automation for features the home's own automations finish.

Occupant view: someone with an ERV asks Home Assistant's assistant "How do I set up my ERV?". They used to hear which
settings to pick and that a sensor turns on, and had to rely on what their AI model made up for the automation. Now the
answer holds the documentation's own example, with their zone's entity ids filled in.

These guards keep it that way: a documentation section with an example automation that no guide returns, a guide that
sends people to their own automations without giving one, and an example that differs from the documentation all fail,
and say what to add. (The name of this file leaves out the word "assistant" on purpose: the release-time refresh job
may change tests with that word by itself.)
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from custom_components.climate_advisor import assistant_helper as ah
from custom_components.climate_advisor import guide_examples as ge
from tools.assistant_coverage import _flatten

ROOT = Path(__file__).resolve().parent.parent
PKG = "custom_components/climate_advisor"
STRINGS = json.loads((ROOT / PKG / "strings.json").read_text(encoding="utf-8"))
TEXTS = _flatten(STRINGS, ah.DOMAIN_PREFIX.rstrip("."), {})
EXAMPLES = [(guide_id, example) for guide_id, found in ge.GUIDE_EXAMPLES.items() for example in found]
IDS = [f"{guide_id}-{n}" for n, (guide_id, _) in enumerate(EXAMPLES)]


def _slug(heading: str) -> str:
    """GitHub's heading anchor (as in test_assistant_guides_1943.py)."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def _doc_blocks() -> dict[str, list[str]]:
    """Each section of the configuration page (its anchor) with the YAML blocks printed directly in it."""
    out: dict[str, list[str]] = {}
    anchor, block = "", None
    for line in (ROOT / ah.CONFIG_DOC).read_text(encoding="utf-8").splitlines(keepends=True):
        if block is not None:
            if line.startswith("```"):
                out[anchor].append("".join(block))
                block = None
            else:
                block.append(line)
        elif line.strip() == "```yaml":
            block = []
        elif heading := re.match(r"#{2,4} (.+)", line):
            anchor = _slug(heading.group(1))
            out[anchor] = []
    return out


def _is_automation(text: str) -> bool:
    """An automation, a script or an action; not a dashboard card or a template sensor."""
    body = yaml.safe_load(text)
    return isinstance(body, dict) and bool({"automation", "script", "action", "actions"} & set(body))


def _is_template(text: str) -> bool:
    """Template sensors with the helpers that add them up, for the costs (Issue #2066)."""
    body = yaml.safe_load(text)
    return isinstance(body, dict) and "template" in body


def _made_by(text: str) -> set[str]:
    """The entities a template example creates and then reads itself."""
    body = yaml.safe_load(text)
    rows = [row for block in body.get("template", []) for row in block.get("sensor", [])] + body.get("sensor", [])
    return {f"sensor.{_slug(row['name']).replace('-', '_')}" for row in rows}


def _doc_values(example: ge.GuideExample) -> dict[str, str]:
    """The values the documentation prints: a zone titled "Living Room" with a room "Office"."""
    values = {ge.ENTRY_ID: "YOUR_ZONE", ge.ROOM_DEMAND: "sensor.living_room_office_comfort_demand"}
    for value in set(example.zone_values) - set(values):
        platform, _, key = value.partition(".")
        name = STRINGS["entity"][platform][key]["name"].lower()
        values[value] = f"{platform}.living_room_{re.sub(r'[^a-z0-9]+', '_', name)}"
    return values


# --------------------------------------------------------------------------------------------------------------------
# The guards
# --------------------------------------------------------------------------------------------------------------------


def test_every_example_automation_in_the_docs_is_in_a_guide():
    sections = {anchor for anchor, blocks in _doc_blocks().items() if any(map(_is_automation, blocks))}
    assert "outdoor-air-ventilation-recommended" in sections and "arrival-window" in sections  # the scan works
    missing = sections - {example.doc for _, example in EXAMPLES} - set(ge.EXAMPLE_EXCLUDED_SECTIONS)
    assert not missing, (
        f"Sections of {ah.CONFIG_DOC} with an example automation the assistant does not give: {sorted(missing)}. Add "
        f"it to GUIDE_EXAMPLES in {PKG}/guide_examples.py under the section's feature guide, or the section to "
        "EXAMPLE_EXCLUDED_SECTIONS with the reason."
    )
    assert not set(ge.EXAMPLE_EXCLUDED_SECTIONS) - sections, "stale exclusion"


def _mentions_automations(guide: ah.FeatureGuide) -> bool:
    """The guide sends people to an automation of their own (the zone's "Automation switch" has a capital A)."""
    text = " ".join([guide.summary, *guide.needs, *(step.note for step in guide.steps)])
    return bool(re.search(r"\bautomations?\b", text))


def test_every_guide_that_points_at_your_own_automations_has_an_example():
    pointing = {guide_id for guide_id, guide in ah.FEATURE_GUIDES.items() if _mentions_automations(guide)}
    assert {"room_steering", "heating_demand", "whole_house_fan"} <= pointing  # the scan works
    assert "automation_switch" not in pointing
    missing = pointing - set(ge.GUIDE_EXAMPLES) - set(ge.EXAMPLE_EXCLUDED_GUIDES)
    assert not missing, (
        f"Guides that leave part of the work to people's own automations and give no example: {sorted(missing)}. Print "
        f"one in the feature's section of {ah.CONFIG_DOC} and add it to GUIDE_EXAMPLES in {PKG}/guide_examples.py, or "
        "add the guide to EXAMPLE_EXCLUDED_GUIDES with the reason."
    )
    assert not set(ge.EXAMPLE_EXCLUDED_GUIDES) - pointing, "stale exclusion"


@pytest.mark.parametrize(("guide_id", "example"), EXAMPLES, ids=IDS)
def test_the_docs_print_exactly_the_guides_example(guide_id, example):
    printed = _doc_blocks()
    assert example.doc in printed, f"{example.doc} is not a section of {ah.CONFIG_DOC}"
    text = ge.render(example, _doc_values(example), "fahrenheit")
    assert text in printed[example.doc], (
        f"The {guide_id} example and {ah.CONFIG_DOC}#{example.doc} differ. Change both; the documentation should print:"
        f"\n{text}"
    )


def test_exclusions_give_a_reason_and_do_not_hide_an_example():
    assert set(ge.GUIDE_EXAMPLES) | set(ge.EXAMPLE_EXCLUDED_GUIDES) <= set(ah.FEATURE_GUIDES)
    assert not set(ge.GUIDE_EXAMPLES) & set(ge.EXAMPLE_EXCLUDED_GUIDES)
    assert not {example.doc for _, example in EXAMPLES} & set(ge.EXAMPLE_EXCLUDED_SECTIONS)
    for reasons in (ge.EXAMPLE_EXCLUDED_GUIDES, ge.EXAMPLE_EXCLUDED_SECTIONS):
        assert all(reason.strip() for reason in reasons.values())


@pytest.mark.parametrize(("guide_id", "example"), EXAMPLES, ids=IDS)
def test_every_entity_is_the_zones_own_or_a_clear_placeholder(guide_id, example):
    """What a zone fills in is an entity its guide lists; every other id says "your_" and is explained."""
    entities = set(example.zone_values) - {ge.ENTRY_ID, ge.ROOM_DEMAND}
    assert entities <= set(ah.FEATURE_GUIDES[guide_id].entities)
    text = ge.render(example, {}, "fahrenheit")
    assert "[[" not in text and (_is_automation(text) or _is_template(text))
    domains = "|".join({v.partition(".")[0] for v in (*example.yours, *entities)} | {"sensor", "binary_sensor"})
    used = set(re.findall(rf"\b(?:{domains})\.(?!turn_|set_|select_|open_|close_)[a-z]\w+", text))
    zone_own = {v for v in used if v.partition(".")[2].startswith("your_zone_")}
    assert used - zone_own - _made_by(text) == set(example.yours)
    assert all(v.partition(".")[2].startswith("your_") for v in example.yours)


# --------------------------------------------------------------------------------------------------------------------
# What the assistant answers
# --------------------------------------------------------------------------------------------------------------------

ERV = "binary_sensor.ventilation_recommended"


def _answer(question: str, zones=(), entity_ids=None) -> dict:
    found = ah.resolve_query(question, TEXTS)
    assert found.kind == "feature", (question, found)
    return ah.guide_answer(found.items[0], TEXTS, zones, entity_ids)


def test_how_do_i_set_up_my_erv_gives_the_bypass_automation_with_the_zones_own_sensor():
    ids = {"Upstairs": {}, "Home": {ERV: "binary_sensor.home_fresh_air"}}
    out = _answer("How do I set up my ERV?", [("Upstairs", {}), ("Home", {})], ids)
    assert out["feature"] == "ventilator"
    (example,) = out["example_automations"]
    assert example["filled_in_for_zone"] == "Home"  # the zone that has the sensor, not the first one
    (automation,) = yaml.safe_load(example["yaml"])["automation"]
    assert automation["triggers"][0]["entity_id"] == "binary_sensor.home_fresh_air"
    assert automation["actions"][0]["target"]["entity_id"] == "switch.your_erv_bypass"
    assert list(example["replace_with_your_own"]) == ["switch.your_erv_bypass"]
    assert "not_in_this_zone_yet" not in example and "code block" in out["how_to_use_the_examples"]


def test_before_the_feature_is_set_up_the_missing_sensor_is_named():
    (example,) = _answer("How do I set up my ERV?", [("Home", {})], {"Home": {}})["example_automations"]
    assert "filled_in_for_zone" not in example
    assert "binary_sensor.your_zone_ventilation_recommended" in example["yaml"]
    (missing,) = example["not_in_this_zone_yet"].items()
    assert (
        missing[0] in example["yaml"]
        and STRINGS["entity"]["binary_sensor"]["ventilation_recommended"]["name"] in (missing[1])
    )


@pytest.mark.parametrize(
    "question", ["How do I set up smart vents?", "How do I control my smart vents?", "smart vents", "damper"]
)
def test_a_smart_vents_question_gives_the_damper_and_the_vent_automation(question):
    ids = {"Home": {ge.ROOM_DEMAND: "sensor.home_office_comfort_demand"}}
    damper, vent = _answer(question, [("Home", {})], ids)["example_automations"]
    assert "cover.close_cover" in damper["yaml"] and "filled_in_for_zone" not in damper
    assert "cover.set_cover_position" in vent["yaml"] and vent["yaml"].count("sensor.home_office_comfort_demand") == 4
    assert vent["filled_in_for_zone"] == "Home" and "not_in_this_zone_yet" not in vent


def test_temperatures_are_in_the_zones_unit():
    def naps(unit: str) -> str:
        return _answer("temperatures", [("Home", {"temp_unit": unit})])["example_automations"][0]["yaml"]

    assert "{{ 71 if" in naps("fahrenheit") and "else 68 }}" in naps("fahrenheit")
    assert "{{ 21.5 if" in naps("celsius") and "else 20 }}" in naps("celsius")


def test_a_feature_that_needs_no_automation_gets_none():
    out = _answer("fireplace", [("Home", {})])
    assert "example_automations" not in out and "how_to_use_the_examples" not in out
