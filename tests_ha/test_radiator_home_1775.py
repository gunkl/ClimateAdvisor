"""What a radiator home must get from Climate Advisor (Issue #1775): real Home Assistant, the #1775 reporter's house.

The reporter heats with hot-water radiators. The thermostat serves off / heat only (no cooling); Home Assistant runs in
degrees C and the thermostat reports the room in 0.5 C (or 0.1 C) steps; the same device exposes a companion
temperature sensor at 0.1 C; heating runs last hours because the radiators warm up slowly after the call starts and keep
heating after it stops (a first-order emitter lag, tau_e about 1 h; ``emitter_tau_min`` in the dev thermostat sim,
``SimProfile.radiators``). Each scenario asserts what the occupant should see and what Climate Advisor should do, as the
#1775 features behave on main; each fails if its feature is broken (revert-proofs are in the pull request).

Later radiator scenarios (the ``heating_system`` option, the emitter shadow fit) slot in beside these: build the house
with the ``radiator_house`` fixture and drive it with the helpers here.

Clock-step budget (tests_ha/realha_session.py, #1745): the house advances in 30 s slices; every scenario here keeps to
a few simulated hours (the fit scenario seeds the chart log instead of simulating two weeks).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import cycle_model, process_offload
from custom_components.climate_advisor.const import COMPANION_HOLD_OFF_SECONDS, COMPANION_PROOF_MIN_ATTR_VALUES
from custom_components.climate_advisor.invariant_watchdog import PROMISES, PromiseConfig
from tests_ha.house.radiator_plant import radiator_chart_rows
from tests_ha.house.sim_profile import CLIMATE_ENTITY, COMPANION_ENTITY, SimProfile, sim_entity

pytestmark = pytest.mark.house

# A mild winter afternoon, flat forecast (CA's outdoor reading is the sim's own air, #1512). The room starts 4 F under
# the thermostat's setpoint so one long run follows. 10 F/h of boiler against ~4.4 F/h of envelope loss at the start.
_BASE = {
    "contacts": ["door"],
    "startup": "settled",
    "units": "metric",
    "start": datetime(2026, 1, 15, 14, 0, tzinfo=UTC),
    "initial_indoor_f": 64.0,
    "outdoor_f": 38.0,
    "high_f": 38.0,
    "low_f": 38.0,
    "initial_hvac_mode": "heat",
}
_SIM = {"min_run_seconds": 120, "min_off_seconds": 120}


@pytest.fixture
def radiator_house(make_sim):
    """Factory: a radiator house (heat-only thermostat, tau_e 60 min, a deg C install) with overridable pieces.

    ``await radiator_house(precision="tenth", companion=True, automation=False, indoor_f=..., **build_house_kwargs)``.
    The Phase-1 emitter scenarios (``heating_system``, shadow fit) build their house through this too.
    """

    async def _build(
        *,
        precision: str = "half",
        companion: bool = False,
        heat_rate: float = 10.0,
        tau_min: float = 60.0,
        automation: bool = True,
        sim_config: dict | None = None,
        **kwargs,
    ):
        profile = SimProfile.radiators(
            tau_min=tau_min, heat_rate=heat_rate, precision=precision, companion_sensor=companion
        )
        house = await make_sim(profile=profile, **{**_BASE, **kwargs, "sim_config": {**_SIM, **(sim_config or {})}})
        if not automation:
            await house.set_automation(False)
        return house

    return _build


def _state(house):
    return house.hass.states.get(CLIMATE_ENTITY)


def _hvac_action(house) -> str:
    action = sim_entity(house).hvac_action
    return str(getattr(action, "value", action))


async def _heat_run(house, *, door_open_s: float = 0.0, door_at_min: float = 60.0, setpoint_f: float = 70.0) -> dict:
    """Observe-only, one long call for heat: the occupant sets ``setpoint_f``; optionally a door opens ``door_at_min``
    after the call began for ``door_open_s`` seconds; run until the boiler stops, then through the 45 min coast
    window that closes the cycle. Returns what happened (air trace, the door's epoch second, the stop time)."""
    sim = sim_entity(house)
    await house.occupant_sets_thermostat(mode="heat", setpoint_f=setpoint_f)
    started = dt_util.utcnow()
    trace: list[tuple[float, float, float]] = []  # (minutes, air F, emitter F/h)
    door_epoch: float | None = None

    async def _step(minutes: float) -> None:
        await house.advance(minutes=minutes)
        trace.append(((dt_util.utcnow() - started).total_seconds() / 60.0, sim._current_temp, sim._emitter_f_per_h))

    elapsed = 0.0
    if door_open_s:
        while elapsed < door_at_min:
            await _step(5)
            elapsed += 5
        await house.open("door")
        door_epoch = dt_util.utcnow().timestamp()
        await house.advance(seconds=door_open_s)
        await house.close_contact("door")
    while _hvac_action(house) != "idle" or elapsed == 0.0:
        await _step(5)
        elapsed += 5
        assert elapsed < 12 * 60, "the radiators never reached the setpoint"
    stopped = (dt_util.utcnow() - started).total_seconds() / 60.0
    peak_after = max(sim._current_temp, 0.0)
    for _ in range(12):  # the post-stop rise, then the coast window (45 min) that closes the cycle
        await _step(5)
        peak_after = max(peak_after, sim._current_temp)
    await house.advance(minutes=10)
    await house._drain()
    return {"trace": trace, "door_epoch": door_epoch, "stopped_min": stopped, "peak_after": peak_after}


def _ca_commands(house) -> list:
    """The thermostat commands Climate Advisor itself sent (an occupant's or the thermostat's own change is not one)."""
    return [c for c in house.recorder.select("climate") if c.origin.startswith("ca")]


def _rejections(coord) -> list[dict]:
    """Every heating/cooling cycle the learning refused, with its reason code."""
    log = coord._rejection_log
    return [
        e
        for k in ("hvac_heat", "hvac_cool")
        for e in log.get(k, [])
        if str(e.get("reason_code", "")).startswith("cycle_")
    ]


# ---- (a) a heat-only thermostat is graded on heating (#1775 served modes) ----
async def _nightly_fit(house, monkeypatch) -> None:
    """Seed two weeks of radiator history and run the REAL v4 fit through the coordinator's own entry point."""

    async def _no_replay(reason: str) -> None:
        return None

    coord = house.coordinator
    primary = coord.config["climate_entity"]
    coord._chart_log._entries.extend(radiator_chart_rows(dt_util.now(), primary))
    monkeypatch.setattr(coord, "_read_chart_indoor_sensors", lambda: {primary: 68.0})
    monkeypatch.setattr(coord, "_v4_run_night_replay", _no_replay)
    monkeypatch.setattr(process_offload, "default_mode", "thread")
    assert coord._v4_start_fit("nightly") is True
    await coord._v4_fit_task


async def test_heat_only_thermostat_is_not_held_at_low_confidence(radiator_house, make_sim, monkeypatch) -> None:
    """After two weeks of heating on an off / heat thermostat the model is graded ``ok``, and the Debug payload says
    cooling is not available on this thermostat (not "cooling not seen"). The same history on a thermostat that CAN
    cool stays ``low`` for never having cooled, which is what keeps the first half of this test meaningful."""
    house = await radiator_house(automation=False)
    assert _state(house).attributes["hvac_modes"] == ["off", "heat"]
    await _nightly_fit(house, monkeypatch)
    debug = house.coordinator.get_debug_state()["v4_model"]
    assert debug["has_model"] and debug["confidence"] == "ok", debug.get("grade")
    assert debug["served_modes"] == ["heat"]
    assert "cooling not available on this thermostat" in debug["grade"]["by_mode"], debug["grade"]
    assert "cooling not seen" not in debug["grade"]["by_mode"]
    assert debug["grade"]["why"] == "every check passes", debug["grade"]


async def test_the_same_history_on_a_thermostat_that_can_cool_stays_low(make_sim, monkeypatch) -> None:
    """The control for the test above: heating and cooling served, no cooling ever seen -> ``low``."""
    house = await make_sim(
        profile=SimProfile(heat_rate=10.0, precision="half", emitter_tau_min=60.0), **_BASE, sim_config=_SIM
    )
    await house.set_automation(False)
    assert _state(house).attributes["hvac_modes"] == ["off", "heat", "cool"]
    await _nightly_fit(house, monkeypatch)
    debug = house.coordinator.get_debug_state()["v4_model"]
    assert debug["confidence"] == "low" and "cooling not seen" in debug["grade"]["by_mode"], debug["grade"]


# ---- (b) learning from long radiator cycles (#1775 door rule, #1778) ----
async def test_a_long_radiator_cycle_is_recorded_not_rejected(radiator_house) -> None:
    """A heating run of hours with the warm-up lag and the post-stop rise is stored whole and used: it is not rejected
    as a fault, and the rise after the stop is what the fit reads as the coast."""
    house = await radiator_house(precision="tenth", automation=False)
    run = await _heat_run(house)
    assert run["stopped_min"] > 120, run["stopped_min"]  # hours, not a furnace's minutes
    # the room sagged while the radiators warmed up, then rose, and rose again after the stop
    early = [air for minutes, air, _ in run["trace"] if minutes <= 30]
    assert min(air for _, air, _ in run["trace"]) < early[0] - 0.3, "no warm-up sag: the lag is not in the world"
    assert run["peak_after"] > run["trace"][int(run["stopped_min"] // 5) - 1][1] + 0.3, "no post-stop rise"

    coord = house.coordinator
    (cycle,) = coord._cycle_store.cycles("heat")
    assert cycle["t_off"] is not None and cycle["cut"] is None
    assert (cycle["t_off"] - cycle["t_on"]) / 60.0 > 120
    assert cycle_model.door_cut_time(cycle) is None
    at_off = max(s[1] for s in cycle["samples"] if s[0] <= cycle["t_off"])
    assert max(s[1] for s in cycle["samples"] if s[0] > cycle["t_off"]) > at_off, "the post-stop rise was not recorded"
    assert _rejections(coord) == []
    fit = coord.learning._state.thermal_model_cache["cycle_fit_heat"]
    assert fit["ne"] == 1 and fit["n_cycles"] == 1, fit  # eligible: fitted, not excluded
    assert fit["coast_area_f"] > 0.5, fit  # the radiators' after-stop heat reached the model


async def test_a_brief_door_opening_inside_a_long_cycle_keeps_the_cycle(radiator_house) -> None:
    """A 30 s opening an hour into the run does not discard it (the 2-minute rule): same cycle, same eligibility."""
    house = await radiator_house(precision="tenth", automation=False)
    await _heat_run(house, door_open_s=30)
    coord = house.coordinator
    (cycle,) = coord._cycle_store.cycles("heat")
    assert cycle["t_off"] is not None and cycle["cut"] is None
    assert cycle_model.door_cut_time(cycle) is None
    assert _rejections(coord) == []
    fit = coord.learning._state.thermal_model_cache["cycle_fit_heat"]
    assert fit["ne"] == 1 and fit["coast_area_f"] > 0.5, fit  # the whole run and its coast still count


async def test_a_three_minute_opening_cuts_the_cycle_at_the_opening(radiator_house) -> None:
    """A 3 min opening reaches the 2-minute tolerance: the cycle is cut where the opening began. What came before is
    kept (it is still fitted), nothing after it is: no coast from the post-stop rise."""
    house = await radiator_house(precision="tenth", automation=False)
    run = await _heat_run(house, door_open_s=180)
    coord = house.coordinator
    (cycle,) = coord._cycle_store.cycles("heat")
    cut = cycle_model.door_cut_time(cycle)
    assert cut is not None and abs(cut - run["door_epoch"]) < 60, (cut, run["door_epoch"])
    fit = coord.learning._state.thermal_model_cache["cycle_fit_heat"]
    assert fit["ne"] == 1, fit  # the part before the opening is used
    assert fit["coast_area_f"] == 0.0, fit  # nothing after it is


# ---- (c) the companion sensor (#1775 proof, latch, hold-off) ----
def _provenance(house):
    return house.coordinator._get_indoor_temp_with_provenance()


async def _warm_up_readings(house, minutes: int = 150) -> None:
    await house.advance(minutes=minutes)


async def test_a_finer_companion_beside_a_half_degree_thermostat_is_proven(radiator_house) -> None:
    """A 0.1 C companion beside a 0.5 C thermostat is not used on day one and is used once it has proven finer."""
    house = await radiator_house(precision="half", companion=True, initial_indoor_f=64.9)
    coord = house.coordinator
    assert coord._companion.entities == (COMPANION_ENTITY,)
    assert _provenance(house).companion_entity is None and _provenance(house).companion_reason == "not_proven"
    await _warm_up_readings(house)
    assert COMPANION_ENTITY in coord._companion.proven
    reading = _provenance(house)
    assert reading.companion_entity == COMPANION_ENTITY and reading.companion_reason is None
    # CA reads the companion's tenths, not the thermostat's half degrees
    attr_c = float(_state(house).attributes["current_temperature"])
    companion_c = float(house.hass.states.get(COMPANION_ENTITY).state)
    assert round(attr_c * 2) == attr_c * 2 and abs(attr_c - companion_c) <= 0.5
    assert house.coordinator._get_indoor_temp() == pytest.approx(companion_c * 9 / 5 + 32, abs=0.05)


async def test_the_proven_companion_survives_a_reload(radiator_house) -> None:
    """Saving the settings reloads the zone: the finding is kept in the saved state, so the source does not flip
    back to the thermostat's coarse reading until the proof is rebuilt."""
    house = await radiator_house(precision="half", companion=True, initial_indoor_f=64.9)
    await _warm_up_readings(house)
    assert COMPANION_ENTITY in house.coordinator._companion.proven
    # reload while the thermostat shows a half degree (x.5): the whole-degree shortcut cannot re-prove the companion
    for _ in range(120):
        if float(_state(house).attributes["current_temperature"]) % 1 == 0.5:
            break
        await house.advance(minutes=1)
    assert float(_state(house).attributes["current_temperature"]) % 1 == 0.5
    await house.reload_zone()
    coord = house.coordinator
    # a new instance: the evidence is not rebuilt (it takes 5 distinct thermostat values), so only the latch explains it
    assert len(coord._companion.attr_values) < COMPANION_PROOF_MIN_ATTR_VALUES
    assert COMPANION_ENTITY in coord._companion.proven
    assert _provenance(house).companion_entity == COMPANION_ENTITY


async def test_a_two_minute_companion_dropout_is_held(radiator_house) -> None:
    """The companion goes unavailable for 2 minutes: CA keeps reading its last value (one blip is not two source
    switches). Past the hold-off it falls back to the thermostat; when the sensor returns it is used again."""
    house = await radiator_house(precision="half", companion=True, initial_indoor_f=64.9)
    await _warm_up_readings(house)
    sensor = house.hass.data["ca_dev_thermostat_sim"][house.sim_entry.entry_id]["companion_entity"]
    assert _provenance(house).companion_entity == COMPANION_ENTITY
    last = house.coordinator._get_indoor_temp()

    sensor._attr_available = False
    sensor.async_write_ha_state()
    await house.advance(minutes=2)
    held = _provenance(house)
    assert house.hass.states.get(COMPANION_ENTITY).state == "unavailable"
    assert held.companion_entity == COMPANION_ENTITY and held.companion_reason is None
    assert held.primary_value == pytest.approx(last, abs=0.5)

    await house.advance(seconds=COMPANION_HOLD_OFF_SECONDS)  # now 7 min without the sensor
    dropped = _provenance(house)
    assert dropped.companion_entity is None and dropped.companion_reason == "unavailable"

    sensor._attr_available = True
    sensor.async_write_ha_state()
    await house.advance(minutes=1)
    assert _provenance(house).companion_entity == COMPANION_ENTITY


# ---- (d) observe-only follows the thermostat (#1775) ----
async def test_observe_only_thermostat_schedule_step_is_not_an_override(radiator_house) -> None:
    """Automation off: the thermostat's own schedule step is recorded as ``thermostat_setpoint_changed`` and never
    becomes an override (no confirmation, no grace, no override count, no Climate Advisor command)."""
    house = await radiator_house(precision="half", automation=False, initial_indoor_f=68.0)
    coord = house.coordinator
    await house.advance(minutes=10)
    ca_writes = len(_ca_commands(house))
    # the thermostat's own schedule moves to 19 C: a service call from nobody in particular (no occupant, no CA context)
    await house.hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE_ENTITY, "temperature": 19.0}, blocking=True
    )
    await house.advance(minutes=45)  # past the 10 min confirmation and into where a grace would have started

    steps = [e for e in coord._event_log if e.get("type") == "thermostat_setpoint_changed"]
    assert len(steps) == 1 and steps[0]["new_setpoint_f"] == pytest.approx(66.2, abs=0.05), steps
    assert not [e for e in coord._event_log if "override" in str(e.get("type"))], [e["type"] for e in coord._event_log]
    engine = coord.automation_engine
    assert not engine._manual_override_active and not engine._override_confirm_pending and not engine._grace_active
    assert coord._today_record.manual_overrides == 0
    assert len(_ca_commands(house)) == ca_writes, "observe-only sent a command"


@pytest.mark.parametrize("automation", [False, True], ids=["observe_only", "automation_on_control"])
async def test_observe_only_predicted_indoor_follows_the_thermostat(radiator_house, automation) -> None:
    """The Predicted Indoor line holds the thermostat's setpoint, not the plan's comfort band (about 21 C): with the
    thermostat schedule at 17 C the forecast room never climbs toward 21 C. With automation on (the control) it does."""
    house = await radiator_house(precision="half", automation=automation, initial_indoor_f=63.5)
    await house.hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE_ENTITY, "temperature": 17.0}, blocking=True
    )
    await house.advance(minutes=20)
    line = [p["temp"] for p in house.coordinator.get_chart_data("24h")["predicted_indoor"]]
    assert line
    if automation:
        assert max(line) > 20.0, max(line)  # the plan's comfort band
    else:
        assert max(line) < 18.0, max(line)  # the thermostat's 17 C (and its swing), never the plan's 21 C


# ---- (e) the warm-up lag raises no false alarm ----
async def test_the_slow_first_hour_of_a_call_for_heat_raises_no_alarm(radiator_house) -> None:
    """Automation on, the room just under the setpoint, radiators cold: for the first 90 minutes of the call the room
    barely rises (it can even sag). Nothing may read that as a fault: no incident, no override, no stuck / failed
    command / not-following issue, no stall, no recalibration episode, no Repairs issue, no notification, no household
    promise broken."""
    house = await radiator_house(
        precision="half", initial_indoor_f=69.4, outdoor_f=55.0, high_f=55.0, low_f=55.0,
        sim_config={"deadband_heat_f": 0.5, "off_offset_heat_f": -0.2},
    )  # fmt: skip
    coord, sim = house.coordinator, sim_entity(house)
    hits: set[str] = set()
    at_start = at_30 = None
    started = None
    for i in range(3 * 60):  # 3 h, a promise sweep every 15 min
        await house.advance(minutes=1)
        if _hvac_action(house) == "heating" and started is None:
            started, at_start = i, sim._current_temp
        if started is not None and i - started == 30:
            at_30 = sim._current_temp
        if i % 15 == 14:
            window = coord._promise_journal.window(dt_util.now())
            hits.update(f"P{spec.code}" for spec in PROMISES for _ in spec.check(window, PromiseConfig()))
    assert started is not None and started < 20, "the call for heat never started"
    assert at_start is not None and at_30 is not None
    assert at_30 < at_start + 0.6, (at_start, at_30)  # the premise: a furnace would have added ~4 F in the half hour
    assert sim._emitter_f_per_h > 2.0  # the radiators did warm up: this was the lag, not a dead boiler
    kinds = [(e.get("type"), e.get("incident_class")) for e in coord._event_log]
    assert not [k for k in kinds if k[0] in ("incident_detected",) or "override" in str(k[0])], kinds
    assert coord._compute_hvac_control_issues() == []
    assert not coord._recal.active and coord._recal.count == 0
    assert coord._stall_last_push is None
    assert not ir.async_get(house.hass).issues, list(ir.async_get(house.hass).issues)
    assert house.notifications == []
    assert hits == set(), hits
