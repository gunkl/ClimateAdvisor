"""Issue #1940: "Whole-house fan recommended", Climate Advisor's own fan decision as a signal.

Occupant story: a household whose fan Climate Advisor cannot switch (or that wants its own automation in charge) needs
to know when Climate Advisor would run the whole-house fan. ``binary_sensor.<zone>_whole_house_fan_recommended`` is on
exactly then: with the Automation switch on or off, whoever runs the fan. It reuses the decision (the nat-vent FSM, the
economizer FSM, the fan stop check, the safety predicates) through the REAL ``AutomationEngine``; nothing here
re-implements a rule.
"""

from __future__ import annotations

import asyncio
import json
import types
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from custom_components.climate_advisor import binary_sensor as binary_sensor_platform
from custom_components.climate_advisor import nat_vent_gate
from custom_components.climate_advisor.bedtime_window_advice import VETO_BEDTIME_CLOSE_WINDOWS
from custom_components.climate_advisor.const import CONF_FAN_MODE, FAN_MODE_HVAC, FAN_MODE_WHOLE_HOUSE
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.economizer_fsm import EconomizerFsmEventKind, EconomizerTransition
from custom_components.climate_advisor.economizer_lifecycle import EconomizerLifecycleState
from custom_components.climate_advisor.fan_thermostat_decision import FanThermostatOutcome
from custom_components.climate_advisor.nat_vent_exit import NatVentExitReason
from custom_components.climate_advisor.nat_vent_fsm import (
    NatVentFsmEventKind,
    NatVentTransition,
    explain_entry_gate,
)
from custom_components.climate_advisor.nat_vent_gate import NatVentStartVeto
from custom_components.climate_advisor.nat_vent_lifecycle import NatVentLifecycleState
from custom_components.climate_advisor.natural_ventilation import (
    NAT_VENT_START_IDLE_OPEN,
    NAT_VENT_START_PAUSED_REACTIVATION,
    NAT_VENT_START_SIGNAL,
)
from custom_components.climate_advisor.whf_signal import (
    DETAIL_CYCLING_IDLE,
    DETAIL_REACTIVATION_LOCKOUT,
    DETAIL_TO_REASON,
    REASONS,
    WHF_RECOMMENDED_KEY,
    WhfSignal,
    WhfSignalFacts,
    decide_whf_signal,
)
from tests.test_door_pause_recorded_1132 import _AUTOMATION, _DAY, _engine

_PKG = Path(__file__).resolve().parents[1] / "custom_components" / "climate_advisor"
_LANGS = (
    "en",
    "fr",
    "es",
    "de",
    "nl",
    "ja",
    "pt",
    "it",
    "pl",
    "uk",
    "ko",
    "hi",
    "ar",
    "ru",
    "zh-Hans",
    "zh-Hant",
    "tr",
)
_ACTIVE = NatVentLifecycleState.ACTIVE_FULL_GATE
_INACTIVE = NatVentLifecycleState.INACTIVE


# ---------------------------------------------------------------------------
# The pure ordering
# ---------------------------------------------------------------------------


def _nv(to_state=_ACTIVE, *, fan=True, exit_reason=None, veto=None) -> NatVentTransition:
    return NatVentTransition(
        from_state=_INACTIVE,
        to_state=to_state,
        event_kind=NatVentFsmEventKind.TICK,
        exit_reason=exit_reason,
        fan_should_be_active=fan,
        veto=None if veto is None else NatVentStartVeto(veto),
    )


def _eco(to_state=EconomizerLifecycleState.INACTIVE, *, deferred=False) -> EconomizerTransition:
    return EconomizerTransition(
        from_state=EconomizerLifecycleState.INACTIVE,
        to_state=to_state,
        event_kind=EconomizerFsmEventKind.TICK,
        deferred=deferred,
    )


def _facts(**kw) -> WhfSignalFacts:
    base = {
        "fireplace": False,
        "windows_closed": False,
        "window_settling": False,
        "indoor_known": True,
        "occupant_thermostat": False,
        "fan_running": False,
        "outdoor_air_blocked": False,
        "humid_blocks": False,
        "nat_vent_session": False,
        "nat_vent": _nv(),
        "gate_failures": (),
        "economizer": _eco(),
        "economizer_session": False,
        "thermostat_check": FanThermostatOutcome.KEEP,
    }
    base.update(kw)
    return WhfSignalFacts(**base)


_COOL = EconomizerLifecycleState.COOL_DOWN


@pytest.mark.parametrize(
    ("facts", "on", "reason", "detail"),
    [
        (_facts(), True, "free_cooling", None),
        (_facts(nat_vent=_nv(NatVentLifecycleState.ACTIVE_SOFT_START)), True, "soft_start", None),
        # safety first: each beats an otherwise good start
        (_facts(fireplace=True, windows_closed=True), False, "fireplace", None),
        (_facts(windows_closed=True), False, "windows_closed", None),
        (_facts(indoor_known=False), False, "temperature_unknown", None),
        (_facts(outdoor_air_blocked=True, fan_running=True), False, "outdoor_air", "outdoor_air"),
        (_facts(occupant_thermostat=True), False, "occupant_thermostat", None),
        (_facts(thermostat_check=FanThermostatOutcome.STOP_COOLED_TO_FLOOR), False, "house_cool_enough", None),
        (_facts(thermostat_check=FanThermostatOutcome.STOP_DEACTIVATE), False, "outdoor_not_cooler", None),
        # the start question
        (_facts(window_settling=True), False, "window_settling", None),
        (
            _facts(nat_vent=_nv(NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT)),
            False,
            "outdoor_not_cooler",
            DETAIL_REACTIVATION_LOCKOUT,
        ),
        (_facts(nat_vent=_nv(_INACTIVE, veto="humid_air")), False, "humid_air", "humid_air"),
        (
            _facts(nat_vent=_nv(_INACTIVE, veto="forecast_peak_above_threshold")),
            False,
            "outdoor_not_cooler",
            "forecast_peak_above_threshold",
        ),
        (_facts(nat_vent=_nv(_INACTIVE, veto=VETO_BEDTIME_CLOSE_WINDOWS)), False, "house_cool_enough", None),
        (_facts(nat_vent=_nv(fan=False)), False, "house_cool_enough", DETAIL_CYCLING_IDLE),
        (
            _facts(nat_vent=_nv(_INACTIVE), gate_failures=("indoor_at_or_below_comfort_floor",)),
            False,
            "house_cool_enough",
            "indoor_at_or_below_comfort_floor",
        ),
        (
            _facts(nat_vent=_nv(_INACTIVE), gate_failures=("outdoor_not_cooler_than_indoor", "x")),
            False,
            "outdoor_not_cooler",
            "outdoor_not_cooler_than_indoor",
        ),
        # a live session: its own tick
        (_facts(nat_vent_session=True, fan_running=True), True, "free_cooling", None),
        (_facts(nat_vent_session=True, nat_vent=_nv(fan=False), fan_running=True), False, "house_cool_enough", None),
        (
            _facts(nat_vent_session=True, nat_vent=_nv(_INACTIVE, exit_reason=NatVentExitReason.OUTDOOR_RISE)),
            False,
            "outdoor_not_cooler",
            "outdoor_rise",
        ),
        (
            _facts(nat_vent_session=True, nat_vent=_nv(_INACTIVE, exit_reason=NatVentExitReason.AWAY_CEILING)),
            False,
            "too_warm_for_fan",
            "away_ceiling",
        ),
        (
            _facts(nat_vent_session=True, nat_vent=_nv(NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT)),
            False,
            "outdoor_not_cooler",
            DETAIL_REACTIVATION_LOCKOUT,
        ),
        (_facts(nat_vent_session=True, nat_vent=_nv(_INACTIVE)), False, "house_cool_enough", None),
        (_facts(nat_vent=_nv(_INACTIVE)), False, "outdoor_not_cooler", None),
        # humid air blocks a fan that is not running, never a running one (#1691, start-only)
        (_facts(nat_vent_session=True, humid_blocks=True, fan_running=False), False, "humid_air", "humid_air"),
        (_facts(nat_vent_session=True, humid_blocks=True, fan_running=True), True, "free_cooling", None),
        # window cooling when nat-vent says no
        (_facts(nat_vent=_nv(_INACTIVE), gate_failures=("outdoor_above_threshold",), economizer=_eco(_COOL)), True,
         "window_cooling", None),
        (_facts(nat_vent=_nv(_INACTIVE), gate_failures=("outdoor_above_threshold",), economizer=_eco(_COOL,
         deferred=True)), False, "outdoor_not_cooler", None),
        (_facts(nat_vent=_nv(_INACTIVE), gate_failures=("outdoor_above_threshold",), economizer=_eco(_COOL),
         humid_blocks=True), False, "outdoor_not_cooler", None),
        (_facts(nat_vent=_nv(_INACTIVE), gate_failures=("outdoor_above_threshold",), economizer=_eco(_COOL),
         humid_blocks=True, economizer_session=True), True, "window_cooling", None),
        (_facts(nat_vent=_nv(_INACTIVE), gate_failures=("outdoor_above_threshold",), economizer=None), False,
         "outdoor_not_cooler", None),
    ],
)  # fmt: skip
def test_the_signal_orders_the_existing_answers(facts, on, reason, detail) -> None:
    signal = decide_whf_signal(facts)
    assert (signal.on, signal.reason) == (on, reason)
    if detail is not None:
        assert signal.detail == detail
    assert signal.fan_running is facts.fan_running
    assert signal.reason in REASONS


def test_every_code_the_deciding_functions_give_has_a_plain_reason() -> None:
    vetoes = {
        nat_vent_gate.FORECAST_PEAK_ABOVE_THRESHOLD,
        nat_vent_gate.FLOOR_IMMINENT,
        nat_vent_gate.HUMID_AIR,
        nat_vent_gate.OUTDOOR_AIR,
        nat_vent_gate.NO_COOLING_DAY,
        nat_vent_gate.RECENT_HEATING,
        VETO_BEDTIME_CLOSE_WINDOWS,
    }
    gate = {
        "temperature_unavailable",
        "outdoor_not_cooler_than_indoor",
        "indoor_at_or_below_comfort_floor",
        "outdoor_above_threshold",
        "indoor_above_ceiling",
    }
    exits = {r.value for r in NatVentExitReason if r is not NatVentExitReason.NONE}
    stops = {o.value for o in FanThermostatOutcome if o is not FanThermostatOutcome.KEEP}
    own = {DETAIL_REACTIVATION_LOCKOUT, DETAIL_CYCLING_IDLE}
    assert vetoes | gate | exits | stops | own == set(DETAIL_TO_REASON)
    assert set(DETAIL_TO_REASON.values()) <= set(REASONS)
    # the gate slugs listed above are the ones the one gate implementation gives
    seen: set[str] = set()
    from custom_components.climate_advisor.nat_vent_gate import NatVentGateInputs, explain_nat_vent_gate

    for indoor, outdoor in ((None, 60.0), (60.0, 70.0), (66.0, 90.0)):
        seen |= set(
            explain_nat_vent_gate(
                NatVentGateInputs(
                    outdoor=outdoor,
                    indoor=indoor,
                    comfort_heat_raw=68.0,
                    sleep_heat=66.0,
                    in_sleep_window=False,
                    comfort_cool=74.0,
                    nat_vent_delta=3.0,
                    hysteresis=1.0,
                    fan_mode="hvac_fan",
                    aggressive_savings=False,
                )
            )
        )
    assert seen <= gate and seen >= {"temperature_unavailable", "outdoor_not_cooler_than_indoor"}


# ---------------------------------------------------------------------------
# Through the real engine
# ---------------------------------------------------------------------------


def _ask(engine, *, economizer_windows_open: bool = True) -> WhfSignalFacts | None:
    with (
        patch(f"{_AUTOMATION}.dt_util.now", return_value=_DAY),
        patch(f"{_AUTOMATION}.dt_util.parse_datetime", side_effect=datetime.fromisoformat),
    ):
        return engine.natural_vent.whole_house_fan_signal_facts(
            economizer_windows_open=economizer_windows_open, current_hour=_DAY.hour
        )


def _signal(engine) -> WhfSignal:
    facts = _ask(engine)
    assert facts is not None
    return decide_whf_signal(facts)


def _start(engine, profile):
    with (
        patch(f"{_AUTOMATION}.dt_util.now", return_value=_DAY),
        patch(f"{_AUTOMATION}.dt_util.parse_datetime", side_effect=datetime.fromisoformat),
    ):
        return engine.natural_vent.nat_vent_start_decision(profile, indoor=72.0, outdoor=65.0)


def test_on_when_a_window_is_open_and_outside_is_cooler() -> None:
    signal = _signal(_engine())
    assert (signal.on, signal.reason, signal.fan_running) == (True, "free_cooling", False)


def test_only_for_the_whole_house_fan_mode() -> None:
    engine = _engine()
    engine.config[CONF_FAN_MODE] = FAN_MODE_HVAC
    assert _ask(engine) is None


@pytest.mark.parametrize(
    "occupant",
    [
        pytest.param(lambda e: setattr(e.fan_owner, "override_active", True), id="fan_override"),
        pytest.param(lambda e: setattr(e.fan_owner, "off_hold_until", _DAY + timedelta(hours=1)), id="fan_off_hold"),
        pytest.param(lambda e: setattr(e, "_grace_active", True), id="grace"),
    ],
)
def test_who_runs_the_fan_and_climate_advisors_pauses_do_not_change_the_answer(occupant) -> None:
    engine = _engine()
    occupant(engine)
    # Climate Advisor itself would not start its fan now (the start decision or the one refusal list says no) ...
    with patch(f"{_AUTOMATION}.dt_util.now", return_value=_DAY):
        refusal = engine.fan_owner.fan_start_runtime_refusal()
    for profile in (NAT_VENT_START_PAUSED_REACTIVATION, NAT_VENT_START_IDLE_OPEN):
        assert _start(engine, profile).to_state is _INACTIVE or refusal is not None, profile.name
    # ... but the fan would help, whoever runs it
    assert _signal(engine).on is True


def test_the_occupants_thermostat_change_keeps_it_off() -> None:
    engine = _engine()
    engine._manual_override_active = True
    engine._manual_override_mode = "heat"
    signal = _signal(engine)
    assert (signal.on, signal.reason) == (False, "occupant_thermostat")


def test_the_same_answer_with_automation_off() -> None:
    on = _engine()
    off = _engine()
    off.dry_run = True
    assert _signal(on) == _signal(off)
    off._test_state.attributes["current_temperature"] = 66.0  # at the comfort floor
    on._test_state.attributes["current_temperature"] = 66.0
    assert _signal(on) == _signal(off) and _signal(off).on is False


def _session(engine, *, fan_active: bool, indoor: float) -> None:
    engine.natural_vent.active = True
    engine.fan_owner.active = fan_active
    engine._test_state.attributes["current_temperature"] = indoor


def test_a_live_session_answers_with_its_own_cycling_and_does_not_latch() -> None:
    engine = _engine()
    _session(engine, fan_active=True, indoor=71.0)  # inside the cycling band (off 70, on 72): a running fan runs on
    assert _signal(engine).on is True
    engine._test_state.attributes["current_temperature"] = 69.5  # below the off point: the session idles its fan
    signal = _signal(engine)
    assert (signal.on, signal.reason, signal.detail, signal.fan_running) == (
        False,
        "house_cool_enough",
        DETAIL_CYCLING_IDLE,
        True,
    ), "the signal must not stay on just because the fan runs"


def test_the_cycling_band_reads_the_real_fan_whoever_runs_it() -> None:
    occupant = _engine()
    _session(occupant, fan_active=False, indoor=71.0)
    occupant.fan_owner.physical_state = lambda: True  # the occupant runs the fan
    assert _signal(occupant).on is True
    idle = _engine()
    _session(idle, fan_active=False, indoor=71.0)
    idle.fan_owner.physical_state = lambda: False
    signal = _signal(idle)
    assert (signal.on, signal.reason) == (False, "house_cool_enough")


def test_humid_air_blocks_a_start_but_not_a_running_fan() -> None:
    blocked = types.SimpleNamespace(blocks=True)
    running = _engine()
    _session(running, fan_active=True, indoor=73.0)
    running.fan_limits.humid_air_verdict = lambda now=None: blocked
    assert _signal(running).on is True
    idle = _engine()
    _session(idle, fan_active=False, indoor=73.0)
    idle.fan_owner.physical_state = lambda: False
    idle.fan_limits.humid_air_verdict = lambda now=None: blocked
    signal = _signal(idle)
    assert (signal.on, signal.reason) == (False, "humid_air")


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        pytest.param(lambda e: setattr(e, "_fireplace_lock", True), "fireplace", id="fire"),
        pytest.param(lambda e: setattr(e, "_sensor_check_callback", lambda: False), "windows_closed", id="sealed"),
        pytest.param(
            lambda e: setattr(e.natural_vent, "no_live_open_sensor_for_start", lambda: True),
            "window_settling",
            id="settling",
        ),
        pytest.param(lambda e: e._test_state.attributes.pop("current_temperature"), "temperature_unknown", id="blind"),
        pytest.param(
            lambda e: setattr(e.fan_limits, "outdoor_air_blocked", lambda: True), "outdoor_air", id="outdoor_air"
        ),
    ],
)
def test_the_safety_rules_keep_it_off(setup, reason) -> None:
    engine = _engine()
    setup(engine)
    signal = _signal(engine)
    assert (signal.on, signal.reason) == (False, reason)


def test_the_reactivation_lockout_keeps_it_off() -> None:
    engine = _engine()
    engine.natural_vent.outdoor_exit_time = _DAY  # outdoor just warmed past indoor: inside the lockout
    signal = _signal(engine)
    assert (signal.on, signal.detail) == (False, DETAIL_REACTIVATION_LOCKOUT)


def test_the_signal_reads_without_writing_anything() -> None:
    engine = _engine()
    engine.fan_owner.off_hold_until = _DAY - timedelta(minutes=1)  # lapsed: a decision read would end the hold
    # an engine part is built the first time it is asked: have them there before looking
    parts = (
        engine.fan_limits,
        engine.fan_owner,
        engine.heat_or_cool,
        engine.natural_vent,
        engine.radiator,
        engine.whf_safety,
        engine.window_cooling,
    )
    before = dict(vars(engine))
    parts_before = [dict(vars(p)) for p in parts]
    _signal(engine)
    assert vars(engine).keys() == before.keys()
    assert [dict(vars(p)) for p in parts] == parts_before
    assert engine.fan_owner.off_hold_until == _DAY - timedelta(minutes=1)
    engine.hass.services.async_call.assert_not_called()


# ---------------------------------------------------------------------------
# The shared builder and profile (defaults unchanged)
# ---------------------------------------------------------------------------


def test_signal_profile_is_the_routine_recheck_question_without_fan_ownership() -> None:
    assert NAT_VENT_START_SIGNAL.fan_ownership is False
    assert NAT_VENT_START_SIGNAL.grace_active is False
    assert NAT_VENT_START_SIGNAL.paused_by_door is True
    assert NAT_VENT_START_SIGNAL.apply_reactivation_floor is True
    assert NAT_VENT_START_SIGNAL.humid_guard is True and NAT_VENT_START_SIGNAL.soft_start is True
    assert NAT_VENT_START_SIGNAL.live_lifecycle_state is False
    assert NAT_VENT_START_IDLE_OPEN.fan_ownership is True and NAT_VENT_START_PAUSED_REACTIVATION.fan_ownership is True


def test_fan_ownership_false_drops_only_the_fan_override_and_the_fan_off_hold() -> None:
    engine = _engine()
    engine.fan_owner.override_active = True
    engine.fan_owner.off_hold_until = _DAY + timedelta(hours=1)
    with patch(f"{_AUTOMATION}.dt_util.now", return_value=_DAY):
        default = engine.natural_vent.build_nat_vent_fsm_inputs(now=_DAY, indoor=72.0, outdoor=65.0)
        owned = engine.natural_vent.build_nat_vent_fsm_inputs(now=_DAY, indoor=72.0, outdoor=65.0, fan_ownership=True)
        free = engine.natural_vent.build_nat_vent_fsm_inputs(now=_DAY, indoor=72.0, outdoor=65.0, fan_ownership=False)
    assert owned == default
    assert (default.override_active, default.fan_off_hold_active) == (True, True)
    assert (free.override_active, free.fan_off_hold_active) == (False, False)
    assert replace(free, override_active=True, fan_off_hold_active=True) == default
    engine._manual_override_active = True
    with patch(f"{_AUTOMATION}.dt_util.now", return_value=_DAY):
        free = engine.natural_vent.build_nat_vent_fsm_inputs(now=_DAY, indoor=72.0, outdoor=65.0, fan_ownership=False)
    assert free.override_active is True, "the occupant's thermostat change still counts"


def test_explain_entry_gate_is_the_fsm_gate() -> None:
    engine = _engine()
    with patch(f"{_AUTOMATION}.dt_util.now", return_value=_DAY):
        _state, ok = engine.natural_vent._nat_vent_start_inputs(NAT_VENT_START_SIGNAL, indoor=72.0, outdoor=65.0)
        _state, warm = engine.natural_vent._nat_vent_start_inputs(NAT_VENT_START_SIGNAL, indoor=72.0, outdoor=75.0)
    assert explain_entry_gate(ok) == []
    assert "outdoor_not_cooler_than_indoor" in explain_entry_gate(warm)


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------


def _coordinator(fan_mode: str = FAN_MODE_WHOLE_HOUSE):
    c = object.__new__(ClimateAdvisorCoordinator)
    c.config = {CONF_FAN_MODE: fan_mode}
    c.automation_engine = MagicMock()
    c.day_record.record = None
    return c


def test_coordinator_asks_the_engine_with_its_facts(monkeypatch) -> None:
    from custom_components.climate_advisor import zone_part

    calls: list = []

    def _decide_sync(coordinator, method, *args, **kwargs):
        calls.append((coordinator, method, kwargs))
        return _facts()

    monkeypatch.setattr(zone_part, "decide_sync", _decide_sync)
    c = _coordinator()
    signal = c.signals.whole_house_fan_recommendation()
    assert signal is not None and signal.on is True
    ((who, method, kwargs),) = calls
    assert who is c and method == c.automation_engine.natural_vent.whole_house_fan_signal_facts
    assert kwargs["economizer_windows_open"] is False  # no record today
    c.day_record.record = types.SimpleNamespace(windows_physically_opened=True, window_physical_close_time=None)
    assert c._economizer_windows_open() is True
    c.day_record.record.window_physical_close_time = _DAY
    assert c._economizer_windows_open() is False


def test_coordinator_gives_none_without_the_mode_or_on_failure(monkeypatch) -> None:
    from custom_components.climate_advisor import zone_part

    assert _coordinator(FAN_MODE_HVAC).signals.whole_house_fan_recommendation() is None
    monkeypatch.setattr(zone_part, "decide_sync", MagicMock(side_effect=RuntimeError("boom")))
    assert _coordinator().signals.whole_house_fan_recommendation() is None


# ---------------------------------------------------------------------------
# The entity
# ---------------------------------------------------------------------------


def _setup(config: dict, removed: list[str], monkeypatch) -> list:
    coordinator = MagicMock()
    coordinator.config = config
    coordinator.last_update_success = True
    entry = MagicMock()
    entry.entry_id = "zone1"
    entry.title = "Living Room"
    entry.runtime_data = coordinator
    registry = MagicMock()
    registry.async_get_entity_id.side_effect = lambda _p, _d, uid: (
        "binary_sensor.living_room_whole_house_fan_recommended" if uid == f"zone1_{WHF_RECOMMENDED_KEY}" else None
    )
    registry.async_remove.side_effect = removed.append
    monkeypatch.setattr(binary_sensor_platform.er, "async_get", lambda _hass: registry)
    added: list = []
    asyncio.run(binary_sensor_platform.async_setup_entry(MagicMock(), entry, added.extend))
    return [
        e for e in added if isinstance(e, binary_sensor_platform.ClimateAdvisorWholeHouseFanRecommendedBinarySensor)
    ]


def test_the_entity_exists_only_for_the_whole_house_fan_mode(monkeypatch) -> None:
    removed: list[str] = []
    (ent,) = _setup({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE}, removed, monkeypatch)
    assert removed == []
    assert ent._attr_unique_id == "zone1_whole_house_fan_recommended"  # owner-approved, never change
    assert ent._attr_translation_key == WHF_RECOMMENDED_KEY
    assert getattr(ent, "_attr_device_class", None) is None
    assert _setup({CONF_FAN_MODE: FAN_MODE_HVAC}, removed, monkeypatch) == []
    assert removed == ["binary_sensor.living_room_whole_house_fan_recommended"], "a stale entity is removed"
    assert _setup({}, [], monkeypatch) == []


def test_the_entity_state_attributes_and_writes_only_on_change(monkeypatch, caplog) -> None:
    (ent,) = _setup({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE}, [], monkeypatch)
    ent.hass = MagicMock()
    coord = ent.coordinator
    coord.signals.whole_house_fan_recommendation.return_value = WhfSignal(True, "free_cooling", None, False)
    asyncio.run(ent.async_added_to_hass())
    coord.signals.async_add_listener.assert_called_once_with(ent._refresh)
    assert ent.available is True and ent.is_on is True
    assert ent.extra_state_attributes == {"reason": "free_cooling", "detail": None, "fan_running": False}
    ent.async_write_ha_state = MagicMock()
    ent._refresh()
    assert not ent.async_write_ha_state.called, "unchanged answer: no write"
    coord.signals.whole_house_fan_recommendation.return_value = WhfSignal(
        False, "house_cool_enough", "cycling_idle", True
    )
    with caplog.at_level("INFO", logger=binary_sensor_platform.__name__):
        ent._refresh()
    assert ent.async_write_ha_state.called and ent.is_on is False
    assert "Whole-house fan recommended: off reason=house_cool_enough" in caplog.text
    coord.signals.whole_house_fan_recommendation.return_value = None
    ent._recompute()
    assert ent.available is False and ent.is_on is None and ent.extra_state_attributes == {}


def test_the_entity_reads_the_signal_on_first_use_and_does_not_log_a_flip_to_unknown(monkeypatch, caplog) -> None:
    (ent,) = _setup({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE}, [], monkeypatch)
    coord = ent.coordinator
    coord.signals.whole_house_fan_recommendation.return_value = WhfSignal(True, "window_cooling", None, True)
    assert ent.is_on is True, "read on first use, before the entity is added"
    assert coord.signals.whole_house_fan_recommendation.call_count == 1
    ent._written = ent._shown()
    coord.signals.whole_house_fan_recommendation.return_value = None
    ent.async_write_ha_state = MagicMock()
    with caplog.at_level("INFO", logger=binary_sensor_platform.__name__):
        ent._refresh()
    assert ent.async_write_ha_state.called and ent.is_on is None
    assert "Whole-house fan recommended" not in caplog.text


# ---------------------------------------------------------------------------
# Catalogs and icons
# ---------------------------------------------------------------------------


def test_every_language_names_the_entity_its_states_attributes_and_reasons() -> None:
    for lang in _LANGS:
        path = _PKG / ("strings.json" if lang == "en" else f"translations/{lang}.json")
        ent = json.loads(path.read_text(encoding="utf-8"))["entity"]["binary_sensor"][WHF_RECOMMENDED_KEY]
        assert ent["name"], lang
        assert set(ent["state"]) == {"on", "off"} and all(ent["state"].values()), lang
        attrs = ent["state_attributes"]
        assert set(attrs) == {"reason", "detail", "fan_running"}, lang
        assert all(a["name"] for a in attrs.values()), lang
        assert set(attrs["reason"]["state"]) == set(REASONS), lang
        assert all(attrs["reason"]["state"].values()), lang
    english = json.loads((_PKG / "strings.json").read_text(encoding="utf-8"))
    assert english["entity"]["binary_sensor"][WHF_RECOMMENDED_KEY]["name"] == "Whole-house fan recommended"
    de = json.loads((_PKG / "translations/de.json").read_text(encoding="utf-8"))["entity"]["binary_sensor"]
    assert de[WHF_RECOMMENDED_KEY]["name"] != "Whole-house fan recommended"


def test_icon() -> None:
    icons = json.loads((_PKG / "icons.json").read_text(encoding="utf-8"))["entity"]["binary_sensor"]
    assert icons[WHF_RECOMMENDED_KEY] == {"default": "mdi:fan-off", "state": {"on": "mdi:fan"}}
