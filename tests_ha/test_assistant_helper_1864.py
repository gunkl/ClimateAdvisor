"""Real-HA tests for Issue #1864: Home Assistant's AI assistant can check, explain and describe Climate Advisor.

Occupant story: someone asks Home Assistant's assistant "is Climate Advisor set up right?", "what does Away Heating
Temperature do?" or "why is the heating off?". Home Assistant asks each integration's ``llm.py`` for tools. Owner
decisions (2026-12-09): check_setup and explain_setting only for the admin "Home Assistant" AI option (API id
``homeassistant``); describe_zone also for "Device control" (``assist``), and there only for zones whose thermostat is
exposed. Nothing secret reaches the AI. The Repairs notice "weather service gives no forecast" gets a fix step that
shows the setting; the occupant saves it.

This Home Assistant (2026.10) has no "Home Assistant" AI option yet, so the admin tools are asked for directly with
its id, as Home Assistant's ``llm`` integration does on newer versions.
"""

from __future__ import annotations

import json

import pytest
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.llm import async_get_tools
from homeassistant.components.weather import WeatherEntityFeature
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component

from tests_ha.house.builder import CA_DOMAIN, CLIMATE_ENTITY, WEATHER_ENTITY

pytestmark = pytest.mark.house

CHECK = "climate_advisor__check_setup"
EXPLAIN = "climate_advisor__explain_setting"
DESCRIBE = "climate_advisor__describe_zone"
SECRET = "ghp_n0tARealTokenButSecret1864"


def _ctx() -> llm.LLMContext:
    return llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)


async def _house(make_house):
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    hass = house.hass
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "llm", {})
    return house


async def _ours(hass, api_id: str) -> dict:
    result = await async_get_tools(hass, _ctx(), api_id)
    return {t.name: t for t in result.tools if t.name.startswith("climate_advisor__")}, result.prompt


async def _call(hass, tool, **args) -> llm.ToolResult:
    out = await tool.async_call(hass, llm.ToolInput(tool_name=tool.name, tool_args=args), _ctx())
    assert isinstance(out, llm.ToolResult)
    return out


async def test_admin_option_gets_all_three_tools(make_house) -> None:
    house = await _house(make_house)
    tools, prompt = await _ours(house.hass, "homeassistant")
    assert set(tools) == {CHECK, EXPLAIN, DESCRIBE}
    for tool in tools.values():
        assert tool.integration == CA_DOMAIN and tool.title
        assert tool.annotations == llm.ToolAnnotations(
            read_only=True, destructive=False, idempotent=True, open_world=False
        )
    assert CHECK in prompt and EXPLAIN in prompt and DESCRIBE in prompt


async def test_device_control_offers_describe_zone_only_for_an_exposed_thermostat(make_house) -> None:
    house = await _house(make_house)
    hass = house.hass
    async_expose_entity(hass, "conversation", CLIMATE_ENTITY, False)
    tools, _ = await _ours(hass, "assist")
    assert tools == {}  # nothing exposed: no Climate Advisor tool at all
    async_expose_entity(hass, "conversation", CLIMATE_ENTITY, True)
    tools, prompt = await _ours(hass, "assist")
    assert set(tools) == {DESCRIBE} and DESCRIBE in prompt  # the admin tools never join Device control
    result = await _call(hass, tools[DESCRIBE])
    (zone,) = result.data["zones"]
    assert zone["zone"] == house.ca_entry.title and zone["thermostat"] == CLIMATE_ENTITY and zone["running"] is True
    assert zone["unit"] == "fahrenheit" and "status" in zone and "day_type" in zone
    # hidden again after the tools were handed out: the call covers no zone
    async_expose_entity(hass, "conversation", CLIMATE_ENTITY, False)
    assert (await _call(hass, tools[DESCRIBE])).data["zones"] == []
    named = await _call(hass, tools[DESCRIBE], zone=house.ca_entry.title)
    assert named.error is True


async def test_describe_zone_on_the_admin_option_names_a_door_pause(make_house) -> None:
    house = await _house(make_house)
    tools, _ = await _ours(house.hass, "homeassistant")
    house.coordinator.automation_engine._paused_by_door = True
    (zone,) = (await _call(house.hass, tools[DESCRIBE], zone=house.ca_entry.entry_id)).data["zones"]
    assert any("door or window is open" in h for h in zone["holds"])
    unknown = await _call(house.hass, tools[DESCRIBE], zone="Garage")
    assert unknown.error is True and house.ca_entry.title in unknown.data["error"]


async def test_check_setup_reports_a_missing_entity_and_the_no_forecast_notice(make_house) -> None:
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    tools, _ = await _ours(hass, "homeassistant")
    clean = (await _call(hass, tools[CHECK])).data
    (zone,) = clean["zones"]
    assert zone["ok"] is True and zone["problems"] == [], zone

    hass.config_entries.async_update_entry(entry, data={**entry.data, "home_toggle_entity": "input_boolean.gone"})
    house.weather._attr_supported_features = WeatherEntityFeature(0)
    house.weather.async_write_ha_state()
    await house.coordinator.weather.async_snapshot()
    (zone,) = (await _call(hass, tools[CHECK], zone=entry.title)).data["zones"]
    assert zone["ok"] is False
    by_kind = {(p["kind"], p.get("setting") or p.get("notice")): p for p in zone["problems"]}
    missing = by_kind[("entity", "home_toggle_entity")]
    assert missing["status"] == "missing" and "input_boolean.gone" in missing["problem"] and missing["what_to_do"]
    forecast = by_kind[("setting", "weather_entity")]
    assert forecast["check"] == "weather_no_forecast_warning" and "Submit again" not in forecast["what_to_do"]
    notice = by_kind[("repair_notice", "weather_no_forecast")]
    assert notice["can_fix_in_repairs"] is True and WEATHER_ENTITY in notice["what_to_do"]
    assert "Settings > Repairs" in notice["what_to_do"]


async def test_check_setup_reports_contradictory_setpoints(make_house) -> None:
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    hass.config_entries.async_update_entry(entry, data={**entry.data, "comfort_heat": 76.0, "comfort_cool": 74.0})
    tools, _ = await _ours(hass, "homeassistant")
    (zone,) = (await _call(hass, tools[CHECK])).data["zones"]
    checks = {p.get("check") for p in zone["problems"]}
    assert "setpoint_band_inverted_warning" in checks


async def test_check_setup_names_radiant_settings_on_forced_air_heating(make_house) -> None:
    """Issue #1968: Radiant overshoot control on, or the radiator model chosen, for a forced-air zone does nothing."""
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    radiant_checks = {"emitter_overshoot_needs_radiant_heating", "emitter_engine_needs_radiant_heating"}
    tools, _ = await _ours(hass, "homeassistant")
    (zone,) = (await _call(hass, tools[CHECK])).data["zones"]
    assert not radiant_checks & {p.get("check") for p in zone["problems"]}
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "heating_system": "forced_air",
            "emitter_overshoot_control": True,
            "shadow_engine": "emitter",
        },
    )
    (zone,) = (await _call(hass, tools[CHECK])).data["zones"]
    found = {(p["check"], p["setting"]) for p in zone["problems"] if p.get("check") in radiant_checks}
    assert found == {
        ("emitter_overshoot_needs_radiant_heating", "emitter_overshoot_control"),
        ("emitter_engine_needs_radiant_heating", "shadow_engine"),
    }
    hass.config_entries.async_update_entry(entry, data={**entry.data, "heating_system": "radiators"})
    (zone,) = (await _call(hass, tools[CHECK])).data["zones"]
    assert not radiant_checks & {p.get("check") for p in zone["problems"]}


async def test_explain_setting_never_sends_a_secret(make_house) -> None:
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "github_token": SECRET, "notify_service": "notify.mobile_app_jane_phone"}
    )
    tools, _ = await _ours(hass, "homeassistant")
    listed = (await _call(hass, tools[EXPLAIN])).data["settings"]
    assert {"setting": "comfort_heat", "label": "Comfortable Heating"} in listed or any(
        s["setting"] == "comfort_heat" for s in listed
    )
    token = (await _call(hass, tools[EXPLAIN], setting="github_token")).data
    assert token["zones"][0]["current_value"] == "configured"
    notify = (await _call(hass, tools[EXPLAIN], setting="notify_service")).data
    assert notify["zones"][0]["current_value"] == "configured"
    heat = (await _call(hass, tools[EXPLAIN], setting="comfort_heat")).data
    assert (
        heat["zones"][0]["current_value"] == entry.data["comfort_heat"]
        and heat["zones"][0]["current_unit"] == "fahrenheit"
    )
    assert heat["doc"].endswith("#temperature-setpoints") and heat["help"] and heat["explanation"]
    by_label = (await _call(hass, tools[EXPLAIN], setting=heat["label"].upper())).data
    assert by_label["setting"] == "comfort_heat"
    assert "no_match" in (await _call(hass, tools[EXPLAIN], setting="no_such_setting")).data
    everything = [
        (await _call(hass, tools[CHECK])).data,
        (await _call(hass, tools[DESCRIBE])).data,
        listed,
        token,
        notify,
    ]
    text = json.dumps(everything)
    assert SECRET not in text and "jane" not in text


async def test_no_forecast_fix_step_shows_the_setting_and_saves_it_like_the_options_screen(make_house) -> None:
    from homeassistant.components.weather.const import DATA_COMPONENT

    from tests_ha.house.weather import HouseWeather

    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    assert await async_setup_component(hass, "repairs", {})
    bare = type(
        "BareWeather",
        (HouseWeather,),
        {"_attr_unique_id": "ca_bare", "_attr_name": "Bare", "_attr_supported_features": WeatherEntityFeature(0)},
    )
    other = type("OtherWeather", (HouseWeather,), {"_attr_unique_id": "ca_other", "_attr_name": "Other"})
    await hass.data[DATA_COMPONENT].async_add_entities([bare("weather.bare"), other("weather.other")])
    house.weather._attr_supported_features = WeatherEntityFeature(0)
    house.weather.async_write_ha_state()
    await house.coordinator.weather.async_snapshot()
    issue_id = f"weather_no_forecast_{entry.entry_id}"
    registry = ir.async_get(hass)
    assert registry.async_get_issue(CA_DOMAIN, issue_id).is_fixable is True

    manager = hass.data["repairs"]["flow_manager"]
    result = await manager.async_init(CA_DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"
    assert result["description_placeholders"]["entity_id"] == WEATHER_ENTITY
    (field,) = result["data_schema"].schema
    assert str(field) == "weather_entity" and field.default() == WEATHER_ENTITY  # prefilled with the current value
    assert entry.data["weather_entity"] == WEATHER_ENTITY  # showing the step wrote nothing

    result = await manager.async_configure(result["flow_id"], {"weather_entity": "weather.bare"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"weather_entity": "weather_no_forecast_warning"}
    assert entry.data["weather_entity"] == WEATHER_ENTITY

    result = await manager.async_configure(result["flow_id"], {"weather_entity": "weather.other"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data["weather_entity"] == "weather.other"
    assert registry.async_get_issue(CA_DOMAIN, issue_id) is None
    assert registry.async_get_issue(CA_DOMAIN, f"reload_needed_{entry.entry_id}") is not None  # as the options screen


async def test_weather_entity_fix_step_names_the_missing_entity(make_house) -> None:
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    assert await async_setup_component(hass, "repairs", {})
    issue_id = f"weather_entity_not_found_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        CA_DOMAIN,
        issue_id,
        is_fixable=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key="weather_entity_not_found",
        translation_placeholders={"entity_id": "weather.gone"},
        data={"entry_id": entry.entry_id},
    )
    result = await hass.data["repairs"]["flow_manager"].async_init(CA_DOMAIN, context={"issue_id": issue_id})
    assert result["description_placeholders"] == {"entity_id": "weather.gone"}


async def test_a_zone_that_is_not_running_and_install_wide_notices(make_house) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    house = await _house(make_house)
    hass = house.hass
    spare = MockConfigEntry(domain=CA_DOMAIN, title="Spare", data={"climate_entity": "climate.spare"})
    spare.add_to_hass(hass)  # added, never set up
    ir.async_create_issue(
        hass,
        CA_DOMAIN,
        "zone_resolution_ambiguous",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="zone_resolution_ambiguous",
        translation_placeholders={"request": "GET /status", "outcome": "answered for the first zone"},
    )
    ir.async_create_issue(  # no placeholders (an older notice): its text is still given, unfilled
        hass,
        CA_DOMAIN,
        f"thermal_learning_paused_{house.ca_entry.entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="thermal_learning_paused",
    )
    ir.async_ignore_issue(hass, CA_DOMAIN, f"thermal_learning_paused_{house.ca_entry.entry_id}", True)
    ir.async_create_issue(
        hass, "other", "x", is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key="x"
    )  # another integration's notice is never listed
    tools, _ = await _ours(hass, "homeassistant")
    data = (await _call(hass, tools[CHECK])).data
    zones = {z["zone"]: z for z in data["zones"]}
    assert zones["Spare"]["problems"][0]["kind"] == "zone" and "not running" in zones["Spare"]["problems"][0]["problem"]
    (paused,) = [p for p in zones[house.ca_entry.title]["problems"] if p["kind"] == "repair_notice"]
    assert paused["ignored"] is True and "{zone}" in paused["what_to_do"] and paused["can_fix_in_repairs"] is False
    (ambiguous,) = data["whole_install"]
    assert "GET /status" in ambiguous["what_to_do"]
    assert (await _call(hass, tools[CHECK], zone="Nowhere")).error is True
    assert (await _call(hass, tools[EXPLAIN], setting="comfort_heat", zone="Nowhere")).error is True
    described = {z["zone"]: z for z in (await _call(hass, tools[DESCRIBE])).data["zones"]}
    assert described["Spare"]["running"] is False

    engine = house.coordinator.automation_engine
    engine._manual_override_active = True
    engine._grace_active = True
    engine._grace_end_time = dt_util.now() + timedelta(minutes=30)
    house.coordinator.data["entity_health_issues"] = [{"entity_id": "x"}]
    house.coordinator.target_band.current_hold_payload = lambda: {"text": "Held at 66°F until 9:00 PM."}
    zone = (await _call(hass, tools[DESCRIBE], zone=house.ca_entry.title)).data["zones"][0]
    assert any("by hand" in h for h in zone["holds"]) and any(" until " in h for h in zone["holds"])
    assert "Held at 66°F until 9:00 PM." in zone["holds"] and "check the setup" in zone["note"]

    def _broken():
        raise RuntimeError("boom")

    house.coordinator.target_band.current_hold_payload = _broken
    zone = (await _call(hass, tools[DESCRIBE], zone=house.ca_entry.title)).data["zones"][0]
    assert "Held at" not in json.dumps(zone)


async def test_no_tools_for_another_option_or_without_an_assistant(make_house) -> None:
    house = await _house(make_house)
    hass = house.hass
    async_expose_entity(hass, "conversation", CLIMATE_ENTITY, True)
    from custom_components.climate_advisor import llm as ca_llm

    assert ca_llm.async_get_tools(hass, _ctx(), "some_other_api") is None
    no_assistant = llm.LLMContext(platform="test", context=None, language="en", assistant="", device_id=None)
    assert ca_llm.async_get_tools(hass, no_assistant, "assist") is None
