"""Issue #1911: the dashboard's Settings tab shows every setting in a named group and every stored room field.

* Every ``CONFIG_METADATA`` key is placed in a named group of ``nd_settings.js``'s ``G`` list (none falls into
  "Other").
* Each room's own settings (the stored list ``rooms``) are sent read-only by ``settings_extra`` and rendered by the
  tab: for every stored room field constant (``rooms.py``, ``room_steering.py``, ``room_targets.py``), changing that
  field alone changes what the tab shows. The rendering runs the shipped ``nd_settings.js`` in Node
  (``tests/settings_rooms_1911.mjs``) on the payload the real Python builder produces.
"""

from __future__ import annotations

import html as html_lib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from custom_components.climate_advisor import room_steering, room_targets, rooms
from custom_components.climate_advisor.const import CONFIG_METADATA
from custom_components.climate_advisor.dashboard_api import build_settings_extra, room_settings_entry

ROOT = Path(__file__).resolve().parent.parent
SETTINGS_JS = (ROOT / "custom_components" / "climate_advisor" / "frontend" / "nd_settings.js").read_text(
    encoding="utf-8"
)
NODE = shutil.which("node")

# Stored room fields the tab does not show, with the reason.
NOT_SHOWN = {"id": "an internal identifier (a uuid), not a setting"}


def _groups() -> dict[str, list[str]]:
    block = SETTINGS_JS[SETTINGS_JS.index("var G = [") : SETTINGS_JS.index("];", SETTINGS_JS.index("var G = ["))]
    groups = re.findall(r"\['([a-z]+)', \[([^\]]*)\]\]", block)
    return {gid: re.findall(r"'([a-z_0-9]+)'", body) for gid, body in groups}


def _room_field_constants() -> list[str]:
    """Every ``CONF_*`` room field constant the three room modules define (``CONF_ROOMS`` is the list's own key)."""
    fields = set(rooms.ROOM_FIELDS)
    for module in (rooms, room_steering, room_targets):
        for name, value in vars(module).items():
            # room fields only: room_targets also imports zone-wide CONF_* settings from const
            room_field = name.startswith("CONF_") and isinstance(value, str) and name != "CONF_ROOMS"
            if room_field and value not in CONFIG_METADATA:
                fields.add(value)
    return sorted(fields)


# ------------------------------------------------------------------------------------------- setting groups
def test_every_setting_is_in_a_named_group() -> None:
    groups = _groups()
    assert "other" not in groups, "'other' is the fallback for unplaced settings, not a group to fill"
    placed = [k for keys in groups.values() for k in keys]
    unplaced = [k for k in CONFIG_METADATA if k not in placed]
    assert not unplaced, f"these settings would land in 'Other' on the Settings tab; add them to a group: {unplaced}"
    unknown = [k for k in placed if k not in CONFIG_METADATA]
    assert not unknown, f"the Settings tab's groups name settings that do not exist: {unknown}"
    assert len(placed) == len(set(placed)), "a setting is in two groups"


def test_room_and_ai_settings_sit_in_their_own_groups() -> None:
    groups = _groups()
    assert groups["rooms"] == [
        "room_idle_margin_f",
        "blower_balance_learning",
        "blower_balance_runs",
        "blower_balance_start_spread_f",
        "blower_trials_when_home",
    ]
    assert "ai_task_entity" in groups["ai"]
    assert not set(groups["rooms"]) & set(groups["sensors"])


# ------------------------------------------------------------------------------------------- the payload
def test_room_entry_resolves_defaults() -> None:
    entry = room_settings_entry({"id": "a", "name": "Office", "sensor": "sensor.office"}, "fahrenheit")
    assert entry == {
        "name": "Office",
        "sensor": "sensor.office",
        "drives": None,
        "when": None,
        "schedule_start": None,
        "schedule_end": None,
        "target_offset": 0.0,
        "priority": "normal",
        "in_use_entity": None,
        "balance": True,
        "balance_entity": None,
        "fireplace": False,
        "unit": "°F",
    }


def test_room_entry_full_and_celsius() -> None:
    room = {
        "id": "a",
        "name": "Bedroom",
        "sensor": "sensor.bed",
        "drives": "cool",
        "when": "schedule",
        "schedule_start": "22:00:00",
        "schedule_end": "06:30",
        "target_offset": -3.6,
        "priority": "high",
        "in_use_entity": "binary_sensor.bed",
        "balance": False,
        "balance_entity": "switch.bal",
    }
    entry = room_settings_entry(room, "celsius")
    assert entry["schedule_start"] == "22:00" and entry["schedule_end"] == "06:30"
    assert entry["target_offset"] == -2.0 and entry["unit"] == "°C"  # a difference: scale only
    assert entry["priority"] == "high" and entry["balance"] is False and entry["balance_entity"] == "switch.bal"


def test_a_room_saved_before_1_0_40_shows_its_steering_occupancy_sensor() -> None:
    room = {"id": "a", "name": "Den", "sensor": "sensor.den", "drives": "heat", "when": "occupancy"}
    room["occupancy_entity"] = "binary_sensor.den_motion"
    entry = room_settings_entry(room, "fahrenheit")
    assert entry["in_use_entity"] == "binary_sensor.den_motion"
    assert entry["when"] == "occupancy" and entry["schedule_start"] is None


def test_settings_extra_sends_rooms_and_none_for_a_zone_without() -> None:
    assert build_settings_extra({})["rooms"] == []
    assert build_settings_extra({"rooms": "bad"})["rooms"] == []
    out = build_settings_extra({"rooms": [{"id": "a", "name": "Office", "sensor": "sensor.o"}, {"name": "no id"}]})
    assert [r["name"] for r in out["rooms"]] == ["Office"]


# ------------------------------------------------------------------------------------------- the rendering
BASE_ROOM: dict[str, Any] = {
    "id": "0123abcd",
    "name": "Office",
    "sensor": "sensor.office_temp",
    "drives": "heat",
    "when": "schedule",
    "schedule_start": "07:00",
    "schedule_end": "09:00",
}
# One different value per stored field; changing it alone must change the tab.
VARIANTS: dict[str, Any] = {
    "id": "fedc9876",
    "name": "Den",
    "sensor": "sensor.den_temp",
    "drives": "cool",
    "when": "sleep",
    "schedule_start": "06:15",
    "schedule_end": "10:45",
    "occupancy_entity": "binary_sensor.office_motion",
    "target_offset": 2.0,
    "in_use_entity": "input_boolean.office_in_use",
    "priority": "high",
    "balance": False,
    "balance_entity": "switch.office_balance",
    "fireplace": True,
}


def _render(cases: dict[str, dict[str, Any]], unit: str, tmp_path: Path) -> dict[str, Any]:
    payloads = {name: build_settings_extra({"temp_unit": unit, "rooms": rs}) for name, rs in cases.items()}
    src = tmp_path / "in.json"
    src.write_text(json.dumps({"unit": unit, "settings": [], "cases": payloads}), encoding="utf-8")
    r = subprocess.run(  # noqa: S603
        [str(NODE), str(ROOT / "tests" / "settings_rooms_1911.mjs"), str(src)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert r.returncode == 0, r.stderr + r.stdout
    return json.loads(r.stdout)


def _plain(html: str) -> str:
    return html_lib.unescape(re.sub(r"\s*\|\s*(\|\s*)*", " | ", re.sub(r"<[^>]+>", "|", html)).strip(" |"))


def test_every_room_field_constant_has_a_variant() -> None:
    fields = _room_field_constants()
    assert set(VARIANTS) == set(fields), "a new stored room field needs a value here and a line on the Settings tab"


@pytest.mark.skipif(NODE is None, reason="Node is not installed")
def test_every_stored_room_field_is_shown(tmp_path: Path) -> None:
    cases = {"base": [BASE_ROOM]}
    for field, value in VARIANTS.items():
        cases[field] = [{**BASE_ROOM, field: value}]
    html = _render(cases, "fahrenheit", tmp_path)["html"]
    base = html["base"]
    assert "Rooms in this zone" in base
    unchanged = [f for f in VARIANTS if f not in NOT_SHOWN and html[f] == base]
    assert not unchanged, f"these stored room fields are not shown on the Settings tab: {unchanged}"


@pytest.mark.skipif(NODE is None, reason="Node is not installed")
def test_room_block_reads_in_plain_words(tmp_path: Path) -> None:
    full = {
        **BASE_ROOM,
        "target_offset": -3.6,
        "priority": "low",
        "in_use_entity": "binary_sensor.office_motion",
        "balance": False,
        "balance_entity": "switch.office_balance",
    }
    legacy = {"id": "b", "name": "Den", "sensor": "sensor.den", "drives": "both", "when": "occupancy"}
    legacy["occupancy_entity"] = "binary_sensor.den_motion"
    advice = {"id": "c", "name": "Hall"}
    out = _render({"f": [full, legacy, advice], "c": [full], "none": []}, "fahrenheit", tmp_path)["html"]
    text = _plain(out["f"])
    assert (
        "Office | Temperature sensor | sensor.office_temp | Steers the thermostat | Heating, from 07:00 to 09:00"
        in text
    )
    assert "Target offset | 3.6°F cooler than the zone's target | Priority | Low" in text
    assert "In-use signal | binary_sensor.office_motion | Balancing | Off | Balancing on/off signal | " in text
    assert "Balancing on/off signal | switch.office_balance" in text
    assert (
        "Den | Temperature sensor | sensor.den | Steers the thermostat | Heating and cooling, while the room is in use"
        in text
    )
    assert "In-use signal | binary_sensor.den_motion" in text
    # the advice-only room with nothing set: every effective default in words
    assert (
        "Hall | Temperature sensor | Not set | Steers the thermostat | No, advice only | Target offset | "
        "None, the zone's own target | Priority | Normal | In-use signal | None, always in use | Balancing | On | "
        "Balancing on/off signal | Not used | Has the fireplace | No"
    ) in text
    assert "Rooms and balancing" in text
    assert "Rooms in this zone" not in out["none"], "a zone with no rooms shows no rooms"


@pytest.mark.skipif(NODE is None, reason="Node is not installed")
def test_celsius_offset_is_a_difference_in_the_users_unit(tmp_path: Path) -> None:
    out = _render({"c": [{**BASE_ROOM, "target_offset": 3.6}]}, "celsius", tmp_path)["html"]
    assert "2°C warmer than the zone's target" in _plain(out["c"])


@pytest.mark.skipif(NODE is None, reason="Node is not installed")
def test_the_groups_the_page_uses_are_the_ones_checked(tmp_path: Path) -> None:
    groups = _render({"x": []}, "fahrenheit", tmp_path)["groups"]
    assert {gid: keys for gid, keys in groups} == _groups()
