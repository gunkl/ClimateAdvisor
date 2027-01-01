"""Issue #1941: an on/off helper (``input_boolean``) as the whole-house fan.

Occupant story: a fan Climate Advisor cannot switch directly is run by the home's own automation. The occupant makes an
on/off helper, picks it as the whole-house fan, and the automation follows the helper. The setup and options pickers
must offer helpers; Climate Advisor turns the helper on and off with the helper's own services and reads it like a
switch; the fireplace signal can never be that helper (a fireplace turn-off would switch the fan).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

from custom_components.climate_advisor.const import (
    CONF_FAN_ENTITY,
    CONF_FAN_MODE,
    CONFIG_METADATA,
    FAN_MODE_WHOLE_HOUSE,
    WHF_ENTITY_DOMAINS,
)
from custom_components.climate_advisor.fan_status import fan_entity_on
from custom_components.climate_advisor.fireplace import signal_is_control_entity
from tests.test_config_flow import FULL_CONFIG, _make_config_flow, _make_options_flow
from tests.test_fan_control import _make_automation_engine

_PKG = Path(__file__).resolve().parents[1] / "custom_components" / "climate_advisor"
_HELPER = "input_boolean.whf_helper"


def _fan_entity_domains(run_step) -> list[str]:
    """The domain list the step's Fan Entity picker was built with (the selector stub records its calls)."""
    from homeassistant.helpers import selector

    selector.EntitySelectorConfig.reset_mock()
    asyncio.run(run_step())
    domains = [
        c.kwargs.get("domain")
        for c in selector.EntitySelectorConfig.call_args_list
        if "fan" in (c.kwargs.get("domain") or [])
    ]
    assert domains, "the step builds a fan picker"
    return domains[0]


def test_the_setup_picker_offers_an_on_off_helper() -> None:
    flow = _make_config_flow()
    flow._whf_acknowledged = {}
    assert _fan_entity_domains(lambda: flow.async_step_sensors(None)) == ["fan", "switch", "input_boolean"]


def test_the_options_picker_offers_an_on_off_helper() -> None:
    flow, _ = _make_options_flow(dict(FULL_CONFIG))
    assert _fan_entity_domains(lambda: flow.async_step_sensors(None)) == list(WHF_ENTITY_DOMAINS)
    assert "input_boolean" in WHF_ENTITY_DOMAINS


def test_the_helper_is_turned_on_and_off_with_its_own_services() -> None:
    engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: _HELPER})
    state = MagicMock()
    state.state = "off"
    engine.hass.states.get = MagicMock(return_value=state)
    engine.fan_owner.physical_state = MagicMock(return_value=None)
    assert asyncio.run(engine.fan_owner._command_whf_control_entity(True, reason="test")) is True
    state.state = "on"
    assert asyncio.run(engine.fan_owner._command_whf_control_entity(False, reason="test")) is True
    calls = [c.args for c in engine.hass.services.async_call.call_args_list]
    assert calls == [
        ("input_boolean", "turn_on", {"entity_id": _HELPER}),
        ("input_boolean", "turn_off", {"entity_id": _HELPER}),
    ]


def test_the_helper_reads_like_a_switch() -> None:
    on, off = MagicMock(), MagicMock()
    on.state, on.attributes = "on", {}
    off.state, off.attributes = "off", {}
    assert fan_entity_on(on) is True
    assert fan_entity_on(off) is False


def test_the_fireplace_signal_can_never_be_the_fan_helper() -> None:
    zones = [{CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: _HELPER}]
    assert signal_is_control_entity(_HELPER, zones) is True
    assert signal_is_control_entity("input_boolean.fireplace_on", zones) is False


def test_the_help_text_names_the_helper_in_every_catalog() -> None:
    english = CONFIG_METADATA[CONF_FAN_ENTITY]["description"]
    assert "input_boolean" in english and "'both'" not in english
    settings = json.loads((_PKG / "frontend/i18n/settings/en.json").read_text(encoding="utf-8"))
    assert settings["settings.fan_entity.description"] == english
    strings = json.loads((_PKG / "strings.json").read_text(encoding="utf-8"))
    for top in ("config", "options"):
        assert "helper" in strings[top]["step"]["sensors"]["data_description"][CONF_FAN_ENTITY]
    for path in sorted((_PKG / "translations").glob("*.json")):
        catalog = json.loads(path.read_text(encoding="utf-8"))
        text = catalog["config"]["step"]["sensors"]["data_description"][CONF_FAN_ENTITY]
        assert text and "switch entity to control" not in text, path.name
