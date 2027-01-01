"""Issue #1915: the comfort, away, sleep and vacation temperatures as Home Assistant ``number`` entities, applied live.

Occupant story: an automation (a nap schedule, a work-from-home day) changes a comfort temperature during the day. The
eight entities show the Configure values in the zone's unit, saving a change keeps it for good (the same config keys
Configure writes) and applies at once without a reload or a "reload needed" notice, writing back the value shown never
drifts a °C zone, and only impossible values are refused, with an error the automation sees.
The real-HA tier is ``tests_ha/test_temperature_entities_1915.py``.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import _async_apply_schedule_times, assistant_helper, config_flow
from custom_components.climate_advisor import number as number_platform
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.temperature_settings import (
    REFUSE_HEAT_NOT_BELOW_COOL,
    REFUSE_OUT_OF_RANGE,
    TEMPERATURE_SETTING_KEYS,
    changes,
    refusal,
    setting_f,
    shown,
    stored_f,
    usable_settings,
)

_CFG = {
    "climate_entity": "climate.t",
    "temp_unit": "fahrenheit",
    "comfort_heat": 68.0,
    "comfort_cool": 75.0,
    "setback_heat": 60.0,
    "setback_cool": 80.0,
    "sleep_heat": 64.0,
    "sleep_cool": 72.0,
}


# ---------------------------------------------------------------- the pure rules


def test_a_blank_vacation_temperature_is_the_one_vacation_uses():
    assert setting_f(_CFG, "vacation_heat") == 57.0  # Away heat - 3 °F
    assert setting_f(_CFG, "vacation_cool") == 83.0  # Away cool + 3 °F
    assert setting_f({**_CFG, "vacation_heat": 50}, "vacation_heat") == 50.0
    assert setting_f({}, "comfort_heat") == 68.0  # never chosen: the Configure default


def test_celsius_shows_two_decimals_and_writing_the_shown_value_back_keeps_the_stored_fahrenheit():
    cfg = {**_CFG, "temp_unit": "celsius", "comfort_heat": 70.0}
    assert shown(70.0, "celsius") == 21.11
    assert stored_f(21.11, cfg, "comfort_heat", "celsius") == 70.0
    assert stored_f(21.1, cfg, "comfort_heat", "celsius") == 70.0  # as a dashboard rounds it
    assert stored_f(21.5, cfg, "comfort_heat", "celsius") == pytest.approx(70.7)
    assert stored_f(71, _CFG, "comfort_heat", "fahrenheit") == 71.0
    # a blank vacation side written back as shown stores the value in force
    assert stored_f(shown(57.0, "celsius"), cfg, "vacation_heat", "celsius") == 57.0


@pytest.mark.parametrize(
    ("key", "value_f", "reason"),
    [
        ("comfort_heat", 39.0, REFUSE_OUT_OF_RANGE),
        ("comfort_cool", 96.0, REFUSE_OUT_OF_RANGE),
        ("comfort_heat", 75.0, REFUSE_HEAT_NOT_BELOW_COOL),  # heat at cool
        ("comfort_cool", 67.0, REFUSE_HEAT_NOT_BELOW_COOL),  # cool below heat
        ("setback_heat", 81.0, REFUSE_HEAT_NOT_BELOW_COOL),
        ("sleep_cool", 64.0, REFUSE_HEAT_NOT_BELOW_COOL),
        ("vacation_heat", 83.0, REFUSE_HEAT_NOT_BELOW_COOL),  # against the blank cool side in force (Away + 3)
    ],
)
def test_only_impossible_values_are_refused(key, value_f, reason):
    refused = refusal(key, value_f, _CFG, "fahrenheit")
    assert refused is not None and refused[0] == reason


@pytest.mark.parametrize(
    ("key", "value_f"),
    [
        ("comfort_heat", 74.0),  # a 1 °F gap: Configure warns, it is saved
        ("setback_heat", 70.0),  # Away warmer than home: a warning, saved
        ("vacation_heat", 42.0),  # the frozen-pipe advisory: saved
        ("comfort_heat", 40.0),
        ("comfort_cool", 95.0),
    ],
)
def test_softer_findings_are_not_refused(key, value_f):
    assert refusal(key, value_f, _CFG, "fahrenheit") is None


def test_refusal_placeholders_are_in_the_zones_unit():
    _reason, params = refusal("comfort_heat", 100.0, {**_CFG, "temp_unit": "celsius"}, "celsius")
    assert params == {"value": "37.78 °C", "minimum": "4.44 °C", "maximum": "35 °C"}


def test_changes_reads_a_saved_entry():
    assert changes(_CFG, {**_CFG, "comfort_heat": 70}) == {"comfort_heat": (68.0, 70.0)}
    assert changes(_CFG, {"zone_name": "x"}) == {}  # a required temperature missing is not a change
    assert changes({**_CFG, "vacation_heat": 50.0}, _CFG) == {"vacation_heat": (50.0, None)}  # cleared in Configure


# ---------------------------------------------------------------- the coordinator


def _coordinator(**config):
    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.config = {**_CFG, **config}
    coord._zone_log_id = lambda: "zone1"
    coord.hass = MagicMock()
    coord._entry_id = "zone1"
    coord._spawn = MagicMock(side_effect=lambda coro: coro.close())
    coord.async_update_listeners = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.pre_cool.scheduled = False
    return coord


def test_a_change_applies_live_and_re_runs_the_plan(caplog):
    coord = _coordinator()
    with caplog.at_level(logging.INFO):
        assert coord.apply_temperature_settings({**coord.config, "comfort_heat": 70.0}) is True
    assert coord.config["comfort_heat"] == 70.0
    coord._spawn.assert_called_once()  # the refresh: the plan is re-run now
    coord.async_update_listeners.assert_called_once()
    assert "comfort_heat 68 -> 70 F -- applied now" in caplog.text
    assert coord.apply_temperature_settings(dict(coord.config)) is False  # nothing changed: nothing re-run
    coord._spawn.assert_called_once()


def test_a_vacation_temperature_cleared_in_configure_is_blank_again():
    coord = _coordinator(vacation_heat=50.0)
    data = {k: v for k, v in coord.config.items() if k != "vacation_heat"}
    assert coord.apply_temperature_settings(data) is True
    assert "vacation_heat" not in coord.config
    assert coord.temperature_setting("vacation_heat") == 57.0


def test_a_sleep_change_re_plans_a_pending_pre_cool():
    coord = _coordinator()
    coord.pre_cool.replan = MagicMock(return_value=["the overnight pre-cool was re-planned"])
    coord.apply_temperature_settings({**coord.config, "sleep_cool": 71.0})
    coord.pre_cool.replan.assert_called_once()
    coord.pre_cool.replan.reset_mock()
    coord.apply_temperature_settings({**coord.config, "setback_heat": 58.0})
    coord.pre_cool.replan.assert_not_called()


def test_saving_writes_the_entry_key_configure_uses_and_does_not_reload():
    coord = _coordinator()
    entry = MagicMock()
    entry.data = {**_CFG, "zone_name": "Home"}
    coord.hass.config_entries.async_get_entry.return_value = entry
    asyncio.run(coord.async_set_temperature_setting("comfort_cool", 76.0))
    (_, kwargs) = coord.hass.config_entries.async_update_entry.call_args
    assert kwargs["data"] == {**_CFG, "zone_name": "Home", "comfort_cool": 76.0}
    coord.hass.config_entries.async_reload.assert_not_called()
    assert coord.config["comfort_cool"] == 76.0


def test_the_entry_update_listener_applies_the_temperatures():
    coord = _coordinator()
    coord.apply_schedule_time = MagicMock()
    coord.sources.apply_heat_source = MagicMock()
    coord.fireplace.apply_blower_circulation = MagicMock()
    coord.fireplace.apply_heat_hold = MagicMock()
    entry = MagicMock()
    entry.runtime_data = coord
    entry.data = {**_CFG, "sleep_heat": 62.0}
    asyncio.run(_async_apply_schedule_times(MagicMock(), entry))
    assert coord.config["sleep_heat"] == 62.0


def test_resubmitting_saved_sleep_temperature_leaves_reload_repairs_alone(monkeypatch):
    """A second Submit changes nothing. It must neither request a reload nor clear a pending one."""
    registry = MagicMock()
    monkeypatch.setattr(config_flow, "ir", registry)
    hass = MagicMock()
    entry = MagicMock(data=dict(_CFG))
    saved = {**_CFG, "sleep_heat": 63.0}

    config_flow.commit_zone_settings(hass, entry, saved)
    entry.data = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert entry.data["sleep_heat"] == 63.0
    registry.async_create_issue.assert_not_called()

    config_flow.commit_zone_settings(hass, entry, dict(entry.data))
    registry.async_create_issue.assert_not_called()
    registry.async_delete_issue.assert_not_called()


def test_a_configure_save_of_only_temperatures_needs_no_reload():
    assert set(TEMPERATURE_SETTING_KEYS) <= config_flow.LIVE_SETTING_KEYS
    hass = MagicMock()
    entry = MagicMock()
    entry.data = dict(_CFG)
    config_flow.commit_zone_settings(hass, entry, {**_CFG, "comfort_heat": 69.0, "vacation_cool": 85.0})
    hass.config_entries.async_update_entry.assert_called_once()
    config_flow.ir.async_create_issue.reset_mock()
    config_flow.commit_zone_settings(hass, entry, {**_CFG, "threshold_hot": 90})
    config_flow.ir.async_create_issue.assert_called_once()


# ---------------------------------------------------------------- the entities


def _entities(coord) -> list:
    entry = MagicMock()
    entry.entry_id = "zone1"
    entry.title = "Living Room"
    entry.runtime_data = coord
    added: list = []
    asyncio.run(number_platform.async_setup_entry(MagicMock(), entry, added.extend))
    for ent in added:
        ent.async_write_ha_state = MagicMock()
        ent.hass = MagicMock()
    return added


def _coord_for_entities(**config):
    coord = MagicMock()
    coord.config = {**_CFG, **config}
    coord.temperature_setting = lambda key: setting_f(coord.config, key)

    async def _save(key, value_f):
        coord.config[key] = value_f

    coord.async_set_temperature_setting = AsyncMock(side_effect=_save)
    return coord


def test_eight_entities_with_the_documented_identity():
    from homeassistant.const import EntityCategory

    ents = _entities(_coord_for_entities())
    assert [e._attr_unique_id for e in ents] == [f"zone1_{k}" for k in TEMPERATURE_SETTING_KEYS]
    for ent in ents:
        assert ent._attr_translation_key == ent._attr_unique_id.removeprefix("zone1_")
        assert ent._attr_entity_category is EntityCategory.CONFIG
        assert ent.available is True
        assert (ent._attr_native_min_value, ent._attr_native_max_value, ent._attr_native_step) == (40.0, 95.0, 1)
    assert number_platform.PARALLEL_UPDATES == 0


def test_the_entities_show_the_zones_unit_and_the_vacation_in_force():
    ents = {e._key: e for e in _entities(_coord_for_entities(temp_unit="celsius", comfort_heat=70.0))}
    assert ents["comfort_heat"].native_value == 21.11
    assert ents["comfort_heat"]._attr_native_unit_of_measurement == "°C"
    assert ents["comfort_heat"]._attr_native_step == 0.5
    assert ents["vacation_heat"].native_value == shown(57.0, "celsius")


def test_a_set_saves_the_fahrenheit_value_and_writes_the_state():
    coord = _coord_for_entities()
    ent = {e._key: e for e in _entities(coord)}["comfort_heat"]
    asyncio.run(ent.async_set_native_value(70.0))
    coord.async_set_temperature_setting.assert_awaited_once_with("comfort_heat", 70.0)
    ent.async_write_ha_state.assert_called_once()


def test_a_celsius_set_of_the_shown_value_does_not_drift():
    coord = _coord_for_entities(temp_unit="celsius", comfort_heat=70.0)
    ent = {e._key: e for e in _entities(coord)}["comfort_heat"]
    asyncio.run(ent.async_set_native_value(ent.native_value))
    coord.async_set_temperature_setting.assert_awaited_once_with("comfort_heat", 70.0)


@pytest.mark.parametrize(("key", "value"), [("comfort_heat", 75.0), ("sleep_cool", 63.0), ("comfort_heat", 30.0)])
def test_an_impossible_value_raises_a_translated_error_and_saves_nothing(key, value):
    from homeassistant.exceptions import ServiceValidationError

    coord = _coord_for_entities()
    ent = {e._key: e for e in _entities(coord)}[key]
    with pytest.raises(ServiceValidationError) as err:
        asyncio.run(ent.async_set_native_value(value))
    assert err.value.translation_domain == "climate_advisor"
    assert err.value.translation_key in (REFUSE_OUT_OF_RANGE, REFUSE_HEAT_NOT_BELOW_COOL)
    coord.async_set_temperature_setting.assert_not_awaited()
    ent.async_write_ha_state.assert_not_called()


def test_a_soft_finding_is_saved_and_logged(caplog, monkeypatch):
    monkeypatch.setattr(
        config_flow, "_setpoint_warnings", lambda _h, _c, values: {"comfort_cool": "setpoint_band_narrow_warning"}
    )
    coord = _coord_for_entities()
    ent = {e._key: e for e in _entities(coord)}["comfort_cool"]
    with caplog.at_level(logging.WARNING):
        asyncio.run(ent.async_set_native_value(70.0))
    coord.async_set_temperature_setting.assert_awaited_once_with("comfort_cool", 70.0)
    assert "Configure would warn about: comfort_cool (setpoint_band_narrow_warning)" in caplog.text


def test_the_refusal_messages_exist_in_every_language():
    import json
    from pathlib import Path

    folder = Path(config_flow.__file__).parent / "translations"
    for path in folder.glob("*.json"):
        exceptions = json.loads(path.read_text(encoding="utf-8"))["exceptions"]
        for key in (REFUSE_OUT_OF_RANGE, REFUSE_HEAT_NOT_BELOW_COOL):
            assert exceptions[key]["message"], (path.name, key)


# ---------------------------------------------------------------- the assistant helper


def test_explain_setting_says_the_temperature_is_also_an_entity():
    out = assistant_helper.explain_setting("comfort_heat", {}, dict(_CFG))
    assert "number entity" in out["also_settable_from"] and "_comfort_heat" in out["also_settable_from"]
    assert "also_settable_from" not in assistant_helper.explain_setting("briefing_time", {}, dict(_CFG))


def test_a_stored_value_that_is_not_a_number_reads_as_the_default():
    assert setting_f({"comfort_heat": "warm"}, "comfort_heat") == 68.0
    assert setting_f({"comfort_heat": True}, "comfort_heat") == 68.0


def test_a_failing_findings_read_never_fails_the_saved_change(monkeypatch):
    def _boom(*_a):
        raise RuntimeError("thermostat gone")

    monkeypatch.setattr(config_flow, "_setpoint_warnings", _boom)
    coord = _coord_for_entities()
    ent = {e._key: e for e in _entities(coord)}["comfort_cool"]
    asyncio.run(ent.async_set_native_value(76.0))
    coord.async_set_temperature_setting.assert_awaited_once_with("comfort_cool", 76.0)
    ent.async_write_ha_state.assert_called_once()


def test_a_failing_pre_cool_replan_never_blocks_the_change():
    coord = _coordinator()
    coord.pre_cool.replan = MagicMock(side_effect=RuntimeError("boom"))
    assert coord.apply_temperature_settings({**coord.config, "sleep_heat": 63.0}) is True
    assert coord.config["sleep_heat"] == 63.0


def test_a_coordinator_without_a_config_changes_nothing():
    coord = _coordinator()
    coord.config = None
    assert coord.apply_temperature_settings(dict(_CFG)) is False


# ---------------------------------------------------------------- values that are not numbers

_NOT_FINITE = [float("nan"), float("inf"), float("-inf")]


@pytest.mark.parametrize("value", _NOT_FINITE)
@pytest.mark.parametrize("key", TEMPERATURE_SETTING_KEYS)
@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
def test_a_temperature_that_is_not_a_number_is_refused(key, value, unit):
    cfg = {**_CFG, "temp_unit": unit}
    found = refusal(key, stored_f(value, cfg, key, unit), cfg, unit)
    assert found is not None and found[0] == REFUSE_OUT_OF_RANGE


@pytest.mark.parametrize("value", [None, "x", *_NOT_FINITE])
def test_a_zone_runs_on_the_default_when_a_saved_temperature_is_not_usable(value, caplog):
    saved = {**_CFG, "comfort_heat": value, "setback_cool": value, "vacation_heat": value}
    running = usable_settings(saved)
    assert (running["comfort_heat"], running["setback_cool"], running["comfort_cool"]) == (68.0, 79.0, 75.0)
    assert setting_f(running, "vacation_heat") == 57.0  # as if left blank
    assert setting_f(saved, "comfort_heat") == 68.0
    assert "comfort_heat" in caplog.text


def test_numbers_that_are_not_finite_are_left_out_at_any_depth():
    nan = float("nan")
    running = usable_settings(
        {**_CFG, "rooms": [{"id": "a", "offset": nan, "name": "A"}], "arrival_grace_minutes": nan}
    )
    assert running["rooms"] == [{"id": "a", "name": "A"}] and "arrival_grace_minutes" not in running
    assert usable_settings(_CFG) == _CFG


def test_saving_a_section_keeps_the_saved_value_over_one_that_is_not_a_number():
    entry = MagicMock(data=dict(_CFG))
    hass = MagicMock()
    config_flow.commit_zone_settings(hass, entry, {**_CFG, "comfort_heat": float("nan"), "comfort_cool": 77.0})
    saved = hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert (saved["comfort_heat"], saved["comfort_cool"]) == (68.0, 77.0)
