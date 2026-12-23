"""Issue #1888: the Heating system choice is offered when a zone is first set up.

Occupant view: someone with radiators or underfloor heating adding Climate Advisor picks "Radiators" on the first
setup screen, so the zone starts as a radiators zone from day one (the radiator model starts learning at once) instead
of starting as forced air until they find the setting in Configure. Forced air stays the default. Reconfigure (new
thermostat or weather service) never touches the choice, and Configure > Core Settings shows what was chosen.

Unit tier: the REAL step handlers, with ``vol.Optional`` / ``SelectSelectorConfig`` recorded rather than the built
schema introspected (CI's unit tier may run with voluptuous mocked; same approach as ``TestUnitStepDefault``).
"""

from __future__ import annotations

import asyncio
import importlib
from typing import Any
from unittest.mock import MagicMock, patch

_MOD = "custom_components.climate_advisor.config_flow"

_CORE = {
    "weather_entity": "weather.forecast_home",
    "climate_entity": "climate.living_room",
    "notify_service": "notify.notify",
}


def _mod():
    return importlib.import_module(_MOD)


def _config_flow(data: dict | None = None):
    from custom_components.climate_advisor.config_flow import ClimateAdvisorConfigFlow

    flow = object.__new__(ClimateAdvisorConfigFlow)
    flow._data = dict(data or {})
    flow.unique_id = None
    hass = MagicMock()
    hass.config_entries.async_entries = MagicMock(return_value=[])
    flow.hass = hass
    return flow


def _record_fields(run) -> tuple[list[str], dict[str, Any], list[dict[str, Any]], Any]:
    """Run ``run()`` while recording each schema key (in order), its default, and every SelectSelectorConfig."""
    mod = _mod()
    order: list[str] = []
    defaults: dict[str, Any] = {}
    selects: list[dict[str, Any]] = []

    def _marker(key, **kwargs):
        order.append(key)
        defaults[key] = kwargs.get("default")
        return key

    def _select(**kwargs):
        selects.append(kwargs)
        return MagicMock()

    with (
        patch.object(mod.vol, "Required", side_effect=_marker),
        patch.object(mod.vol, "Optional", side_effect=_marker),
        patch.object(mod.selector, "SelectSelectorConfig", side_effect=_select),
    ):
        result = run()
    return order, defaults, selects, result


class TestSetupStepOffersHeatingSystem:
    def test_the_first_setup_screen_has_the_heating_system_dropdown_defaulting_to_forced_air(self):
        flow = _config_flow()
        order, defaults, selects, result = _record_fields(lambda: asyncio.run(flow.async_step_user(None)))
        assert result["type"] == "form" and result["step_id"] == "user"
        assert "heating_system" in order, "the setup step must offer the heating system"
        assert defaults["heating_system"] == "forced_air"
        # Right after the thermostat, before the notify service
        assert order == ["weather_entity", "climate_entity", "heating_system", "notify_service"]
        heating = [s for s in selects if s.get("translation_key") == "heating_system"]
        assert len(heating) == 1
        mod = _mod()
        assert heating[0]["options"] == ["forced_air", "radiators", "underfloor", "room_heater"]
        assert heating[0]["mode"] == mod.selector.SelectSelectorMode.DROPDOWN

    def test_configure_core_settings_uses_the_same_choices(self):
        flow = _options_flow({**_CORE, "temp_unit": "fahrenheit"})
        _order, _defaults, selects, _result = _record_fields(lambda: asyncio.run(flow.async_step_core(None)))
        setup_flow = _config_flow()
        _o, _d, setup_selects, _r = _record_fields(lambda: asyncio.run(setup_flow.async_step_user(None)))
        pick = [s for s in selects if s.get("translation_key") == "heating_system"]
        setup_pick = [s for s in setup_selects if s.get("translation_key") == "heating_system"]
        assert pick == setup_pick

    def test_the_choice_made_at_setup_is_kept_for_the_new_zone(self):
        flow = _config_flow()
        result = asyncio.run(flow.async_step_user({**_CORE, "heating_system": "radiators"}))
        assert result["step_id"] == "unit"
        assert flow._data["heating_system"] == "radiators"

    def test_the_created_zone_holds_the_choice_and_reads_as_a_radiator_zone(self):
        from custom_components.climate_advisor import prediction_engines

        flow = _config_flow()
        asyncio.run(flow.async_step_user({**_CORE, "heating_system": "underfloor"}))
        result = asyncio.run(
            flow.async_step_schedule(
                {
                    "zone_name": "Downstairs",
                    "wake_time": "06:30:00",
                    "sleep_time": "22:30:00",
                    "briefing_time": "06:00:00",
                }
            )
        )
        assert result["type"] == "create_entry"
        assert result["data"]["heating_system"] == "underfloor"
        # The coordinator is built from dict(entry.data): the radiator / underfloor model runs from day one.
        assert prediction_engines.is_emitter_system(dict(result["data"])) is True


class TestReconfigureLeavesHeatingSystemAlone:
    def test_reconfigure_form_does_not_offer_it(self):
        entry = MagicMock()
        entry.data = {**_CORE, "heating_system": "radiators"}
        entry.title = "Downstairs"
        entry.entry_id = "e1"
        flow = _config_flow()
        flow._get_reconfigure_entry = lambda: entry
        order, _defaults, _selects, result = _record_fields(lambda: asyncio.run(flow.async_step_reconfigure(None)))
        assert result["step_id"] == "reconfigure"
        assert "heating_system" not in order

    def test_reconfigure_save_never_writes_it(self):
        entry = MagicMock()
        entry.data = {**_CORE, "heating_system": "radiators"}
        entry.title = "Downstairs"
        entry.entry_id = "e1"
        flow = _config_flow()
        flow._get_reconfigure_entry = lambda: entry
        saved: dict = {}

        def _save(e, **kwargs):
            saved.update(kwargs)
            return {"type": "abort", "reason": "reconfigure_successful"}

        flow.async_update_reload_and_abort = _save
        result = asyncio.run(flow.async_step_reconfigure({**_CORE, "climate_entity": "climate.new"}))
        assert result["reason"] == "reconfigure_successful"
        assert "heating_system" not in saved["data_updates"]


def _options_flow(entry_data: dict):
    from custom_components.climate_advisor.config_flow import ClimateAdvisorOptionsFlow

    flow = object.__new__(ClimateAdvisorOptionsFlow)
    flow._updates = {}
    flow._removed = set()
    flow._editing_schedule_id = None
    flow._editing_room_id = None
    entry = MagicMock()
    entry.data = dict(entry_data)
    entry.title = "Downstairs"
    entry.entry_id = "e1"
    flow.config_entry = entry
    flow.hass = MagicMock()
    return flow


class TestCoreSettingsShowsTheSetupChoice:
    def test_core_settings_defaults_to_the_value_chosen_at_setup(self):
        setup = _config_flow()
        asyncio.run(setup.async_step_user({**_CORE, "heating_system": "radiators"}))
        flow = _options_flow({**setup._data, "temp_unit": "fahrenheit"})
        _order, defaults, _selects, result = _record_fields(lambda: asyncio.run(flow.async_step_core(None)))
        assert result["step_id"] == "core"
        assert defaults["heating_system"] == "radiators"
