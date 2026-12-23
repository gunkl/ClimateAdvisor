"""Issue #1943: the release-time assistant refresh's coverage report (``tools/assistant_coverage.py``).

It lists the settings, entities, services, repair notices and setup warnings a release range added, and what covers
each one now: a feature guide (with the describe_zone fields named like it), check_setup, an exclusion, or nothing.
This file's name has no "assistant" in it on purpose: a refresh PR that edits it is outside the auto-merge allowlist.
"""

from __future__ import annotations

import dataclasses
import json

from custom_components.climate_advisor import assistant_helper as ah
from tools import assistant_coverage as cov

ROOT = cov.ROOT
STRINGS_TEXT = (ROOT / cov.STRINGS).read_text(encoding="utf-8")
SERVICES_TEXT = (ROOT / cov.SERVICES).read_text(encoding="utf-8")
DOC = (ROOT / cov.HELPER_DOC).read_text(encoding="utf-8")
NOW = cov.inventory(STRINGS_TEXT, SERVICES_TEXT, ah)


def test_inventory_reads_every_kind():
    assert "fireplace_entity" in NOW["setting"] and "manage" not in NOW["setting"]  # form controls are not settings
    assert "switch.thermal_learning" in NOW["entity"]
    assert "get_rooms" in NOW["service"]
    assert "weather_no_forecast" in NOW["repair"]
    assert "room_offset_large_warning" in NOW["setup warning"]
    assert cov.inventory(None, None, ah) == {kind: set() for kind in NOW}  # a file the old revision lacks


def test_describe_fields_come_from_the_doc_table():
    fields = cov.describe_fields(DOC)
    for field in ("running", "holds", "blower_balancing", "plan_today", "fireplace", "steering", "learning"):
        assert field in fields, field
    assert "burning" not in fields  # a nested field, not a describe_zone field
    assert cov.describe_fields("") == []


def test_guide_hints_skip_generic_words():
    fields = cov.describe_fields(DOC)
    assert cov.fields_for_guide("bedroom_sensor", fields) == ["bedroom_sensor_in_charge"]
    assert cov.fields_for_guide("main_sensor_away", fields) == []
    assert cov.fields_for_guide("fireplace", fields) == ["fireplace"]


def test_added_items_say_what_covers_each():
    strings = json.loads(STRINGS_TEXT)
    del strings["issues"]["weather_no_forecast"]
    for step in strings["options"]["step"].values():
        step.get("data", {}).pop("fireplace_entity", None)
    del strings["options"]["error"]["room_fireplace_duplicate"]
    base = cov.inventory(json.dumps(strings), "get_rooms:\n", ah)
    head = {kind: set(keys) for kind, keys in NOW.items()}
    head["entity"] |= {"sensor.brand_new"}
    head["service"] |= {"gone_service"}
    now = {kind: set(keys) | ({"sensor.brand_new"} if kind == "entity" else set()) for kind, keys in NOW.items()}
    items = {(i.kind, i.key): i.covered_by for i in cov.added_items(base, head, now, ah, DOC)}
    assert items[("setting", "fireplace_entity")] == "guide fireplace (describe_zone: fireplace)"
    assert items[("repair", "weather_no_forecast")].startswith("check_setup: ")
    assert items[("setup warning", "room_fireplace_duplicate")].startswith("excluded: ")
    assert items[("entity", "sensor.brand_new")] == cov.NOT_COVERED
    assert items[("service", "gone_service")] == "gone from main"
    assert ("service", "get_rooms") not in items  # in both revisions
    first_service = sorted(NOW["service"] - {"get_rooms"})[0]
    assert items[("service", first_service)].startswith("guide ")


def test_report_counts_what_nothing_covers():
    items = [cov.Item("entity", "sensor.x", cov.NOT_COVERED), cov.Item("setting", "y", "guide rooms")]
    text = cov.report(items, "v1", "v2", DOC)
    assert text.startswith("# Assistant coverage: what v1..v2 added")
    assert "- entity `sensor.x`: NOT COVERED" in text and "2 added, 1 not covered." in text
    assert "describe_zone fields (docs/assistant-helper.md): running" in text
    assert "Nothing added" in cov.report([], "v1", "v2", DOC)


def test_main_against_the_current_commit(tmp_path):
    out = tmp_path / "coverage.md"
    assert cov.main(["--base", "HEAD", "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "HEAD..main" in text and "0 not covered" in text


def test_the_report_lists_the_guides_questions_and_those_that_find_something_else(monkeypatch):
    texts = cov._flatten(json.loads(STRINGS_TEXT), ah.DOMAIN_PREFIX.rstrip("."), {})
    items = [
        cov.Item("setting", "x", "guide fireplace (describe_zone: fireplace)"),
        cov.Item("setting", "y", "guide ai"),
    ]
    (line,) = cov.question_lines(items, ah, texts)
    assert line.startswith("- fireplace: ") and "FINDS SOMETHING ELSE" not in line
    assert line in cov.report(items, "a", "b", DOC, [line])
    asks = dataclasses.replace(ah.FEATURE_GUIDES["fireplace"], questions=("play some jazz",))
    monkeypatch.setitem(ah.FEATURE_GUIDES, "fireplace", asks)
    assert cov.question_lines(items, ah, texts)[0].endswith("FINDS SOMETHING ELSE: play some jazz")
