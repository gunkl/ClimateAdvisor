"""Real-HA tests for Issue #1943 (steps 1 and 4): the assistant's describe_zone tells today's plan and each feature.

Occupant story: someone asks Home Assistant's assistant "What's my Climate Advisor plan for today?". describe_zone
now gives the day's plan (the briefing's list of steps), the short daily briefing and tomorrow's forecast, so the
answer is the plan, not only the next step. Asked "is the fireplace holding the heat?" or "which rooms are steering?",
it gives each feature's live state, and only for the features the zone uses: the fireplace, room steering, what keeps
outdoor air out, the heat source of a two-thermostat zone, the ventilator, the bedroom sensor at night and learning.
Every text is English (AI input) whatever Home Assistant's language, temperatures are in the zone's unit, and nothing
is changed by asking.
"""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import api, feature_states, i18n, llm
from custom_components.climate_advisor import assistant_helper as ah
from custom_components.climate_advisor.const import THERMOSTAT_NO_ACTION_NOTICE_S
from custom_components.climate_advisor.runtime_today import KEY_COOLING, KEY_FAN, KEY_HEATING
from custom_components.climate_advisor.ventilation_signal import VentilationRecommendation
from custom_components.climate_advisor.whf_signal import WhfSignal
from tests_ha.test_assistant_helper_1864 import DESCRIBE, _call, _house, _ours
from tests_ha.test_fireplace_1545 import _START as _FIRE_START
from tests_ha.test_room_steering_1353 import DOWN_A, DOWNSTAIRS, _room, _winter_house

pytestmark = pytest.mark.house

FIREPLACE = "switch.living_room_fireplace"
# the features a plain zone does not use: none of them is described
FEATURE_FIELDS = (
    "fireplace",
    "steering",
    "outdoor_air_blocked_by",
    "fan_held",
    "whole_house_fan_recommended",
    "heat_source",
    "ventilator",
    "bedroom_sensor_in_charge",
    "register_advice",
)
ZONE_BUDGET_BYTES = 4096  # one zone's answer, every feature on (the plan's size check)


async def _with_llm(house):
    assert await async_setup_component(house.hass, "homeassistant", {})
    assert await async_setup_component(house.hass, "llm", {})
    return house


async def _describe(house) -> dict[str, Any]:
    tools, _ = await _ours(house.hass, "homeassistant")
    (zone,) = (await _call(house.hass, tools[DESCRIBE], zone=house.ca_entry.title)).data["zones"]
    return zone


async def test_the_plan_for_today_the_briefing_and_tomorrow_in_english(make_house) -> None:
    house = await _house(make_house)
    hass, co = house.hass, house.coordinator
    tools, prompt = await _ours(hass, "homeassistant")
    assert "plan for today" in prompt and "today's plan" in tools[DESCRIBE].description
    zone = await _describe(house)
    expected = [line.strip().lstrip("•").strip() for line in co.timeline.operations_lines(lang="en")]
    assert expected and zone["plan_today"] == expected, "the briefing's operations list, without bullets"
    assert not any(line.startswith("•") for line in zone["plan_today"])
    assert zone["forecast_high_tomorrow"] == co.data["forecast_high_tomorrow"]
    assert zone["forecast_low_tomorrow"] == co.data["forecast_low_tomorrow"]
    assert "briefing" not in zone, "no briefing yet: left out, not null"
    for field in FEATURE_FIELDS:
        assert field not in zone, f"{field}: the zone does not use it"
    assert zone["learning"] == {"thermal_learning_switch": "on", "learning_now": True, "pending_suggestions": 0}

    # the day's briefing, built by the production builder: its short text, in English
    co.briefing._full, co.briefing._short = co.briefing.build_text(co._current_classification)
    hass.config.language = "de"
    zone = await _describe(house)
    assert zone["briefing"] == str(co.briefing._short).strip() and zone["briefing"]
    assert zone["plan_today"] == expected, "Home Assistant in German: the assistant still reads English"
    german = co.timeline.operations_lines()
    assert german and german != co.timeline.operations_lines(lang="en"), "the default stays Home Assistant's language"

    # what keeps outdoor air out, from the coordinator's own two reads (Humid-Air Guard, "Outdoor air not suitable")
    assert co.outdoor_air.blocks() == []
    co.outdoor_air.humid_blocks = lambda now=None: object()
    co.outdoor_air.blocked = lambda: True
    assert co.outdoor_air.blocks() == ["humid_air", "outdoor_air"]
    zone = await _describe(house)
    assert zone["outdoor_air_blocked_by"] == ["Too humid outside", "Outdoor air not suitable"]


async def test_room_steering_matches_the_rooms_payload_and_says_why_not(make_house) -> None:
    house, engine, plain = await _winter_house(make_house, DOWNSTAIRS)
    await _with_llm(house)
    await house.advance(minutes=12)
    calls = len(house.calls)
    zone = await _describe(house)
    assert len(house.calls) == calls, "describing never commands the thermostat"
    steering = zone["steering"]
    rooms_now = (await api.async_rooms_payload(house.hass, house.coordinator))["steering_now"]
    assert rooms_now["who"] == "rooms"
    assert steering["who_steers"] == "rooms" and steering["rooms"] == ["Living", "Kitchen"]
    assert steering["push"] == rooms_now["push"] == pytest.approx(4.0)
    assert steering["thermostat_set_to"] == rooms_now["setting"] == pytest.approx(plain + 4.0)
    assert steering["reading"] == rooms_now["reading"] and steering["held_to"] == rooms_now["target"]
    assert "rooms_not_steering_because" not in steering

    engine.set_occupancy_mode("away")
    house.coordinator._occupancy_mode = "away"  # the zone's mode, as an Away toggle sets both
    await house.advance(minutes=2)
    steering = (await _describe(house))["steering"]
    assert (await api.async_rooms_payload(house.hass, house.coordinator))["steering_now"]["who"] == "away"
    assert steering["who_steers"] == "nobody: away setback" and "rooms" not in steering
    assert steering["rooms_not_steering_because"] == "the home is set to away or vacation"


async def test_the_fireplace_holding_the_heat_and_its_room(make_house) -> None:
    house = await make_house(
        start=_FIRE_START,
        initial_indoor_f=68.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        ca_config={
            "fireplace_entity": FIREPLACE,
            "fireplace_heat_hold": True,
            "rooms": [_room("a", "Living", DOWN_A, fireplace=True)],
        },
    )
    await _with_llm(house)
    house.hass.states.async_set(FIREPLACE, "off", {})
    await house.advance(seconds=5)
    fire = (await _describe(house))["fireplace"]
    assert fire["burning"] is False and fire["holds_heating"] is False and fire["fire_room"] == "Living"
    assert "effect" not in fire

    house.hass.states.async_set(FIREPLACE, "on", {})
    await house.advance(seconds=5)
    house.hass.config.language = "fr"
    zone = await _describe(house)
    fire = zone["fireplace"]
    away_heat = float(house.coordinator.config["setback_heat"])
    assert fire["burning"] is True and fire["holds_heating"] is True
    assert fire["heating_held_at"] == pytest.approx(away_heat, abs=0.6)
    assert fire["effect"].startswith("Fireplace on: no cooling")
    assert any("fireplace" in hold for hold in zone["holds"]), "the hold sentence in English, not French"
    assert zone["learning"]["learning_now"] is False
    assert "the fireplace is burning, or its heat still lingers" in zone["learning"]["not_learning_because"]


async def test_every_other_feature_only_when_configured_and_within_budget(make_house) -> None:
    """The heat source, outdoor-air blocks, the fan held, the ventilator, the bedroom sensor and learning, read from a
    zone whose coordinator reports each one (the real Home Assistant gives the states and the translations)."""
    house = await _with_llm(await _house(make_house))
    hass = house.hass
    hass.config.language = "de"
    hass.states.async_set("switch.erv", "on", {})
    hass.states.async_set("switch.erv_bypass", "on", {})
    now = dt_util.now()
    hold = i18n.Msg("dashboard.status.fireplace_on", whf="no")
    stub = SimpleNamespace(
        data={
            "sleep_indoor_sensor_active": True,
            "pending_suggestions": ["Lower the comfort target", "Close the windows earlier"],
        },
        sources=SimpleNamespace(heat_source_setting=lambda: "second"),
        outdoor_air=SimpleNamespace(blocks=lambda: ["humid_air", "outdoor_air"]),
        fan=SimpleNamespace(nat_vent_held_by=lambda: "humid_air"),
        signals=SimpleNamespace(
            whole_house_fan_recommendation=lambda: WhfSignal(
                on=False, reason="humid_air", detail="humid_air", fan_running=False
            ),
            ventilation_recommendation=lambda: VentilationRecommendation(
                False, "humid_outside", now + timedelta(hours=2), now + timedelta(hours=4), None, None
            ),
        ),
        learning_pause=SimpleNamespace(
            status=lambda: {"switch_on": False, "excluded": True, "reasons": ["paused", "recal"]}
        ),
        target_band=SimpleNamespace(current_hold_payload=lambda: {"text": "Kamin an", "text_msg": hold.to_wire()}),
        timeline=SimpleNamespace(operations_lines=lambda lang=None: [f"  • step in {lang}"] * 20),
        briefing=SimpleNamespace(short_en=lambda: "A cold day."),
        runtime_today=SimpleNamespace(hours={KEY_HEATING: 1.504, KEY_COOLING: 0.0, KEY_FAN: 0.25}.get),
    )
    entry = SimpleNamespace(
        entry_id="stubzone",
        title="Stub",
        state=ConfigEntryState.LOADED,
        runtime_data=stub,
        data={
            "climate_entity": "climate.main",
            "second_climate_entity": "climate.second",
            "ventilation_entity": "switch.erv",
            "ventilation_outdoor_air_entity": "switch.erv_bypass",
            "sleep_indoor_temp_entity": "sensor.bedroom",
            "temp_unit": "celsius",
        },
    )
    texts = await llm._texts(hass, "en", "entity", "selector")
    zone = llm._describe(hass, entry, texts)
    assert zone["plan_today"] == ["step in en"] * llm.PLAN_TODAY_MAX_LINES
    assert zone["briefing"] == "A cold day."
    assert zone["holds"] == [i18n.render_en(hold)]
    assert zone["heat_source"] == {
        "use": "Second",
        "second_thermostat": "climate.second",
        "backup_takeover": "Right away",  # Issue #1983; no outage field while both thermostats respond
    }
    assert zone["outdoor_air_blocked_by"] == ["Too humid outside", "Outdoor air not suitable"]
    assert zone["fan_held"] == "The whole-house fan is off: the outside air is humid"
    # Issue #1940: "should the whole-house fan run now?", the reason in the entity's own English words
    assert zone["whole_house_fan_recommended"] == {"run_now": False, "why": "Too humid outside", "fan_running": False}
    vent = zone["ventilator"]
    assert vent["running"] is True and vent["outdoor_air_mode"] is True
    assert vent["outdoor_air_recommended"] is False and vent["why"] == "Too humid outside"
    assert vent["next_start"] == (now + timedelta(hours=2)).isoformat()
    assert zone["bedroom_sensor_in_charge"] is True
    learning = zone["learning"]
    assert learning["thermal_learning_switch"] == "off" and learning["learning_now"] is False
    assert learning["not_learning_because"] == [
        "the Thermal learning switch is off, or was turned back on a short while ago",
        "the thermostat is recalibrating",
    ]
    assert learning["pending_suggestions"] == 2
    # Issue #2066: "how long did the heating run today?"
    assert zone["ran_today"] == {
        "heating_hours": 1.5,
        "cooling_hours": 0.0,
        "blower_without_heating_or_cooling_hours": 0.25,
    }
    assert "steering" not in zone and "fireplace" not in zone
    text = json.dumps(zone)
    assert len(text.encode()) < ZONE_BUDGET_BYTES

    # a feature whose view fails is left out; the rest of the description stands
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom")

    stub.outdoor_air.blocks = _boom
    stub.timeline.operations_lines = _boom
    stub.signals.whole_house_fan_recommendation = _boom
    stub.runtime_today.hours = _boom
    zone = llm._describe(hass, entry, texts)
    assert "outdoor_air_blocked_by" not in zone and "plan_today" not in zone and zone["fan_held"]
    assert "whole_house_fan_recommended" not in zone and "ran_today" not in zone


async def test_the_hours_that_ran_today_are_the_sensors_hours(make_house) -> None:
    """Issue #2066, a real zone: unknown (in words, never 0) before the thermostat reported a run, then the hours its
    sensors show; a zone with a whole-house fan names that fan."""
    house = await _with_llm(await _house(make_house))
    entry = house.ca_entry
    coordinator = entry.runtime_data
    runtime = coordinator.runtime_today
    assert runtime is not None
    for reported in (False, True):
        coordinator.thermostat.reports_runs = lambda reported=reported: reported
        ran = llm._describe(house.hass, entry, {})["ran_today"]
        for key, name in ((KEY_HEATING, "heating_hours"), (KEY_COOLING, "cooling_hours")):
            hours = runtime.hours(key)
            if reported:
                assert ran[name] == round(hours, 2)
            else:
                assert hours is None and ran[name].startswith("unknown")
    assert list(feature_states._ran_today(coordinator, {"fan_mode": "whole_house_fan"}))[2] == "whole_house_fan_hours"
    assert feature_states._ran_today(SimpleNamespace(), {}) is None, "before the sensors are set up"


async def test_partial_views_and_failures_leave_only_their_field_out(make_house, monkeypatch) -> None:
    """Each view read tolerantly: a fireplace with every detail, a zone with no fire room, a steering read that fails,
    no ventilation plan, a learning view that is not a dict, an empty plan, a hold message that renders nothing or
    fails."""
    house = await _with_llm(await _house(make_house))
    hass = house.hass
    stub = SimpleNamespace(
        data={},
        fireplace=SimpleNamespace(
            status=lambda: {
                "on": True,
                "whf": True,
                "hold": False,
                "circulating": True,
                "room": 71.5,
                "signal_unavailable": True,
            }
        ),
        signals=SimpleNamespace(
            ventilation_recommendation=lambda: VentilationRecommendation(False, "learning", None, None, None, None)
        ),
        learning_pause=SimpleNamespace(status=lambda: None),
        timeline=SimpleNamespace(operations_lines=lambda lang=None: ["  • ", ""]),
        target_band=SimpleNamespace(current_hold_payload=lambda: {"text": "Held.", "text_msg": {"key": ""}}),
        briefing=SimpleNamespace(short_en=lambda: "  "),
    )
    entry = SimpleNamespace(
        entry_id="stubzone",
        title="Stub",
        state=ConfigEntryState.LOADED,
        runtime_data=stub,
        data={"climate_entity": "climate.main", "ventilation_outdoor_air_entity": "switch.bypass"},
    )

    def _no_steering(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(api, "_steering_now_inputs", _no_steering)
    zone = llm._describe(hass, entry, await llm._texts(hass, "en", "entity"))
    assert zone["fireplace"] == {
        "burning": True,
        "holds_heating": False,
        "effect": "Fireplace on: no cooling and no whole-house fan while it burns",
        "blower_spreading_heat": True,
        "fire_room_temperature": 71.5,
        "signal_unavailable": True,
    }
    # Issue #2072: the Fireplace Room Sensor is on the stove, and the heat alerts read another sensor
    stove = {"on": False, "hold": False, "room": None, "room_sensor_on_stove": True}
    for read, said in (("main", "main sensor"), ("room", "fireplace room's own sensor")):
        stub.fireplace.status = lambda read=read: {**stove, "heat_alerts_read": read}
        assert llm._describe(hass, entry, {})["fireplace"] == {
            "burning": False,
            "holds_heating": False,
            "room_sensor_on_stove": True,
            "heat_alerts_read": said,
        }
    stub.fireplace.status = lambda: {**stove, "room": 71.5, "room_sensor_on_stove": False, "heat_alerts_read": "room"}
    assert llm._describe(hass, entry, {})["fireplace"] == {
        "burning": False,
        "holds_heating": False,
        "fire_room_temperature": 71.5,
    }, "a sensor in the room: nothing about a stove"
    assert "steering" not in zone and "plan_today" not in zone and "briefing" not in zone
    assert zone["holds"] == ["Held."], "a hold message that renders nothing: the payload's own text"
    assert zone["ventilator"] == {
        "running": False,
        "outdoor_air_mode": False,
        "outdoor_air_recommended": False,
        "why": "Still learning what outdoor-air mode does",
    }
    assert zone["learning"] == {"pending_suggestions": 0}

    def _bad_wire(_wire: Any) -> Any:
        raise ValueError("bad wire")

    stub.signals.ventilation_recommendation = lambda: None
    stub.target_band.current_hold_payload = lambda: {"text": "Held.", "text_msg": {"key": "x"}}
    monkeypatch.setattr(i18n.Msg, "from_wire", staticmethod(_bad_wire))
    zone = llm._describe(hass, entry, {})
    assert zone["holds"] == ["Held."] and zone["ventilator"] == {"running": False, "outdoor_air_mode": False}


# ------------------------------------------------------------------------------------------------ the README demo's
# Occupant story: the README's assistant demo asks "What does Climate Advisor do?", "What have I not configured in
# Climate Advisor?" and "What does room steering report, and should I adjust any registers?". The answers come from
# explain_setting's overview, check_setup's list of the optional features a zone does not use, and describe_zone's
# register advice: the Rooms card's own words, from the same Rooms payload the card and get_rooms use.

ROOM_A, ROOM_B = "a" * 32, "b" * 32


def _rooms_payload(**extra: Any) -> dict[str, Any]:
    """A Rooms payload in the card's shape: room A needs more air (ranked second), room B less (ranked first, with a
    caution), room C is balanced, room D still learning, room E has both seasons."""
    learning = {"gap": None, "hours": 1.0, "learning": True}

    def room(rid: str, name: str, d7_gap: float | None, **seasons: Any) -> dict[str, Any]:
        return {"id": rid, "name": name, "between_runs": {"d7": {"gap": d7_gap, "hours": 99.0}}, **seasons}

    return {
        "unit": "fahrenheit",
        "heating_system": "forced_air",
        "rooms": [
            room(ROOM_A, "Living", -0.74, heating={"advice": "open_more", "offset": 0.1, "caution": None}),
            room(ROOM_B, "Office", 1.2, heating={"advice": "close_a_bit", "offset": -1.66, "caution": "overcool"}),
            room("c" * 32, "Kitchen", 0.0, heating={"advice": "balanced", "offset": 0.2}, cooling=None),
            {"id": "d" * 32, "name": "Den", "between_runs": {"d7": learning}, "heating": {"advice": "learning"}},
            room("e" * 32, "Loft", 0.04, heating={"advice": "open_more"}, cooling={"advice": "close_a_bit"}),
            {"id": "f" * 32, "name": "Hall", "between_runs": None},
            "not a room",
        ],
        "suggestions": [
            {"room_id": ROOM_B, "season": "heating"},
            {"room_id": ROOM_A, "season": "heating"},
            "not a suggestion",
        ],
        **extra,
    }


async def test_register_advice_is_the_rooms_cards_words_in_its_order(make_house) -> None:
    """The card's advice words, the 7-day between-runs reason, the caution and the advice note; the ranked suggestions
    first; the valve words for a radiator zone's heating; nothing without rooms."""
    await _with_llm(await _house(make_house))
    advice = llm.register_advice(_rooms_payload())
    assert advice is not None
    rooms = advice["rooms"]
    assert [(r["room"], r["season"]) for r in rooms] == [
        ("Office", "heating"),
        ("Living", "heating"),
        ("Kitchen", "heating"),
        ("Den", "heating"),
        ("Loft", "heating"),
        ("Loft", "cooling"),
    ]
    office, living, kitchen, den, loft_heat, loft_cool = rooms
    assert office == {
        "room": "Office",
        "season": "heating",
        "advice": i18n.render_en(i18n.Msg("dashboard.rooms.advice.close_a_bit")),
        "why": "Above its target between heating runs, by 1.2°F on average over 7 days.",
        "caution": i18n.render_en(i18n.Msg("dashboard.rooms.caution.overcool", season="heating", gap="1.7°F")),
        "change_first": True,
    }
    assert living["advice"] == "Open the register more (more airflow)" and living["change_first"] is True
    assert living["why"] == "Below its target between heating runs, by 0.7°F on average over 7 days."
    assert kitchen == {"room": "Kitchen", "season": "heating", "advice": "Balanced, leave it as it is"}
    assert den == {"room": "Den", "season": "heating", "advice": "Still learning"}
    assert loft_heat == {"room": "Loft", "season": "heating", "advice": "Open the register more (more airflow)"}
    assert loft_cool["advice"] == "Close the register a bit (less airflow)" and "why" not in loft_cool
    assert advice["note"] == i18n.render_en(i18n.Msg("dashboard.rooms.advice_note"))

    valve = llm.register_advice(_rooms_payload(heating_system="radiators", unit="celsius"))
    assert valve is not None
    by_room = {(r["room"], r["season"]): r for r in valve["rooms"]}
    assert by_room[("Office", "heating")]["advice"] == i18n.render_en(
        i18n.Msg("dashboard.rooms.advice.close_a_bit_valve")
    )
    assert "by 1.2°C" in by_room[("Office", "heating")]["why"]
    assert by_room[("Loft", "cooling")]["advice"] == "Close the register a bit (less airflow)", "valves: heating only"
    assert valve["note"] == i18n.render_en(i18n.Msg("dashboard.rooms.advice_note_valve"))
    assert llm.register_advice({"rooms": []}) is None


async def test_describe_zone_gives_the_rooms_payloads_register_advice(make_house, monkeypatch) -> None:
    """A zone with rooms: describe_zone's register advice is the Rooms payload's (the card's and get_rooms' body); a
    payload that cannot be read leaves only that field out; a zone without rooms has none."""
    house, _engine, _plain = await _winter_house(make_house, DOWNSTAIRS)
    await _with_llm(house)
    await house.advance(minutes=12)
    tools, _ = await _ours(house.hass, "homeassistant")
    assert "register (or valve) advice" in tools[DESCRIBE].description
    zone = await _describe(house)
    payload = await api.async_rooms_payload(house.hass, house.coordinator)
    assert zone["register_advice"] == llm.register_advice(payload)
    assert [r["room"] for r in zone["register_advice"]["rooms"]] == ["Living", "Kitchen"]
    (checked,) = (await _call(house.hass, tools["climate_advisor__check_setup"])).data["zones"]
    assert not {"rooms", "room_steering"} & {f["feature"] for f in checked["features_not_set_up"]}

    async def _fails(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(api, "async_rooms_payload", _fails)
    zone = await _describe(house)
    assert "register_advice" not in zone and zone["steering"]["who_steers"] == "rooms"


async def test_check_setup_lists_what_is_not_set_up_and_explain_setting_says_what_it_does(make_house) -> None:
    """check_setup: the optional features each zone does not use, with what each would add; explain_setting without a
    setting: what Climate Advisor does. The prompt sends both questions to them."""
    house = await _with_llm(await _house(make_house))
    tools, prompt = await _ours(house.hass, "homeassistant")
    assert "what is not configured yet" in prompt and "When asked what Climate Advisor does" in prompt
    (zone,) = (await _call(house.hass, tools["climate_advisor__check_setup"])).data["zones"]
    missing = {f["feature"]: f for f in zone["features_not_set_up"]}
    assert {"fireplace", "rooms", "room_steering", "ventilator", "two_thermostats", "time_of_use"} <= set(missing)
    assert missing["fireplace"]["what_it_adds"] == ah.FEATURE_GUIDES["fireplace"].summary
    assert "register_advice" not in await _describe(house), "no rooms: no register advice"
    listed = (await _call(house.hass, tools["climate_advisor__explain_setting"])).data
    assert listed["about"] == list(ah.ABOUT) and listed["features"] and listed["settings"]


async def test_a_thermostat_that_never_reports_heating_is_named_where_learning_is_described(make_house) -> None:
    """Issue #2104: "is it learning my house?" says what cannot be learned, and that the rest still is."""
    house = await _with_llm(await _house(make_house))
    co = house.coordinator
    assert "cannot_learn" not in (await _describe(house))["learning"]
    co.thermostat._report_watch = {
        "entity": house.ca_entry.data["climate_entity"],
        "unreported_s": THERMOSTAT_NO_ACTION_NOTICE_S,
        "ever_reported": False,
    }
    learning = (await _describe(house))["learning"]
    assert learning["learning_now"] is True and "not_learning_because" not in learning
    assert learning["cannot_learn"].startswith("how fast the home heats or cools, because the thermostat never reports")
    assert "loses heat can still be learned" in learning["cannot_learn"]
    co.thermostat._report_watch["ever_reported"] = True  # it reported a run after all
    assert "cannot_learn" not in (await _describe(house))["learning"]
