"""Issue #2170: one wrong outdoor reading turned the heating off, and the thermostat then refused to start again.

Occupant view: a wrong reading changes nothing for an hour, the heating comes back on a thermostat that only starts with
"turn on", a refusing thermostat is not asked every five minutes, and the owner hears within about half an hour.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.climate_advisor import automation as automation_module
from custom_components.climate_advisor import zone_capability as zc
from custom_components.climate_advisor.const import (
    HVAC_CMD_REFUSED_MANY,
    HVAC_CMD_REFUSED_RETRY_S,
    LOCKOUT_ENGAGE_HOLD_S,
)
from tests.test_comfort_stall import _rig
from tests.test_hvac_mode_alignment import NOW, _netatmo_engine, _patched, _Timers
from tests.test_tou_bank_auto_setpoint_2151 import _pre_heat_day
from tools.sim_harness.run_production import run_production_scenario

T0 = datetime(2026, 1, 15, 17, 0, tzinfo=UTC)
TURN_ON = 256


# ── 1. the outdoor limit waits an hour ───────────────────────────────────────────────────────────────────────────
def _walk(minutes_and_past: list[tuple[int, bool]]) -> list[bool]:
    engaged, since, out = False, None, []
    for minute, past in minutes_and_past:
        engaged, since = zc.hold_lockout_engage(
            engaged=engaged,
            stepped=past,
            past_since=since,
            now=T0 + timedelta(minutes=minute),
            hold_s=LOCKOUT_ENGAGE_HOLD_S,
        )
        out.append(engaged)
    return out


def test_the_limit_counts_after_an_hour_and_ends_at_once():
    assert _walk([(0, True), (59, True), (60, True), (61, False)]) == [False, False, True, False]


def test_one_reading_back_inside_starts_the_hour_again():
    assert _walk([(0, True), (50, True), (55, False), (60, True), (119, True), (120, True)]) == [
        False, False, False, False, False, True,
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("key", "flag", "past", "inside"),
    [
        ("heat_lockout_outdoor_temp", "_heat_lockout_engaged", 67.5, 40.0),
        ("cool_lockout_outdoor_temp", "_cool_lockout_engaged", 55.0, 85.0),
    ],
    ids=["heating", "cooling"],
)
def test_the_engine_holds_both_limits(key, flag, past, inside):
    engine = _netatmo_engine()
    engine.config[key] = 66.2 if "heat" in key else 60.0
    with patch.object(automation_module.dt_util, "now") as now:
        seen = []
        for minute, temp in ((0, past), (40, past), (41, inside), (45, past), (100, past), (105, past), (106, inside)):
            now.return_value = T0 + timedelta(minutes=minute)
            engine.update_outdoor_temp(temp)
            seen.append(getattr(engine, flag))
    assert seen == [False, False, False, False, False, True, False]


# ── 2. starting a thermostat that refuses heat from Off ──────────────────────────────────────────────────────────
def _refusing_engine(*, modes=("auto", "heat", "off"), features: int = 1 | TURN_ON, silent: bool = False):
    """Off; refuses (or never answers) heat and a setpoint; ``turn_on`` brings it back in auto at 62 F."""
    engine = _netatmo_engine(modes=modes, supported_features=features)
    st = engine.hass.states.get.return_value
    st.state = "off"
    accept = engine.hass.services.async_call.side_effect

    async def _call(domain, service, data, **kw):
        if st.state == "off" and service != "turn_on" and data.get("hvac_mode") != "off":
            engine.calls.append((service, dict(data)))
            if silent:
                return
            raise HomeAssistantError("403 - Forbidden")
        await accept(domain, service, data, **kw)
        if service == "turn_on":
            st.state = "auto"
            st.attributes["temperature"] = 62.0

    engine.hass.services.async_call = AsyncMock(side_effect=_call)
    return engine


def _count(engine, service: str) -> int:
    return sum(1 for s, _ in engine.calls if s == service)


def _write(engine, *, fire: tuple[int, ...] = ()) -> None:
    timers = _Timers()
    p1, p2, p3 = _patched(timers)
    with p1, p2, p3:
        asyncio.run(engine._set_temperature(70.0, reason="t", mode="heat"))
        for delay in fire:
            timers.fire(engine, delay)


def test_a_refused_start_is_followed_by_turn_on_and_the_temperature():
    engine = _refusing_engine()
    _write(engine)
    st = engine.hass.states.get.return_value
    assert _count(engine, "turn_on") == 1
    assert (st.state, st.attributes["temperature"]) == ("auto", 70.0)
    with patch.object(automation_module.dt_util, "now", return_value=NOW):
        assert engine.recognise_own_mode_echo("auto") is True, "its answer is our own doing, not a manual change"


@pytest.mark.parametrize(
    "case",
    [
        {"features": 1},
        {"modes": ("heat", "cool", "off")},
        {"modes": ("heat", "off")},
    ],
    ids=["offers_no_turn_on", "heats_and_cools", "no_schedule_auto"],
)
def test_other_thermostats_are_never_turned_on_this_way(case):
    engine = _refusing_engine(**case)
    _write(engine)
    assert _count(engine, "turn_on") == 0


def test_completely_off_while_away_is_never_started():
    engine = _refusing_engine()
    with patch.object(type(engine), "full_off_now", lambda _self: frozenset({engine.climate_entity})):
        assert engine._can_restart_with_turn_on("heat") is False


def test_a_start_that_is_never_answered_is_followed_by_one_turn_on():
    engine = _refusing_engine(silent=True)
    spawned = []
    engine._spawn_whf_task = spawned.append
    _write(engine, fire=(10, 130))
    assert len(spawned) == 1
    asyncio.run(spawned[0])
    assert _count(engine, "turn_on") == 1
    assert engine.hass.states.get.return_value.state == "auto"


def test_the_house_warms_up_again_on_the_simulated_thermostat():
    scenario = _pre_heat_day(["restarts_only_with_turn_on"], "off")
    scenario["config"]["thermostat_supported_features"] = 1 | TURN_ON
    result = run_production_scenario(scenario, use_coordinator=True)
    assert result.callback_errors == []
    climate = [e for e in result.action_log if e.get("domain") == "climate"]
    assert sum(e["service"] == "turn_on" for e in climate) == 1
    after = climate[[e["service"] for e in climate].index("turn_on") + 1 :]
    assert any(e["service"] == "set_temperature" for e in after)


# ── 3. fewer retries ─────────────────────────────────────────────────────────────────────────────────────────────
def test_three_refusals_in_a_row_pause_the_five_minute_check():
    engine = _refusing_engine()
    with patch.object(automation_module.dt_util, "now", return_value=T0):
        for count in range(1, HVAC_CMD_REFUSED_MANY + 1):
            engine._note_hvac_command_failed("heat", RuntimeError("403"))
            assert engine.refusals_say_wait(T0) is (count >= HVAC_CMD_REFUSED_MANY)
    assert engine.refusals_say_wait(T0 + timedelta(seconds=HVAC_CMD_REFUSED_RETRY_S - 1)) is True
    assert engine.refusals_say_wait(T0 + timedelta(seconds=HVAC_CMD_REFUSED_RETRY_S)) is False
    with patch.object(automation_module.dt_util, "now", return_value=T0):
        engine._note_hvac_command_ok("heat")
    assert engine.refusals_say_wait(T0) is False


# ── 4. the earlier, clearer warning ──────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(("minutes", "alerts"), [(29, 0), (30, 1)])
def test_half_an_hour_of_refusals_warns_and_says_why(minutes, alerts):
    rig = _rig()
    try:
        ae = rig.coord.automation_engine
        ae._hvac_cmd_fail_announced = "failed"
        ae._hvac_cmd_fail_since = rig.now - timedelta(minutes=minutes)
        rig.tick(0, 62.0)
        messages = [message for _title, message, _type, _kw in rig.notifications]
    finally:
        rig.close()  # it replaces the clock of whole modules
    assert len(messages) == alerts
    assert all("has refused Climate Advisor's commands for 30 minutes" in m for m in messages)


def test_the_warning_reads_in_plain_words():
    from custom_components.climate_advisor import i18n

    text = i18n.render_en(
        i18n.Msg(
            "notify.stall_refused_message", gap="6°F", direction="heat", edge=i18n.Temp(68.0, "fahrenheit"), minutes=31
        )
    )
    assert "6°F below your comfort band" in text and "for 31 minutes" in text
