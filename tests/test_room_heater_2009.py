"""Heating system "Single room heater": one heater without ducts (Issue #2009).

Occupant outcomes: no register or valve advice for a home that has neither, cooler rooms away from the heater explained
as normal, no blower features, an air conditioner in the same zone advised as before, and a home that switches from
radiators keeps its learning and its chosen prediction engine. Homes on the other heating systems see no change.
"""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from pathlib import Path

import pytest

from custom_components.climate_advisor import (
    api,
    emitter_limiter,
    emitter_shadow,
    indoor_temp,
    prediction_engines,
    source_learning,
)
from custom_components.climate_advisor import assistant_helper as ah
from custom_components.climate_advisor.const import (
    EMITTER_HEATING_SYSTEMS,
    HEATING_SYSTEM_OPTIONS,
    VALVE_HEATING_SYSTEMS,
)
from tests.test_rooms_api_1353 import NOW, _coord, _request, stand_in_inputs  # noqa: F401 - an autouse fixture
from tools.sim_harness import room_heater_sweep as sweep

ROOM_HEATER = "room_heater"
_VIEW = Path(api.__file__).parent / "frontend" / "ca_rooms_view.js"


def _rows(season: str, gap: float) -> list[dict]:
    """8 h running, then 8 h idle with the Office ``gap`` F outside its 69-74 F target."""
    temp = 69.0 + gap if gap < 0 else 74.0 + gap
    return [
        {
            "ts": (NOW - timedelta(minutes=30 * (32 - i))).isoformat(),
            "hvac": season if i < 16 else "idle",
            "indoor_sensors": {"climate.z": 71.0},
            "room_temps": {"r1": temp},
            "lower": 69.0,
            "upper": 74.0,
        }
        for i in range(32)
    ]


def _payload(system: str, season: str = "heating", gap: float = -2.0, unit: str = "fahrenheit") -> dict:
    coord = _coord(rows=_rows(season, gap), config={"heating_system": system})
    coord.room_balance_inputs.return_value["unit"] = unit
    hass = _request({"z1": coord}).app["hass"]
    return asyncio.run(api.async_rooms_payload(hass, coord))


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
@pytest.mark.parametrize(("gap", "advice"), [(-2.0, "cooler_is_normal"), (2.0, "warmer_is_normal"), (0.0, "balanced")])
def test_a_gap_while_heating_is_explained_and_never_ranked_as_a_change(gap: float, advice: str, unit: str) -> None:
    if gap == 0.0:
        gap = -0.0001  # on the edge of its target
    payload = _payload(ROOM_HEATER, gap=gap, unit=unit)
    block = payload["rooms"][0]["heating"]
    assert (block["advice"], block["caution"]) == (advice, None)
    assert payload["suggestions"] == []
    if advice != "balanced":  # the measured gap is still there
        assert abs(payload["rooms"][0]["between_runs"]["d7"]["gap"]) == pytest.approx(2.0 if unit[0] == "f" else 1.1)


def test_an_air_conditioner_in_the_zone_is_advised_as_before() -> None:
    ours, forced = _payload(ROOM_HEATER, "cooling", 2.0), _payload("forced_air", "cooling", 2.0)
    assert ours["rooms"][0]["cooling"]["advice"] == "open_more"
    assert ours["rooms"] == forced["rooms"] and ours["suggestions"] == forced["suggestions"] != []


def test_the_other_heating_systems_keep_their_advice() -> None:
    for system in ("forced_air", "radiators", "underfloor"):
        assert _payload(system)["rooms"][0]["heating"]["advice"] == "open_more"


def test_the_card_and_the_assistant_agree_on_which_heating_has_valves() -> None:
    line = next(ln for ln in _VIEW.read_text(encoding="utf-8").splitlines() if "function valveZone" in ln)
    assert tuple(re.findall(r"'(\w+)'", line)) == VALVE_HEATING_SYSTEMS


# ----------------------------------------------------------------------------------------------- blower and learning
def test_no_forced_air_feature_applies() -> None:
    config = {"climate_entity": "climate.gas", "heating_system": ROOM_HEATER}
    radiators = {**config, "heating_system": "radiators"}
    assert indoor_temp.forced_air_thermostats(config) == indoor_temp.forced_air_thermostats(radiators) == []


def test_it_learns_like_radiators_and_switching_keeps_the_model_and_the_engine_choice() -> None:
    assert ROOM_HEATER in HEATING_SYSTEM_OPTIONS and ROOM_HEATER in EMITTER_HEATING_SYSTEMS
    for numbers in (
        emitter_shadow.tau_bounds,
        emitter_shadow.tau_starts,
        emitter_limiter.run_minimums,
        emitter_limiter.early_stop_cap_minutes,
    ):
        assert numbers(ROOM_HEATER) == numbers("radiators")
    chosen = {"heating_system": ROOM_HEATER, "primary_engine": "emitter"}
    assert prediction_engines.primary_id(chosen) == "emitter"
    assert prediction_engines.primary_id({"heating_system": ROOM_HEATER}) == "v4", "never switched by itself"
    assert ah.radiant_only_setting_problems({**chosen, "emitter_overshoot_control": True}) == []


def test_as_an_extra_thermostat_its_after_heat_counts_as_its_own() -> None:
    assert (
        0
        < source_learning.AFTER_HEAT_DEFAULT_TAU_H[ROOM_HEATER]
        < source_learning.AFTER_HEAT_DEFAULT_TAU_H["radiators"]
    )


def test_the_assistant_finds_the_setup_guide() -> None:
    for asked in ("gas wall heater", "pellet stove", "electric heater"):
        assert ah.find_guides(asked)[0] == "single_room_heater"
    assert "light by hand" in ah.FEATURE_GUIDES["single_room_heater"].summary


# ------------------------------------------------------------------------------------------------------- simulation
@pytest.mark.parametrize("sensor", list(sweep.SENSORS))
def test_the_model_offered_predicts_a_pellet_stove_at_least_as_well_as_the_standard_one(sensor: str) -> None:
    r = sweep.run_case(sweep.Case("pellet stove", sensor, setback_f=6.0))
    assert r.emitter_mae[1] < r.v4_mae[1] and r.emitter_mae[4] < r.v4_mae[4]
    assert max(r.emitter_mae.values()) < 0.6 < r.flat_mae[4], r
    assert r.far_gap_f < -1.0  # the plant does what the reporter describes
    assert r.confidence[1] == "ok"
