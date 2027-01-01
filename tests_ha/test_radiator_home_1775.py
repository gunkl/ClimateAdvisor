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

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import cycle_model, process_offload
from custom_components.climate_advisor.const import (
    COMPANION_HOLD_OFF_SECONDS,
    COMPANION_PROOF_MIN_ATTR_VALUES,
)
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
    log = coord.observations._rejection_log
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
    coord.chart.log._entries.extend(radiator_chart_rows(dt_util.now(), primary))
    monkeypatch.setattr(coord.chart, "indoor_sensors", lambda: {primary: 68.0})
    monkeypatch.setattr(coord.v4, "_run_night_replay", _no_replay)
    monkeypatch.setattr(process_offload, "default_mode", "thread")
    assert coord.v4.start_fit("nightly") is True
    await coord.v4._fit_task


async def test_heat_only_thermostat_is_not_held_at_low_confidence(radiator_house, make_sim, monkeypatch) -> None:
    """After two weeks of heating on an off / heat thermostat the model is graded ``ok``, and the Debug payload says
    cooling is not available on this thermostat (not "cooling not seen"). The same history on a thermostat that CAN
    cool stays ``low`` for never having cooled, which is what keeps the first half of this test meaningful."""
    house = await radiator_house(automation=False)
    assert _state(house).attributes["hvac_modes"] == ["off", "heat"]
    await _nightly_fit(house, monkeypatch)
    debug = house.coordinator.debug.state()["v4_model"]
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
    debug = house.coordinator.debug.state()["v4_model"]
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
    (cycle,) = coord.cycles.store.cycles("heat")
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
    (cycle,) = coord.cycles.store.cycles("heat")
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
    (cycle,) = coord.cycles.store.cycles("heat")
    cut = cycle_model.door_cut_time(cycle)
    assert cut is not None and abs(cut - run["door_epoch"]) < 60, (cut, run["door_epoch"])
    fit = coord.learning._state.thermal_model_cache["cycle_fit_heat"]
    assert fit["ne"] == 1, fit  # the part before the opening is used
    assert fit["coast_area_f"] == 0.0, fit  # nothing after it is


# ---- (c) the companion sensor (#1775 proof, latch, hold-off) ----
def _provenance(house):
    return house.coordinator.readings.indoor_reading()


async def _warm_up_readings(house, minutes: int = 150) -> None:
    await house.advance(minutes=minutes)


async def test_a_finer_companion_beside_a_half_degree_thermostat_is_proven(radiator_house) -> None:
    """A 0.1 C companion beside a 0.5 C thermostat is not used on day one and is used once it has proven finer."""
    house = await radiator_house(precision="half", companion=True, initial_indoor_f=64.9)
    coord = house.coordinator
    assert coord.readings.companion.entities == (COMPANION_ENTITY,)
    assert _provenance(house).companion_entity is None and _provenance(house).companion_reason == "not_proven"
    await _warm_up_readings(house)
    assert COMPANION_ENTITY in coord.readings.companion.proven
    reading = _provenance(house)
    assert reading.companion_entity == COMPANION_ENTITY and reading.companion_reason is None
    # CA reads the companion's tenths, not the thermostat's half degrees
    attr_c = float(_state(house).attributes["current_temperature"])
    companion_c = float(house.hass.states.get(COMPANION_ENTITY).state)
    assert round(attr_c * 2) == attr_c * 2 and abs(attr_c - companion_c) <= 0.5
    assert house.coordinator.readings.indoor_temp() == pytest.approx(companion_c * 9 / 5 + 32, abs=0.05)


async def test_the_proven_companion_survives_a_reload(radiator_house) -> None:
    """Saving the settings reloads the zone: the finding is kept in the saved state, so the source does not flip
    back to the thermostat's coarse reading until the proof is rebuilt."""
    house = await radiator_house(precision="half", companion=True, initial_indoor_f=64.9)
    await _warm_up_readings(house)
    assert COMPANION_ENTITY in house.coordinator.readings.companion.proven
    # reload while the thermostat shows a half degree (x.5): the whole-degree shortcut cannot re-prove the companion
    for _ in range(120):
        if float(_state(house).attributes["current_temperature"]) % 1 == 0.5:
            break
        await house.advance(minutes=1)
    assert float(_state(house).attributes["current_temperature"]) % 1 == 0.5
    await house.reload_zone()
    coord = house.coordinator
    # a new instance: the evidence is not rebuilt (it takes 5 distinct thermostat values), so only the latch explains it
    assert len(coord.readings.companion.attr_values) < COMPANION_PROOF_MIN_ATTR_VALUES
    assert COMPANION_ENTITY in coord.readings.companion.proven
    assert _provenance(house).companion_entity == COMPANION_ENTITY


async def test_a_two_minute_companion_dropout_is_held(radiator_house) -> None:
    """The companion goes unavailable for 2 minutes: CA keeps reading its last value (one blip is not two source
    switches). Past the hold-off it falls back to the thermostat; when the sensor returns it is used again."""
    house = await radiator_house(precision="half", companion=True, initial_indoor_f=64.9)
    await _warm_up_readings(house)
    sensor = house.hass.data["ca_dev_thermostat_sim"][house.sim_entry.entry_id]["companion_entity"]
    assert _provenance(house).companion_entity == COMPANION_ENTITY
    last = house.coordinator.readings.indoor_temp()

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
    assert coord.day_record.record.manual_overrides == 0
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
    line = [p["temp"] for p in house.coordinator.chart.get_chart_data("24h")["predicted_indoor"]]
    assert line
    if automation:
        assert max(line) > 20.0, max(line)  # the plan's comfort band
    else:
        assert max(line) < 18.0, max(line)  # the thermostat's 17 C (and its swing), never the plan's 21 C


# ---- (e) the warm-up lag raises no false alarm ----
async def test_the_slow_first_hour_of_a_call_for_heat_raises_no_alarm(radiator_house) -> None:
    """Automation on, the room 3-4 F under the setpoint, radiators cold: ONE call for heat runs well over an hour
    (the boiler is on throughout) while the room rises slowly at first, because the radiators warm up with a 1 h time
    constant. Nothing may read that slow start as a fault: no incident, no override, no stuck / failed command /
    not-following issue, no stall, no recalibration episode, no Repairs issue, no notification, no household promise
    broken."""
    heat_rate = 10.0
    house = await radiator_house(
        precision="half", heat_rate=heat_rate, initial_indoor_f=66.0, outdoor_f=45.0, high_f=45.0, low_f=45.0,
        sim_config={"deadband_heat_f": 0.5, "off_offset_heat_f": -0.2},
    )  # fmt: skip
    coord, sim = house.coordinator, sim_entity(house)
    hits: set[str] = set()
    started: int | None = None
    at_start = at_30 = emitter_15 = None
    for i in range(3 * 60):  # 3 h, a promise sweep every 15 min
        await house.advance(minutes=1)
        if _hvac_action(house) == "heating" and started is None:
            started, at_start = i, sim._current_temp
        if started is not None and i - started <= 60:
            assert _hvac_action(house) == "heating", (i - started, sim._current_temp)  # one call, first hour
        if started is not None and i - started == 15:
            emitter_15 = sim._emitter_f_per_h
        if started is not None and i - started == 30:
            at_30 = sim._current_temp
        if i % 15 == 14:
            window = coord.watch._journal.window(dt_util.now())
            hits.update(f"P{spec.code}" for spec in PROMISES for _ in spec.check(window, PromiseConfig()))
    assert started is not None and started < 20, "the call for heat never started"
    assert at_start is not None and at_30 is not None and emitter_15 is not None
    # the premise is the emitter lag itself: 15 min in, the radiators deliver only ~22 % of the boiler's output
    # (1 - exp(-15/60)); with no lag (tau 0) they would deliver all of it at once
    assert 0.5 < emitter_15 < 0.4 * heat_rate, emitter_15
    assert at_30 < at_start + 1.0, (at_start, at_30)  # the room barely moved in the first half hour
    assert sim._emitter_f_per_h > 2.0  # the radiators did warm up: this was the lag, not a dead boiler
    kinds = [(e.get("type"), e.get("incident_class")) for e in coord._event_log]
    # a cold room is reported as "comfort_undertemp" (that is true: the room is under the comfort band); no
    # heating / equipment incident and no override may appear
    assert not [
        k for k in kinds if (k[0] == "incident_detected" and k[1] != "comfort_undertemp") or "override" in str(k[0])
    ], kinds
    assert coord.status.hvac_control_issues() == []
    assert not coord.recalibration.watch.active and coord.recalibration.watch.count == 0
    assert coord.comfort_stall._last_push is None
    assert not ir.async_get(house.hass).issues, list(ir.async_get(house.hass).issues)
    assert house.notifications == []
    assert hits == set(), hits


# ---- (f) the heating_system option and the emitter shadow (#1775 phases 1-2) ----
_PLAN_COMMANDS = [("set_temperature", "heat", 21.11)] * 5  # what the plan sends in this window, whatever the system


def _seed_history(house, monkeypatch, *, tau_e_min: float = 60.0) -> None:
    """Two weeks of radiator history (``tau_e_min`` the plant's emitter time constant) in the chart log; the real
    fits then run through the coordinator."""

    async def _no_replay(reason: str) -> None:
        return None

    coord = house.coordinator
    primary = coord.config["climate_entity"]
    coord.chart.log._entries.extend(radiator_chart_rows(dt_util.now(), primary, tau_e_min=tau_e_min))
    monkeypatch.setattr(coord.chart, "indoor_sensors", lambda: {primary: 68.0})
    monkeypatch.setattr(coord.v4, "_run_night_replay", _no_replay)
    monkeypatch.setattr(process_offload, "default_mode", "thread")


async def _emitter_fit(coord) -> None:
    assert coord.emitter.start_fit("nightly") is True
    await coord.emitter._fit_task


def _plan_commands(house) -> list[tuple]:
    return [
        (c.service, c.data.get("hvac_mode"), round(c.data["temperature"], 2) if "temperature" in c.data else None)
        for c in _ca_commands(house)
    ]


def _emitter_files(house) -> list[str]:
    return sorted(p.name for p in house.config_dir.glob("climate_advisor_emitter_*"))


@pytest.mark.parametrize("system", ["radiators", "underfloor"])
async def test_emitter_shadow_runs_beside_v4_and_changes_no_control(radiator_house, monkeypatch, system) -> None:
    """heating_system radiators / underfloor: the option is stored, the emitter shadow fits and reports (its time
    constant is the radiators' ~1 h) next to v4, it keeps score on later cycles, and the thermostat gets exactly the
    commands a forced-air home gets."""
    house = await radiator_house(ca_config={"heating_system": system})
    coord = house.coordinator
    assert house.ca_entry.data["heating_system"] == system and coord.config["heating_system"] == system
    assert coord.emitter.active() is True
    assert coord.emitter.model_summary()["confidence"] == "none"  # nothing learned yet: the shadow starts empty

    _seed_history(house, monkeypatch)
    await _emitter_fit(coord)
    assert coord.v4.start_fit("nightly") is True
    await coord.v4._fit_task
    emitter, v4 = coord.emitter.model_summary(), coord.v4.model_summary()
    assert v4["has_model"] and emitter["has_model"], (v4.get("confidence"), emitter)
    assert emitter["heating_system"] == system and emitter["label"].endswith("(shadow)")
    assert emitter["confidence"] != "none" and emitter["last_fit"]["ok"] is True
    # found from history, not left at a start point (0.5 h / 2.0 h): the fit moved and cut its cost (~1.45 h found
    # for a plant whose emitter is 1 h, because the room's own lag is folded in)
    assert 0.7 <= emitter["diagnostics"]["tau_e_h"] <= 1.8, emitter["diagnostics"]
    assert emitter["diagnostics"]["cost_cut"] > 0.5, emitter["diagnostics"]

    await house.advance(hours=2)  # the 30-minute cycles now archive the shadow's forecasts beside v4's
    assert sum(coord.emitter.model_summary()["archive_slots"].values()) > 0
    assert _plan_commands(house) == _PLAN_COMMANDS, _plan_commands(house)  # no control change
    assert _emitter_files(house), "the shadow writes its own files for an emitter zone"


async def test_forced_air_default_runs_and_stores_no_shadow(radiator_house, monkeypatch) -> None:
    """heating_system forced_air (the default, and every entry from before the option): the shadow is off. No fit
    starts, nothing is reported, no files are written; control is the same plan."""
    house = await radiator_house()
    coord = house.coordinator
    assert "heating_system" not in house.ca_entry.data  # an entry from before the option
    assert coord.emitter.active() is False and coord.emitter.model_summary() is None
    _seed_history(house, monkeypatch)
    assert coord.emitter.start_fit("nightly") is False
    await house.advance(hours=2)
    assert coord.emitter.model_summary() is None and _emitter_files(house) == []
    assert _plan_commands(house) == _PLAN_COMMANDS, _plan_commands(house)

    # choosing radiators later (the settings save reloads the zone) switches the shadow on
    await house.reload_zone(heating_system="radiators")
    assert house.coordinator.emitter.active() is True and house.coordinator.emitter.model_summary() is not None


async def test_the_emitter_shadow_survives_a_restart(radiator_house, monkeypatch) -> None:
    """The fitted model and its score archive are persisted: after a restart the shadow reports the same model
    without a refit, and its archive is still there."""
    house = await radiator_house(ca_config={"heating_system": "radiators"})
    coord = house.coordinator
    _seed_history(house, monkeypatch)
    await _emitter_fit(coord)
    await house.advance(hours=2)
    before = coord.emitter.model_summary()
    assert before["has_model"] and sum(before["archive_slots"].values()) > 0

    await house.restart()
    after = house.coordinator.emitter.model_summary()
    assert after["has_model"] and after["fitted_at"] == before["fitted_at"], after
    assert after["diagnostics"]["tau_e_h"] == before["diagnostics"]["tau_e_h"]
    assert sum(after["archive_slots"].values()) >= sum(before["archive_slots"].values())
    assert house.coordinator.emitter.fit_running is False  # no refit was needed to get the model back


# ---- (g) the Radiator / underfloor model as the prediction engine (#1775 phase 3) ----
async def test_the_emitter_model_as_primary_drives_the_plan_and_the_chart_once_it_has_learned(
    radiator_house, monkeypatch
) -> None:
    """Selected as the prediction engine on a radiator home: while it has not learned, the decisions use their
    defaults (never v4) and the chart shows the schedule estimate; once fitted it feeds the decisions its own path and
    rates, draws its own line on the chart and the Next 24 hours plan, and the thermostat still gets the same commands
    (phase 3 is selection and parity: no emitter-aware control yet)."""
    house = await radiator_house(ca_config={"heating_system": "radiators", "primary_engine": "emitter"})
    coord = house.coordinator
    assert (
        coord.predictions.primary_engine_id() == "emitter"
        and coord.predictions.engine_running("emitter")
        and not coord.predictions.engine_running("v4")
    )

    # learning: no model yet
    await house.advance(hours=1)
    payload = coord.predictions.prediction_engines_payload()
    assert payload["primary"] == "emitter" and payload["fallback"] is True
    assert payload["control"]["source"] == "defaults" and "Radiator / underfloor model" in payload["control"]["text"]
    assert (
        coord.predictions.control_thermal_model({"k_active_heat": 2.0})["k_active_heat"] is None
    )  # the blank defaults
    chart = house.coordinator.chart.get_chart_data("24h")
    assert chart["schedule_estimate"], "the chart shows the schedule estimate while the model learns"
    assert not chart["emitter"].get("future", {}).get("_ca"), "no emitter line before it has learned"

    # learned
    _seed_history(house, monkeypatch)
    await _emitter_fit(coord)
    assert coord.emitter.model_summary()["confidence"] != "none"
    await house.advance(hours=2)
    payload = coord.predictions.prediction_engines_payload()
    assert payload["fallback"] is False and payload["control"] == {
        **payload["control"],
        "source": "emitter",
        "ready": True,
    }
    assert coord.emitter.control_future is not None and coord.predictions.control_path
    rates = coord.predictions.control_thermal_model({"k_active_heat": 2.0})
    assert rates["k_active_heat"] not in (None, 2.0) and rates["k_active_heat"] > 0
    chart = coord.chart.get_chart_data("24h")
    assert chart["prediction_engines"]["primary"] == "emitter" and chart["schedule_estimate"] == []
    assert chart["emitter"]["ready"] is True and chart["emitter"]["future"]["_ca"], chart["emitter"]
    assert chart["v4"]["reason"] == "not_running"
    assert coord.emitter.model_summary()["label"] == "Radiator / underfloor model"  # no "(shadow)": it is in charge
    assert _plan_commands(house) == [("set_temperature", "heat", 21.11)] * 7, _plan_commands(house)


async def test_switching_the_heating_system_to_forced_air_falls_back_and_switching_back_restores(
    radiator_house, monkeypatch
) -> None:
    house = await radiator_house(ca_config={"heating_system": "radiators", "primary_engine": "emitter"})
    coord = house.coordinator
    _seed_history(house, monkeypatch)
    await _emitter_fit(coord)
    await house.advance(hours=2)
    fitted_at = coord.emitter.model_summary()["fitted_at"]
    assert coord.predictions.prediction_engines_payload()["fallback"] is False

    await house.reload_zone(heating_system="forced_air")
    coord = house.coordinator
    assert house.ca_entry.data["primary_engine"] == "emitter", "the stored choice is kept"
    assert (
        coord.predictions.primary_engine_id() == "v4"
        and coord.predictions.engine_running("v4")
        and not coord.predictions.engine_running("emitter")
    )
    assert coord.emitter.model_summary() is None and _emitter_files(house), "the shadow stops; its files stay"
    await house.advance(hours=1)  # a cycle runs without crashing
    chart = coord.chart.get_chart_data("24h")
    assert chart["prediction_engines"]["primary"] == "v4"
    assert [e["id"] for e in chart["prediction_engines"]["engines"]] == ["v3", "v4"]
    assert chart["emitter"]["reason"] == "not_running"

    await house.reload_zone(heating_system="radiators")
    coord = house.coordinator
    assert (
        coord.predictions.primary_engine_id() == "emitter" and coord.emitter.model_summary()["fitted_at"] == fitted_at
    )
    assert coord.predictions.prediction_engines_payload()["fallback"] is False, (
        "the stored model came back with the choice"
    )


# ---- (h) the pre-heat lead steps the radiators warming up (#1775 phase 4a) ----
_PEAK_19 = {"id": "peak1", "name": "Peak", "days": ["all"], "start": "19:00", "end": "22:00", "cost_tag": "high"}
_BANK_CONFIG = {"comfort_heat": 66.0, "comfort_cool": 72.0, "schedules": [_PEAK_19], "default_tou_lead_minutes": 45}
_BANK_TARGET_C = (72.0 - 32.0) * 5.0 / 9.0


def _setpoint_c(house) -> float:
    return float(_state(house).attributes["temperature"])


def _bank_lead_minutes(coord) -> float:
    res = coord.tou._phase
    assert res is not None and res.schedule_start is not None and res.precondition_start is not None, res
    return (res.schedule_start - res.precondition_start).total_seconds() / 60.0


@pytest.mark.parametrize("lag", [True, False], ids=["radiators_1h", "no_lag"])
async def test_the_bank_starts_earlier_on_the_emitter_model_than_on_a_house_with_no_lag(
    radiator_house, monkeypatch, lag
) -> None:
    """A high-cost period at 19:00 UTC; the room is held at 66 F and the bank heats it to 72 F. Radiators with a ~1 h
    time constant warm up slowly, so the Radiator / underfloor model starts the bank well before the no-lag lead
    would; at 17:00 the thermostat is already at the bank's 72 F on that house and not yet on the house whose fitted
    lag fitted from a plant with next to no lag (a few minutes), which waits for its own, much shorter lead."""
    house = await radiator_house(ca_config={"heating_system": "radiators", "primary_engine": "emitter", **_BANK_CONFIG})
    coord = house.coordinator
    _seed_history(house, monkeypatch, tau_e_min=60.0 if lag else 0.5)
    await _emitter_fit(coord)
    stepper = coord.predictions.control_house_stepper()
    assert stepper is not None, "the model has learned this home"
    tau_e = coord.emitter.store.model["house"]["tau_e"]
    assert (tau_e > 0.7) if lag else (tau_e < 0.2), tau_e  # fitted from the plant: ~1 h radiators, or minutes

    await house.advance_to(datetime(2026, 1, 15, 17, 0, tzinfo=UTC))
    assert coord._current_classification is not None and coord._current_classification.hvac_mode == "heat"
    if lag:
        assert _setpoint_c(house) == pytest.approx(_BANK_TARGET_C, abs=0.3), _setpoint_c(house)
        assert _bank_lead_minutes(coord) > 120.0
    else:
        assert _setpoint_c(house) < _BANK_TARGET_C - 2.0, _setpoint_c(house)  # the plan's setpoint, not the bank's
        await house.advance_to(datetime(2026, 1, 15, 18, 40, tzinfo=UTC))  # its own lead has started by now
        assert _setpoint_c(house) == pytest.approx(_BANK_TARGET_C, abs=0.3), _setpoint_c(house)
        assert _bank_lead_minutes(coord) < 90.0


# the old lead, the number the base commit (523a1900, before phase 4a) gives this house at 15:30
_OLD_FORCED_AIR_LEAD_MIN = 185.04830131666668


async def test_a_forced_air_zone_gets_the_lead_it_always_got(radiator_house, monkeypatch) -> None:
    """The control: a forced-air zone (v4 primary, no emitter fields on its stepper) has the lead it had before phase 4a
    (a number taken from the base commit), and heating_system does not touch it."""
    house = await radiator_house(ca_config=_BANK_CONFIG)
    await _nightly_fit(house, monkeypatch)
    coord = house.coordinator
    stepper = coord.predictions.control_house_stepper()
    assert stepper is not None, "v4 has learned this home"
    assert (stepper.step_heat, stepper.coast, stepper.e_start) == (None, None, None)
    await house.advance_to(datetime(2026, 1, 15, 15, 30, tzinfo=UTC))
    assert coord._current_classification is not None and coord._current_classification.hvac_mode == "heat"
    assert _bank_lead_minutes(coord) == pytest.approx(_OLD_FORCED_AIR_LEAD_MIN, abs=0.5)


# ---- (i) the bedtime setback starts a coast early on a radiator home (#1775 phase 4b) ----
_BEDTIME = datetime(2026, 1, 15, 17, 30, tzinfo=UTC)  # the house clock is UTC; the plan's evening starts at 14:00
_BEDTIME_CONFIG = {"sleep_time": "17:30", "wake_time": "06:30", "sleep_heat": 64.0}


def _first_setback_at(house) -> datetime | None:
    """When Climate Advisor first told the thermostat the lowered (sleep) heating setpoint, or None."""
    low = [
        c.at
        for c in _ca_commands(house)
        if c.service == "set_temperature" and c.data.get("temperature") is not None and c.data["temperature"] < 20.0
    ]
    return min(low) if low else None


async def _run_to(house, until: datetime) -> None:
    while dt_util.utcnow() < until:
        await house.advance(minutes=5)


async def test_the_emitter_primary_lowers_the_heating_setpoint_before_bedtime(radiator_house, monkeypatch) -> None:
    """Bedtime 17:30, the room held at 70 F by a radiator home on the Radiator / underfloor model: the radiators keep
    the room warm after the boiler stops, so the sleep setpoint (64 F = 17.8 C) is sent a coast early, about the
    minutes its own stepper says the room keeps rising, and never more than 90 minutes early; before that the
    thermostat holds the comfort setpoint."""
    house = await radiator_house(
        ca_config={"heating_system": "radiators", "primary_engine": "emitter", **_BEDTIME_CONFIG}
    )
    coord = house.coordinator
    _seed_history(house, monkeypatch)
    await _emitter_fit(coord)
    await house.advance(hours=1)
    assert coord.predictions.prediction_engines_payload()["control"]["ready"] is True
    stepper = coord.predictions.control_house_stepper()
    assert stepper is not None and stepper.step_heat is not None
    assert _first_setback_at(house) is None  # the comfort setpoint until the setback
    reads: list[tuple[datetime, float]] = []  # (check time, the room's reading) at every five-minute check
    real_check = coord.automation_engine.radiator.maybe_stop_heating_early

    async def _watch(now, outdoor_at=None):
        indoor = coord.automation_engine._get_indoor_temp_f()
        if indoor is not None and not coord.automation_engine.radiator.stop_early_active(now):
            reads.append((now, float(indoor)))
        return await real_check(now, outdoor_at)

    monkeypatch.setattr(coord.automation_engine.radiator, "maybe_stop_heating_early", _watch)
    await _run_to(house, _BEDTIME + timedelta(minutes=10))
    stopped = _first_setback_at(house)
    assert stopped is not None, _plan_commands(house)
    early_min = (_BEDTIME - stopped).total_seconds() / 60.0
    assert 10.0 <= early_min <= 90.0, early_min  # a coast early, bounded
    # the stop comes at the first five-minute check where the model's coast, from the room's reading THEN, reaches the
    # drop: so at the stopping check the coast covers the minutes left, and at the check before it, five minutes
    # earlier, it did not (a stop that armed as soon as the drop is under 90 minutes away fails the second)
    # Issue #1956: the share of the coast, the cap and the comfort tolerance are the engine's own (0.75 of the coast)
    engine = coord.automation_engine

    def _coast_at(read: tuple[datetime, float]) -> float:
        when, indoor = read
        return engine.radiator._early_stop_minutes(
            stepper,
            indoor=indoor,
            comfort_floor=70.0,
            outdoor_at=coord.weather.outdoor_at,
            now=when,
            minutes_to_drop=(_BEDTIME - when).total_seconds() / 60.0,
        )

    at_stop = next(r for r in reads if r[0] >= stopped - timedelta(seconds=90))
    before = [r for r in reads if r[0] < at_stop[0]][-1]
    assert _coast_at(at_stop) >= (_BEDTIME - at_stop[0]).total_seconds() / 60.0 - 0.01, (at_stop, _coast_at(at_stop))
    assert _coast_at(before) < (_BEDTIME - before[0]).total_seconds() / 60.0, (before, _coast_at(before))
    # from then on the sleep setpoint stands: no comfort setpoint written back before bedtime
    after = [
        c.data["temperature"]
        for c in _ca_commands(house)
        if c.service == "set_temperature" and stopped <= c.at < _BEDTIME and c.data.get("temperature") is not None
    ]
    assert after and all(t < 20.0 for t in after), after
    assert (
        coord.automation_engine.radiator.stop_early_active(dt_util.now() - timedelta(minutes=10)) is False
    )  # over at bedtime


async def test_a_setpoint_the_occupant_just_set_is_not_overwritten_by_the_early_stop(
    radiator_house, monkeypatch
) -> None:
    """The occupant turns the heating up to 72 F (22.2 C) a few minutes before the early stop is due: the five-minute
    check must not send the sleep setpoint over it (the confirm timer would read that as the automation's own value
    and drop the change); the occupant's setpoint stands until bedtime."""
    house = await radiator_house(
        ca_config={"heating_system": "radiators", "primary_engine": "emitter", **_BEDTIME_CONFIG}
    )
    coord = house.coordinator
    _seed_history(house, monkeypatch)
    await _emitter_fit(coord)
    await house.advance(hours=1)
    await _run_to(house, _BEDTIME - timedelta(minutes=68))
    assert _first_setback_at(house) is None
    await house.hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE_ENTITY, "temperature": 22.2}, blocking=True
    )
    # the early stop is due inside the next ten minutes (the confirmation) and again every five; the occupant's own
    # change then holds as a protected override for a while: no sleep setpoint is sent over it in that time
    await _run_to(house, _BEDTIME - timedelta(minutes=68) + timedelta(minutes=35))
    assert _first_setback_at(house) is None, _plan_commands(house)  # no sleep setpoint over the occupant's change
    state = house.hass.states.get(CLIMATE_ENTITY)
    assert float(state.attributes["temperature"]) == pytest.approx(22.0, abs=0.3)


async def test_a_forced_air_zone_lowers_the_heating_setpoint_at_bedtime_not_before(radiator_house, monkeypatch) -> None:
    """The control: the same evening on a forced-air zone (v4 primary, no emitter fields) is set back at 17:30."""
    house = await radiator_house(ca_config=dict(_BEDTIME_CONFIG))
    coord = house.coordinator
    await _nightly_fit(house, monkeypatch)
    await house.advance(hours=1)
    stepper = coord.predictions.control_house_stepper()
    assert stepper is not None and stepper.step_heat is None
    await _run_to(house, _BEDTIME + timedelta(minutes=10))
    stopped = _first_setback_at(house)
    assert stopped is not None, _plan_commands(house)
    assert _BEDTIME <= stopped <= _BEDTIME + timedelta(minutes=2), stopped
