"""Issue #1968: check_setup names a radiator / underfloor only setting turned on for other heating.

Occupant view: someone turns on Radiant overshoot control (or picks the Radiator / underfloor model as Prediction or
Comparison engine) for a zone heated by a furnace or heat pump, or later switches Heating system back to forced air.
The setting then does nothing: ``AutomationEngine.emitter_alpha_enabled`` needs radiators or underfloor, and
``prediction_engines.primary_id`` / ``shadow_id`` fall back to the Standard model / no comparison. Before this fix,
Home Assistant's assistant said the zone was set up fine. Now check_setup says the setting does nothing here and how
to fix it. A radiator or underfloor zone, or the setting off, gives no finding. Real-HA coverage:
``tests_ha/test_assistant_helper_1864.py``.
"""

from __future__ import annotations

import pytest

from custom_components.climate_advisor import assistant_helper as ah
from custom_components.climate_advisor import prediction_engines
from custom_components.climate_advisor.const import (
    CONF_EMITTER_OVERSHOOT_CONTROL,
    CONF_HEATING_SYSTEM,
    CONF_PRIMARY_ENGINE,
    CONF_SHADOW_ENGINE,
    ENGINE_EMITTER,
    ENGINE_NONE,
    ENGINE_V4,
    HEATING_SYSTEM_FORCED_AIR,
    HEATING_SYSTEM_RADIATORS,
    HEATING_SYSTEM_UNDERFLOOR,
)

OVERSHOOT = "emitter_overshoot_needs_radiant_heating"
ENGINE = "emitter_engine_needs_radiant_heating"

# heating_system values that make the settings do nothing: forced air, an entry from before the option (missing), an
# unknown stored value
NOT_RADIANT = [{CONF_HEATING_SYSTEM: HEATING_SYSTEM_FORCED_AIR}, {}, {CONF_HEATING_SYSTEM: "steam"}]
RADIANT = [{CONF_HEATING_SYSTEM: HEATING_SYSTEM_RADIATORS}, {CONF_HEATING_SYSTEM: HEATING_SYSTEM_UNDERFLOOR}]


def _checks(config: dict) -> list[tuple[str, str]]:
    return [(p["check"], p["setting"]) for p in ah.radiant_only_setting_problems(config)]


@pytest.mark.parametrize("heating", NOT_RADIANT)
def test_overshoot_control_on_without_radiant_heating_is_named(heating: dict) -> None:
    (problem,) = ah.radiant_only_setting_problems({**heating, CONF_EMITTER_OVERSHOOT_CONTROL: True})
    assert problem["kind"] == "setting"
    assert (problem["check"], problem["setting"]) == (OVERSHOOT, CONF_EMITTER_OVERSHOOT_CONTROL)
    assert "does nothing here" in problem["problem"]
    assert "Configure > Core Settings" in problem["what_to_do"]
    assert "turn Radiant overshoot control off" in problem["what_to_do"]


@pytest.mark.parametrize("heating", RADIANT)
def test_radiant_zone_gives_no_finding(heating: dict) -> None:
    config = {
        **heating,
        CONF_EMITTER_OVERSHOOT_CONTROL: True,
        CONF_PRIMARY_ENGINE: ENGINE_EMITTER,
        CONF_SHADOW_ENGINE: ENGINE_V4,
    }
    assert _checks(config) == []


@pytest.mark.parametrize("heating", NOT_RADIANT + RADIANT)
def test_settings_off_or_defaults_give_no_finding(heating: dict) -> None:
    assert _checks(heating) == []
    assert _checks({**heating, CONF_EMITTER_OVERSHOOT_CONTROL: False}) == []
    assert _checks({**heating, CONF_PRIMARY_ENGINE: ENGINE_V4, CONF_SHADOW_ENGINE: ENGINE_NONE}) == []


@pytest.mark.parametrize("heating", NOT_RADIANT)
def test_radiant_engine_without_radiant_heating_is_named(heating: dict) -> None:
    primary = ah.radiant_only_setting_problems({**heating, CONF_PRIMARY_ENGINE: ENGINE_EMITTER})
    assert [(p["check"], p["setting"]) for p in primary] == [(ENGINE, CONF_PRIMARY_ENGINE)]
    assert "Standard model (v4) is used instead" in primary[0]["problem"]
    assert "choose another Prediction engine" in primary[0]["what_to_do"]
    shadow = ah.radiant_only_setting_problems({**heating, CONF_SHADOW_ENGINE: ENGINE_EMITTER})
    assert [(p["check"], p["setting"]) for p in shadow] == [(ENGINE, CONF_SHADOW_ENGINE)]
    assert "no comparison runs" in shadow[0]["problem"]


def test_all_three_at_once_are_each_named() -> None:
    config = {
        CONF_HEATING_SYSTEM: HEATING_SYSTEM_FORCED_AIR,
        CONF_EMITTER_OVERSHOOT_CONTROL: True,
        CONF_PRIMARY_ENGINE: ENGINE_EMITTER,
        CONF_SHADOW_ENGINE: ENGINE_EMITTER,
    }
    assert _checks(config) == [
        (OVERSHOOT, CONF_EMITTER_OVERSHOOT_CONTROL),
        (ENGINE, CONF_PRIMARY_ENGINE),
        (ENGINE, CONF_SHADOW_ENGINE),
    ]


@pytest.mark.parametrize("heating", NOT_RADIANT + RADIANT)
def test_the_engine_finding_matches_what_production_actually_runs(heating: dict) -> None:
    """The check and the engine registry agree: a finding exactly when the stored emitter choice is not used."""
    for key, resolve in (
        (CONF_PRIMARY_ENGINE, prediction_engines.primary_id),
        (CONF_SHADOW_ENGINE, prediction_engines.shadow_id),
    ):
        config = {**heating, key: ENGINE_EMITTER}
        named = (ENGINE, key) in _checks(config)
        assert named == (resolve(config) != ENGINE_EMITTER), (heating, key)
