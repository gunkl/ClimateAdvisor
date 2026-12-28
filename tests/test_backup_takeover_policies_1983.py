"""Issue #1983 (PR C): the Backup takeover choice -- Right away / Only if too cold or hot / Never, just notify.

Occupant story (Sergio, #1983): a Daikin split (in use) and a pellet boiler heat the same living room. When the
Daikin drops off Wi-Fi, he does not want the boiler to start just because the Daikin is silent. With **Only if too
cold or hot** the boiler stays off after the wait unless the room falls more than the **margin** below the heating
temperature in force; with **Never, just notify** it stays off unless the room passes the lowest safe temperature
(blank: the Vacation heating temperature). Once the boiler has taken over it keeps the job until the Daikin is back,
even if the room recovers. The wait itself stays strict (owner decision): nothing starts before it is over, even
below the safety limit.

Real coordinator and engine on FakeHass, FakeScheduler time. The Daikin is the zone's indoor reading too, so while it
is out the room temperature comes from the boiler's own ``current_temperature``.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from types import SimpleNamespace

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor import source_router as sr  # noqa: E402
from custom_components.climate_advisor.automation import active_thresholds_for  # noqa: E402
from custom_components.climate_advisor.setpoint_combinations import safety_limits  # noqa: E402
from tools.sim_harness.build_coordinator import build_headless_coordinator  # noqa: E402

NOW = datetime(2026, 12, 22, 7, 0, tzinfo=UTC)
DAIKIN = "climate.daikin"
BOILER = "climate.boiler"
SPLIT_MODES = ["off", "heat", "cool", "heat_cool", "dry", "fan_only"]
BOILER_MODES = ["off", "heat", "auto"]
_CFG = {"fan_mode": "disabled", "second_climate_entity": BOILER, "manual_grace_seconds": 1800}


def _zone(policy: str | None = None, **extra):
    cfg = dict(_CFG, **extra)
    if policy:
        cfg["backup_takeover"] = policy
    coord, hass, scheduler, events = build_headless_coordinator(
        config=cfg,
        climate_entity=DAIKIN,
        climate_state="off",
        climate_attributes={"current_temperature": 68.0, "hvac_modes": SPLIT_MODES, "temperature": 68.0},
        start_time=NOW,
        skip_startup_coalesce=True,
    )
    with scheduler.installed():
        hass.states.async_set(BOILER, "off", {"current_temperature": 68.0, "hvac_modes": BOILER_MODES})
        scheduler.advance_by(1)
        asyncio.run(coord.automation_engine._set_temperature(69.0, reason="t", mode="heat"))
        scheduler.advance_by(1)
    assert coord.automation_engine.climate_entity == DAIKIN
    return coord, hass, scheduler, events


def _boiler_reads(hass, scheduler, temp: float | None, mode: str | None = None) -> None:
    """The boiler reports a new room temperature (an attribute change of the source not in use)."""
    state = hass.states.get(BOILER)
    attrs = {"hvac_modes": BOILER_MODES}
    if temp is not None:
        attrs["current_temperature"] = temp
    hass.states.async_set(BOILER, mode or state.state, attrs)
    scheduler.advance_by(1)


def _drop_and_wait(hass, scheduler, seconds: int = 125) -> None:
    hass.states.async_set(DAIKIN, "unavailable", {})
    scheduler.advance_by(1)
    scheduler.advance_by(seconds)


def _notices(hass, start: int = 0) -> list[str]:
    return [
        a["data"]["message"]
        for a in hass.action_log[start:]
        if a["domain"] == "notify" and a["service"] != "send_email"
    ]


def _to_boiler(hass, start: int = 0) -> list[tuple[str, str | None]]:
    return [
        (a["service"], a["data"].get("hvac_mode"))
        for a in hass.action_log[start:]
        if a["domain"] == "climate" and a["data"].get("entity_id") == BOILER
    ]


def _hold_events(coord) -> list[dict]:
    return [e for e in coord._event_log if e.get("type") == "heat_source_hold"]


def _heat_threshold(coord) -> float:
    return float(active_thresholds_for(coord)["heat"])


# ------------------------------------------------------------------------------------------ the release-limit table


_INPUTS = sr.LimitInputs(
    heat_threshold_f=68.0, cool_threshold_f=76.0, safety_low_f=55.0, safety_high_f=85.0, margin_f=4
)


@pytest.mark.parametrize(
    ("policy", "job", "low", "high", "basis"),
    [
        ("if_needed", "heat", 64.0, None, "margin"),
        ("if_needed", "cool", None, 80.0, "margin"),
        ("if_needed", "heat_cool", 64.0, 80.0, "margin"),
        ("never", "heat", 55.0, None, "safety"),
        ("never", "cool", None, 85.0, "safety"),
        ("immediate", "heat", 55.0, None, "safety"),
        ("bogus", "heat", 55.0, None, "safety"),  # an unknown stored choice is Right away
    ],
)
def test_the_takeover_row(policy, job, low, high, basis):
    limit = sr.release_limit(sr.HOLD_TAKEOVER, policy, job, _INPUTS)
    assert (limit.low_f, limit.high_f, limit.basis) == (low, high, basis)


def test_the_margin_never_waits_past_the_safety_limit():
    deep = sr.LimitInputs(58.0, 82.0, 55.0, 85.0, 10.0)  # 58 - 10 = 48 is colder than the safe 55
    assert sr.release_limit(sr.HOLD_TAKEOVER, "if_needed", "heat", deep) == sr.ReleaseLimit(55.0, None, "safety")
    assert sr.release_limit(sr.HOLD_TAKEOVER, "if_needed", "cool", deep) == sr.ReleaseLimit(None, 85.0, "safety")
    blind = sr.LimitInputs(None, None, 55.0, 85.0, 4.0)  # no threshold known: the safety limit
    assert sr.release_limit(sr.HOLD_TAKEOVER, "if_needed", "heat", blind) == sr.ReleaseLimit(55.0, None, "safety")


@pytest.mark.parametrize("job", ["off", "fan_only", "dry"])
def test_an_off_job_never_releases(job):
    for policy in sr.BACKUP_TAKEOVER_OPTIONS:
        assert sr.release_limit(sr.HOLD_TAKEOVER, policy, job, _INPUTS) is None
    assert sr.release_limit("some_other_reason", "never", job, _INPUTS) is None


def test_a_reason_with_no_row_of_its_own_uses_the_safety_limits():
    assert sr.release_limit("away_off", "if_needed", "heat", _INPUTS) == sr.ReleaseLimit(55.0, None, "safety")
    assert sr.release_limit("away_off", "if_needed", "cool", _INPUTS) == sr.ReleaseLimit(None, 85.0, "safety")


def test_crossed():
    limit = sr.ReleaseLimit(60.0, 80.0, "margin")
    assert (limit.crossed(59.9), limit.crossed(60.0), limit.crossed(80.0), limit.crossed(80.1)) == (
        "low",
        None,
        None,
        "high",
    )


def test_normalize_backup_takeover():
    assert [sr.normalize_backup_takeover(v) for v in ("never", "if_needed", None, 3, "x")] == [
        "never",
        "if_needed",
        "immediate",
        "immediate",
        "immediate",
    ]


# ------------------------------------------------------------------------------------- Only if too cold or hot


def test_only_if_too_cold_holds_the_boiler_until_the_room_passes_the_margin_then_latches():
    coord, hass, scheduler, _ = _zone("if_needed")
    engine = coord.automation_engine
    threshold = _heat_threshold(coord)
    n = len(hass.action_log)
    with scheduler.installed():
        _drop_and_wait(hass, scheduler)
        # the wait is over: the boiler stays off and the household is told what would still start it
        assert engine.source_router.hold(BOILER, sr.HOLD_TAKEOVER) is not None
        assert engine.climate_entity == DAIKIN
        held = [m for m in _notices(hass, n) if "stays off unless" in m]
        assert len(held) == 1 and DAIKIN in held[0] and BOILER in held[0]
        assert coord._compute_automation_status().code == "heat_source_held"
        assert [e["phase"] for e in _hold_events(coord)] == ["held"]
        # the room cools, but not past the margin: still off
        _boiler_reads(hass, scheduler, threshold - 3.5)
        assert _to_boiler(hass, n) == []
        # past the margin (4 °F by default): the boiler takes the job, with the room temperature in the notice
        _boiler_reads(hass, scheduler, threshold - 4.5)
        scheduler.advance_by(5)
        assert engine.climate_entity == BOILER
        assert hass.states.get(BOILER).state == "heat"
        limit_notes = [m for m in _notices(hass, n) if "room is at" in m]
        assert len(limit_notes) == 1
        released = _hold_events(coord)[-1]
        assert released["phase"] == "released" and released["cause"] == "room_low"
        assert released["limit_f"] == round(threshold - 4.0, 1)
        # the room recovers: the boiler keeps the job (no start / stop cycling)
        _boiler_reads(hass, scheduler, threshold + 1.0)
        scheduler.advance_by(60)
        assert engine.climate_entity == BOILER and hass.states.get(BOILER).state == "heat"
        assert coord._compute_automation_status().code != "heat_source_held"
        # the Daikin is back: it takes the job back and the household is told
        k = len(hass.action_log)
        hass.states.async_set(DAIKIN, "off", {"current_temperature": 68.0, "hvac_modes": SPLIT_MODES})
        scheduler.advance_by(1)
        scheduler.advance_by(605)
    assert engine.climate_entity == DAIKIN
    assert [m for m in _notices(hass, k) if "responding again" in m]
    assert _hold_events(coord)[-1]["phase"] == "back"


def test_the_margin_follows_the_setting():
    coord, hass, scheduler, _ = _zone("if_needed", backup_takeover_margin_f=8.0)
    threshold = _heat_threshold(coord)
    with scheduler.installed():
        _drop_and_wait(hass, scheduler)
        _boiler_reads(hass, scheduler, threshold - 6.0)  # past 4, not past 8
        assert coord.automation_engine.climate_entity == DAIKIN
        _boiler_reads(hass, scheduler, threshold - 8.5)
        scheduler.advance_by(5)
    assert coord.automation_engine.climate_entity == BOILER


# ------------------------------------------------------------------------------------------------- Never


def test_never_starts_the_boiler_only_below_the_vacation_temperature_when_no_safe_temperature_is_set():
    coord, hass, scheduler, _ = _zone("never")
    floor = safety_limits(coord.config).low_f  # blank: the Vacation heating temperature in force
    assert safety_limits(coord.config).low_set is False
    with scheduler.installed():
        _drop_and_wait(hass, scheduler)
        _boiler_reads(hass, scheduler, _heat_threshold(coord) - 6.0)  # well past the margin
        if _heat_threshold(coord) - 6.0 > floor:
            assert coord.automation_engine.climate_entity == DAIKIN
        _boiler_reads(hass, scheduler, floor - 0.5)
        scheduler.advance_by(5)
    assert coord.automation_engine.climate_entity == BOILER
    assert _hold_events(coord)[-1]["cause"] == "safety_low"


def test_never_with_a_lowest_safe_temperature():
    coord, hass, scheduler, _ = _zone("never", safety_heat=60.0)
    with scheduler.installed():
        _drop_and_wait(hass, scheduler)
        _boiler_reads(hass, scheduler, 60.5)
        assert coord.automation_engine.climate_entity == DAIKIN
        assert coord.sources.outage_view()["low_f"] == 60.0
        _boiler_reads(hass, scheduler, 59.5)
        scheduler.advance_by(5)
    assert coord.automation_engine.climate_entity == BOILER


def test_the_wait_stays_strict_below_the_safety_limit():
    coord, hass, scheduler, _ = _zone("never", safety_heat=60.0)
    n = len(hass.action_log)
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(1)
        _boiler_reads(hass, scheduler, 50.0)  # far below the safe temperature, 2 s into the wait
        scheduler.advance_by(60)
        assert coord.automation_engine.climate_entity == DAIKIN and _to_boiler(hass, n) == []
        assert _hold_events(coord) == []
        scheduler.advance_by(70)  # the wait is over: the room is already past the limit
    assert coord.automation_engine.climate_entity == BOILER


def test_a_blip_leaves_no_activity_row_and_no_notice():
    coord, hass, scheduler, _ = _zone("never")
    n = len(hass.action_log)
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(40)
        hass.states.async_set(DAIKIN, "off", {"current_temperature": 68.0, "hvac_modes": SPLIT_MODES})
        scheduler.advance_by(200)
    assert _hold_events(coord) == []
    assert [m for m in _notices(hass, n) if BOILER in m] == []  # (the entity-health notice is a separate feature)


# ------------------------------------------------------------------------------------------- no release cases


def test_an_off_job_never_starts_the_boiler():
    coord, hass, scheduler, _ = _zone("never", safety_heat=60.0)
    with scheduler.installed():
        _drop_and_wait(hass, scheduler)
        # a door/window pause (or an Off day): the job is Off; it goes to the silent Daikin
        asyncio.run(coord.automation_engine._set_hvac_mode("off", reason="door open"))
        scheduler.advance_by(1)
        _boiler_reads(hass, scheduler, 50.0)
        scheduler.advance_by(60)
    assert hass.states.get(BOILER).state == "off"
    assert coord.automation_engine.source_router.hold(BOILER, sr.HOLD_TAKEOVER) is not None


def test_a_room_that_cannot_be_read_keeps_the_boiler_off_and_status_says_so():
    coord, hass, scheduler, _ = _zone("never", safety_heat=60.0)
    with scheduler.installed():
        _boiler_reads(hass, scheduler, None)  # the boiler reports no temperature
        _drop_and_wait(hass, scheduler)
        asyncio.run(coord.sources.async_hold_check("test"))
        assert coord.sources.outage_view()["room_readable"] is False
        assert coord._compute_automation_status().code == "heat_source_held_blind"
    assert hass.states.get(BOILER).state == "off"


# ---------------------------------------------------------------------------------------- live setting changes


def test_changing_never_to_right_away_after_the_wait_lets_the_boiler_take_over_now():
    coord, hass, scheduler, _ = _zone("never")
    with scheduler.installed():
        _drop_and_wait(hass, scheduler)
        assert coord.automation_engine.climate_entity == DAIKIN
        assert coord.sources.apply_backup_takeover({**coord.config, "backup_takeover": "immediate"}) is True
        scheduler.advance_by(5)
    assert coord.automation_engine.climate_entity == BOILER
    assert _hold_events(coord)[-1]["cause"] == "setting"


def test_a_stricter_choice_never_stops_a_boiler_that_took_over():
    coord, hass, scheduler, _ = _zone()
    with scheduler.installed():
        _drop_and_wait(hass, scheduler)
        assert coord.automation_engine.climate_entity == BOILER
        assert coord.sources.apply_backup_takeover({**coord.config, "backup_takeover": "never"}) is True
        scheduler.advance_by(60)
    assert coord.automation_engine.climate_entity == BOILER and hass.states.get(BOILER).state == "heat"
    assert coord.sources.apply_backup_takeover(dict(coord.config)) is False  # nothing changed


def test_the_margin_change_applies_live():
    coord, _hass, _scheduler, _ = _zone("if_needed")
    assert coord.sources.backup_margin_f() == 4.0
    coord.sources.apply_backup_takeover({**coord.config, "backup_takeover_margin_f": 6.0})
    assert coord.sources.backup_margin_f() == 6.0
    coord.sources.apply_backup_takeover({k: v for k, v in coord.config.items() if k != "backup_takeover_margin_f"})
    assert coord.sources.backup_margin_f() == 4.0


@pytest.mark.parametrize(("stored", "expected"), [(None, 4.0), (0.2, 1.0), (40, 10.0), ("x", 4.0), (-1, 4.0)])
def test_the_margin_is_read_within_its_limits(stored, expected):
    coord, _hass, _scheduler, _ = _zone()
    if stored is not None:
        coord.config["backup_takeover_margin_f"] = stored
    assert coord.sources.backup_margin_f() == expected


# ------------------------------------------------------------------------------- Right away: Status and Next Automation


def test_right_away_shows_when_the_boiler_takes_over():
    coord, hass, scheduler, _ = _zone()
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(30)
        view = coord.sources.outage_view()
        assert view["state"] == "confirming" and view["policy"] == "immediate"
        status = coord._compute_automation_status()
        assert status.code == "heat_source_takeover_soon"
        at = coord.sources.takeover_at(scheduler.now())
        assert at is not None and at[1] == BOILER
        assert (at[0] - coord.sources._failover_since[DAIKIN]).total_seconds() == 120  # the wait's own deadline
        action, _time = coord._compute_next_automation_action(
            SimpleNamespace(day_type="cold", hvac_mode="heat", pre_condition=False, windows_recommended=False)
        )
        assert action.code == "heat_source_takeover"
        scheduler.advance_by(100)
        assert coord.sources.outage_view()["state"] == "taken_over"
        assert coord.sources.takeover_at(scheduler.now()) is None
    assert coord.sources.outage_debug()["outage"]["state"] == "taken_over"


def test_right_away_also_says_when_the_daikin_has_its_job_back():
    coord, hass, scheduler, _ = _zone()
    with scheduler.installed():
        _drop_and_wait(hass, scheduler)
        n = len(hass.action_log)
        hass.states.async_set(DAIKIN, "off", {"current_temperature": 68.0, "hvac_modes": SPLIT_MODES})
        scheduler.advance_by(1)
        scheduler.advance_by(605)
    assert len([m for m in _notices(hass, n) if "responding again" in m]) == 1
    assert [e["phase"] for e in _hold_events(coord)] == ["released", "back"]


def test_one_thermostat_has_no_outage_view():
    coord, *_ = build_headless_coordinator(config={"fan_mode": "disabled"}, start_time=NOW, skip_startup_coalesce=True)
    assert coord.sources.outage_view() is None and coord.sources.outage_debug() is None
    asyncio.run(coord.sources.async_hold_check("test"))  # no-op


# ---------------------------------------------------------------- any other hold reason: lifted past a safety limit


def test_another_hold_reason_is_lifted_past_the_safety_limit_until_the_missing_source_is_back():
    coord, hass, scheduler, _ = _zone(safety_heat=60.0)
    router = coord.automation_engine.source_router
    with scheduler.installed():
        router.set_hold(sr.SourceHold(BOILER, "peak_off"))  # e.g. turned off for a high-cost period (#1984)
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(130)  # the takeover wait is over; the boiler is still held for the other reason
        router.clear_hold(BOILER, sr.HOLD_TAKEOVER)
        _boiler_reads(hass, scheduler, 61.0)
        assert router.lifted() == frozenset()
        _boiler_reads(hass, scheduler, 59.0)
        scheduler.advance_by(5)
        assert BOILER in router.lifted()
        assert _hold_events(coord)[-1]["phase"] == "lifted"
        assert hass.states.get(BOILER).state == "heat"
        hass.states.async_set(DAIKIN, "off", {"current_temperature": 68.0, "hvac_modes": SPLIT_MODES})
        scheduler.advance_by(5)
    assert router.lifted() == frozenset()


# ------------------------------------------------------------------------------------- Configure > Core settings


_CORE = {
    "zone_name": "House",
    "weather_entity": "weather.home",
    "climate_entity": DAIKIN,
    "temp_unit": "fahrenheit",
    "notify_service": "notify.notify",
}


def _options(entry_data: dict):
    from tests.test_config_flow import _make_options_flow

    flow, captured = _make_options_flow(entry_data)
    flow.config_entry.title = "House"
    flow.config_entry.unique_id = DAIKIN
    flow.config_entry.entry_id = "z1"
    flow.hass.config_entries.async_entries.return_value = []
    return flow, captured


def _schema(result) -> dict[str, object]:
    return {str(k): k for k in result["data_schema"].schema}


def test_core_shows_the_choice_and_the_margin_only_with_a_second_thermostat():
    flow, _ = _options(dict(_CORE))
    keys = _schema(asyncio.run(flow.async_step_core(None)))
    assert "backup_takeover" not in keys and "backup_takeover_margin_f" not in keys
    flow, _ = _options({**_CORE, "second_climate_entity": BOILER})
    keys = _schema(asyncio.run(flow.async_step_core(None)))
    assert keys["backup_takeover"].default() == "immediate"
    assert keys["backup_takeover_margin_f"].default() == 4.0


@pytest.mark.unit_sensitive
def test_core_margin_in_celsius_is_stored_in_fahrenheit_without_drift():
    base = {**_CORE, "temp_unit": "celsius", "second_climate_entity": BOILER}
    flow, captured = _options(base)
    keys = _schema(asyncio.run(flow.async_step_core(None)))
    assert keys["backup_takeover_margin_f"].default() == 2.2  # 4 °F shown in °C
    asyncio.run(flow.async_step_core({**base, "backup_takeover": "if_needed", "backup_takeover_margin_f": 2.2}))
    assert captured["data"]["backup_takeover_margin_f"] == 4.0  # untouched: no 3.96 °F
    assert captured["data"]["backup_takeover"] == "if_needed"
    flow, captured = _options(base)
    asyncio.run(flow.async_step_core({**base, "backup_takeover_margin_f": 3.0}))
    assert captured["data"]["backup_takeover_margin_f"] == 5.4


def test_core_normalizes_the_choice_and_drops_it_with_the_second_thermostat():
    base = {**_CORE, "second_climate_entity": BOILER}
    flow, captured = _options(base)
    asyncio.run(flow.async_step_core({**base, "backup_takeover": "bogus"}))
    assert captured["data"]["backup_takeover"] == "immediate"
    flow, captured = _options({**base, "backup_takeover": "never", "backup_takeover_margin_f": 6.0})
    asyncio.run(flow.async_step_core(dict(_CORE)))
    assert "backup_takeover" not in captured["data"] and "backup_takeover_margin_f" not in captured["data"]


# ------------------------------------------------------------------------- Activity and debug (assistant: tests_ha)


def test_the_activity_rows():
    from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS

    render = EVENT_RENDERERS["heat_source_hold"]
    base = {"entity": BOILER, "for": DAIKIN, "reason": "takeover"}
    assert render({**base, "phase": "held", "cause": "wait_over"}, "fahrenheit")[0] == (
        f"{BOILER} stays off while {DAIKIN} is not responding"
    )
    released = render({**base, "phase": "released", "cause": "room_low", "room_f": 63.5, "limit_f": 64.0}, "fahrenheit")
    assert released[0] == f"{BOILER} took over from {DAIKIN}, which is not responding (room 63.5°F, below 64.0°F)"
    assert render({**base, "phase": "released", "cause": "wait_over"}, "fahrenheit")[0].endswith("not responding")
    assert render({**base, "phase": "back", "cause": "back"}, "fahrenheit")[0] == (
        f"{DAIKIN} is responding again and has its job back"
    )
    lifted = render({**base, "phase": "lifted", "cause": "safety_high", "room_f": 86.0, "limit_f": 85.0}, "fahrenheit")
    assert "above 85.0°F" in lifted[0]


def test_the_debug_view():
    coord, hass, scheduler, _ = _zone("never")
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(5)
    debug = coord.get_debug_state()["source_outage"]
    assert debug["policy"] == "never" and debug["waits"] == [DAIKIN]
    assert debug["holds"][0]["entity"] == BOILER and debug["holds"][0]["for"] == DAIKIN
    assert debug["outage"]["state"] == "confirming"


@pytest.mark.unit_sensitive
def test_a_celsius_thermostats_reading_is_converted_before_the_release_limit():
    """Issue #1983: on a Celsius install the boiler's current_temperature is in degrees C. A room at 18 C (64.4 F)
    is above the vacation floor and keeps the boiler off; 13 C (55.4 F) is below it and starts it. Before the fix
    18 was read as 18 F and the boiler started at once with Never, just notify."""
    coord, hass, scheduler, _ = _zone("never", temp_unit="celsius")
    floor_f = safety_limits(coord.config).low_f
    assert (13.0 * 1.8 + 32.0) < floor_f < (18.0 * 1.8 + 32.0)  # precondition: the two readings straddle the floor
    with scheduler.installed():
        _drop_and_wait(hass, scheduler)
        _boiler_reads(hass, scheduler, 18.0)
        scheduler.advance_by(5)
        assert coord.automation_engine.climate_entity == DAIKIN
        _boiler_reads(hass, scheduler, 13.0)
        scheduler.advance_by(5)
    assert coord.automation_engine.climate_entity == BOILER
    assert _hold_events(coord)[-1]["cause"] == "safety_low"
