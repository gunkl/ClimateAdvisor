"""Issue #1867: the optional "Outdoor air not suitable" entity (``outdoor_air_block_entity``).

Occupant view: the person makes an on/off entity (a template binary sensor on their AQI or pollen sensor, or a helper
they flip on a smoky day) and picks it in Configure. While it is on Climate Advisor does not tell them to open the
windows (the window advice says the outdoor air isn't suitable), does not start window cooling, the whole-house fan or
the blower for outdoor air, and stops a fan or window-cooling session it started itself. A fan the person turned on is
never touched. Unset, off, unavailable or unknown is today's behaviour.

Against the 1.0.27 package the module does not import; the behaviour tests also fail with the predicate forced off,
the occupant guard, the reconcile leave-alone or the "isn't cooler yet" rewording removed.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.climate_advisor.automation import NAT_VENT_START_WINDOW_OPEN
from custom_components.climate_advisor.const import (
    CONF_FAN_MIN_RUNTIME_PER_HOUR,
    CONF_FAN_MODE,
    CONF_OUTDOOR_AIR_BLOCK_ENTITY,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
)
from custom_components.climate_advisor.economizer_lifecycle import EconomizerLifecycleState
from custom_components.climate_advisor.engine_inputs import StaticEngineInputs
from custom_components.climate_advisor.nat_vent_gate import (
    FORECAST_PEAK_ABOVE_THRESHOLD,
    OUTDOOR_AIR,
    NatVentStartVetoInputs,
    decide_nat_vent_start_veto,
)
from custom_components.climate_advisor.nat_vent_lifecycle import NatVentLifecycleState
from custom_components.climate_advisor.natural_ventilation import NAT_VENT_START_PREDICTION
from tests.test_fan_control import _PATCH_CALL_LATER, _make_automation_engine

AIR = "binary_sensor.outdoor_air_poor"


def _veto_inputs(**kw: Any) -> NatVentStartVetoInputs:
    base: dict[str, Any] = dict(
        outdoor=70.0,
        indoor=76.0,
        comfort_heat=68.0,
        comfort_cool=76.0,
        nat_vent_delta=3.0,
        forecast_peak_2h=None,
    )
    base.update(kw)
    return NatVentStartVetoInputs(**base)


def _engine(fan_mode: str = FAN_MODE_WHOLE_HOUSE, *, air: str | None = "on", configured: bool = True, **cfg: Any):
    """An engine whose "Outdoor air not suitable" entity reads ``air`` (None: the entity does not exist)."""
    config: dict[str, Any] = {
        CONF_FAN_MODE: fan_mode,
        "fan_entity": "fan.whf",
        "comfort_heat": 68,
        "comfort_cool": 76,
        "natural_vent_delta": 3.0,
    }
    if configured:
        config[CONF_OUTDOOR_AIR_BLOCK_ENTITY] = AIR
    config.update(cfg)
    engine = _make_automation_engine(config)
    engine._inputs = StaticEngineInputs(indoor_f=76.0, outdoor_f=70.0)
    default_get = engine.hass.states.get.return_value

    def _get(entity_id: str) -> Any:
        if entity_id == AIR:
            return None if air is None else MagicMock(state=air)
        return default_get

    engine.hass.states.get.side_effect = _get
    return engine


# ── the pure start veto ───────────────────────────────────────────────────────────────────────────────────────────


class TestStartVeto:
    def test_blocked_vetoes(self):
        veto = decide_nat_vent_start_veto(_veto_inputs(outdoor_air_blocked=True))
        assert veto is not None and veto.reason == OUTDOOR_AIR

    def test_default_is_todays_behaviour(self):
        assert decide_nat_vent_start_veto(_veto_inputs()) is None

    def test_the_users_block_comes_first(self):
        veto = decide_nat_vent_start_veto(_veto_inputs(forecast_peak_2h=95.0, outdoor_air_blocked=True))
        assert veto is not None and veto.reason == OUTDOOR_AIR
        veto = decide_nat_vent_start_veto(_veto_inputs(forecast_peak_2h=95.0))
        assert veto is not None and veto.reason == FORECAST_PEAK_ABOVE_THRESHOLD


# ── the engine's one read ─────────────────────────────────────────────────────────────────────────────────────────


class TestPredicate:
    @pytest.mark.parametrize(
        ("air", "configured", "blocked"),
        [
            ("on", True, True),
            ("off", True, False),
            ("unavailable", True, False),  # owner decision: unreadable never blocks
            ("unknown", True, False),
            (None, True, False),  # the entity was removed
            ("on", False, False),  # setting not used
        ],
    )
    def test_only_on_blocks(self, air, configured, blocked):
        engine = _engine(air=air, configured=configured)
        assert engine.fan_limits.outdoor_air_blocked() is blocked
        assert (engine.fan_limits.outdoor_air_status() is not None) is blocked


# ── fan starts ────────────────────────────────────────────────────────────────────────────────────────────────────


class TestStartChain:
    @pytest.mark.parametrize("fan_mode", [FAN_MODE_WHOLE_HOUSE, FAN_MODE_HVAC])
    def test_window_open_start_refused_while_on(self, fan_mode):
        engine = _engine(fan_mode, air="on")
        result = engine.natural_vent.nat_vent_start_decision(NAT_VENT_START_WINDOW_OPEN, indoor=76.0, outdoor=70.0)
        assert result.to_state == NatVentLifecycleState.INACTIVE
        assert result.veto is not None and result.veto.reason == OUTDOOR_AIR

    @pytest.mark.parametrize(("air", "configured"), [("off", True), ("unavailable", True), ("on", False)])
    def test_window_open_starts_when_not_blocking(self, air, configured):
        engine = _engine(air=air, configured=configured)
        result = engine.natural_vent.nat_vent_start_decision(NAT_VENT_START_WINDOW_OPEN, indoor=76.0, outdoor=70.0)
        assert result.to_state == NatVentLifecycleState.ACTIVE_FULL_GATE

    def test_soft_start_refused_too(self):
        from custom_components.climate_advisor import nat_vent_fsm

        engine = _engine(air="on")
        with (
            patch.object(nat_vent_fsm, "decide_nat_vent_gate", return_value=False),
            patch.object(nat_vent_fsm, "decide_nat_vent_soft_start_gate", return_value=True),
        ):
            result = engine.natural_vent.nat_vent_start_decision(NAT_VENT_START_WINDOW_OPEN, indoor=76.0, outdoor=70.0)
        assert result.to_state == NatVentLifecycleState.INACTIVE and result.veto.reason == OUTDOOR_AIR
        assert result.vetoed_state == NatVentLifecycleState.ACTIVE_SOFT_START

    def test_prediction_profile_does_not_ask(self):
        """The Next Automation scan is skipped by the coordinator while the entity is on (see the session tests)."""
        engine = _engine(air="on")
        at = datetime.now(UTC) + timedelta(hours=1)
        result = engine.natural_vent.nat_vent_start_decision(
            NAT_VENT_START_PREDICTION, indoor=76.0, outdoor=70.0, at=at
        )
        assert result.to_state == NatVentLifecycleState.ACTIVE_FULL_GATE

    def test_refusal_logged_once_per_spell(self, caplog):
        engine = _engine(air="on")
        caplog.set_level("INFO")
        assert engine.fan_limits.outdoor_air_blocks_fan_start(starter="economizer") is True
        assert engine.fan_limits.outdoor_air_blocks_fan_start(starter="economizer") is True
        lines = [r.getMessage() for r in caplog.records if "outdoor air not suitable" in r.getMessage()]
        assert len([x for x in lines if x.startswith("Fan start skipped")]) == 1
        engine.fan_limits.note_outdoor_air_clear()
        assert engine.fan_limits.outdoor_air_blocks_fan_start(starter="min_runtime") is True
        lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Fan start skipped: outdoor")]
        assert len(lines) == 2


class TestMinRuntimeCycle:
    def test_whole_house_fan_cycle_waits(self):
        engine = _engine(FAN_MODE_WHOLE_HOUSE, air="on", **{CONF_FAN_MIN_RUNTIME_PER_HOUR: 10})
        engine.whf_safety.start_blocked_by_sealed_house = lambda: False  # a window is open
        with patch(_PATCH_CALL_LATER, return_value=MagicMock()) as later:
            asyncio.run(engine.fan_owner._cycle_on())
        engine.hass.services.async_call.assert_not_called()
        assert engine.fan_owner.min_runtime_active is False
        assert [c.args[1] for c in later.call_args_list] == [300]

    def test_whole_house_fan_cycle_runs_when_unavailable(self):
        engine = _engine(FAN_MODE_WHOLE_HOUSE, air="unavailable", **{CONF_FAN_MIN_RUNTIME_PER_HOUR: 10})
        engine.whf_safety.start_blocked_by_sealed_house = lambda: False
        with patch(_PATCH_CALL_LATER, return_value=MagicMock()):
            asyncio.run(engine.fan_owner._cycle_on())
        engine.hass.services.async_call.assert_called()
        assert engine.fan_owner.min_runtime_active is True

    def test_blower_cycle_recirculates_and_is_unaffected(self):
        engine = _engine(FAN_MODE_HVAC, air="on", **{CONF_FAN_MIN_RUNTIME_PER_HOUR: 10})
        with patch(_PATCH_CALL_LATER, return_value=MagicMock()):
            asyncio.run(engine.fan_owner._cycle_on())
        engine.hass.services.async_call.assert_called()
        assert engine.fan_owner.min_runtime_active is True


class TestEconomizer:
    """The window-cooling economizer: no start while on (with or without a fan), a running session is ended."""

    @staticmethod
    def _start_to(state: EconomizerLifecycleState):
        from custom_components.climate_advisor import economizer_fsm

        result = MagicMock(to_state=state, changed=True, deferred=False, direction_ok=True)
        return patch.object(economizer_fsm, "transition", return_value=result)

    @pytest.mark.parametrize("fan_mode", [FAN_MODE_WHOLE_HOUSE, FAN_MODE_DISABLED])
    def test_no_start_while_on(self, fan_mode):
        engine = _engine(fan_mode, air="on")
        engine.fan_owner.activate = AsyncMock()
        with self._start_to(EconomizerLifecycleState.MAINTAIN):
            active = asyncio.run(engine.window_cooling.check(70.0, 76.0, True, 18))
        assert active is False
        engine.fan_owner.activate.assert_not_called()
        assert engine.window_cooling.session_active is False

    def test_starts_when_off(self):
        engine = _engine(air="off")
        engine.fan_owner.activate = AsyncMock(return_value=MagicMock())
        engine.window_cooling._apply_economizer_fsm_state_after_activation = MagicMock(return_value=True)
        with self._start_to(EconomizerLifecycleState.MAINTAIN):
            asyncio.run(engine.window_cooling.check(70.0, 76.0, True, 18))
        engine.fan_owner.activate.assert_called_once()

    def test_running_session_is_ended_on_the_next_tick(self):
        engine = _engine(air="on")
        engine.window_cooling._apply_economizer_fsm_state(EconomizerLifecycleState.MAINTAIN)
        assert engine.window_cooling.session_active is True
        engine.window_cooling.end = AsyncMock()
        with self._start_to(EconomizerLifecycleState.MAINTAIN):
            assert asyncio.run(engine.window_cooling.check(70.0, 76.0, True, 18)) is False
        engine.window_cooling.end.assert_awaited_once()
        assert engine.window_cooling.end.await_args.kwargs["reason"] == "outdoor air not suitable: ventilation stopped"


class TestStopForOutdoorAir:
    """``stop_fan_for_outdoor_air``: Climate Advisor's own session is ended, an occupant's fan never."""

    def _stoppable(self, fan_mode: str = FAN_MODE_WHOLE_HOUSE):
        engine = _engine(fan_mode, air="on")
        engine.natural_vent.exit_nat_vent = AsyncMock()
        engine.window_cooling.end = AsyncMock()
        engine.fan_owner.deactivate = AsyncMock()
        return engine

    def test_nat_vent_session_is_ended(self):
        engine = self._stoppable()
        engine.natural_vent.active = True
        assert asyncio.run(engine.fan_limits.stop_fan_for_outdoor_air()) is True
        engine.natural_vent.exit_nat_vent.assert_awaited_once()
        assert (
            engine.natural_vent.exit_nat_vent.await_args.kwargs["reason"]
            == "outdoor air not suitable: ventilation stopped"
        )

    def test_economizer_session_is_ended(self):
        engine = self._stoppable(FAN_MODE_DISABLED)
        engine.window_cooling._apply_economizer_fsm_state(EconomizerLifecycleState.COOL_DOWN)
        assert asyncio.run(engine.fan_limits.stop_fan_for_outdoor_air()) is True
        engine.window_cooling.end.assert_awaited_once()

    def test_whole_house_fan_cycle_is_stopped(self):
        engine = self._stoppable()
        engine.fan_owner.active = True
        engine.fan_owner.min_runtime_active = True
        assert asyncio.run(engine.fan_limits.stop_fan_for_outdoor_air()) is True
        engine.fan_owner.deactivate.assert_awaited_once()

    def test_blower_cycle_is_left_alone(self):
        engine = self._stoppable(FAN_MODE_HVAC)
        engine.fan_owner.active = True
        engine.fan_owner.min_runtime_active = True
        assert asyncio.run(engine.fan_limits.stop_fan_for_outdoor_air()) is False
        engine.fan_owner.deactivate.assert_not_called()

    @pytest.mark.parametrize("fan_mode", [FAN_MODE_WHOLE_HOUSE, FAN_MODE_HVAC])
    def test_occupants_fan_is_never_touched(self, fan_mode):
        engine = self._stoppable(fan_mode)
        engine.fan_owner.override_active = True  # the occupant took the fan over (even mid-session): theirs now
        engine.fan_owner.active = True
        engine.natural_vent.active = True
        engine.fan_owner.min_runtime_active = True
        assert asyncio.run(engine.fan_limits.stop_fan_for_outdoor_air()) is False
        engine.natural_vent.exit_nat_vent.assert_not_called()
        engine.fan_owner.deactivate.assert_not_called()
        engine.hass.services.async_call.assert_not_called()

    def test_nothing_running(self):
        engine = self._stoppable()
        assert asyncio.run(engine.fan_limits.stop_fan_for_outdoor_air()) is False


# ── surfaces ──────────────────────────────────────────────────────────────────────────────────────────────────────


class TestStatusLine:
    def test_line_while_on(self):
        from custom_components.climate_advisor.api import outdoor_air_view

        view = outdoor_air_view(_engine(air="on"))
        assert view is not None and view["fan"] is True
        assert view["text_msg"]["key"] == "status.outdoor_air.blocking"
        assert view["text"].startswith("Fan not started, no open-window advice:")
        fanless = outdoor_air_view(_engine(FAN_MODE_DISABLED, air="on"), "de")
        assert fanless["fan"] is False and fanless["text"].startswith("Kein Rat zum Fensteröffnen")

    @pytest.mark.parametrize("air", ["off", "unavailable", None])
    def test_no_line_otherwise(self, air):
        from custom_components.climate_advisor.api import outdoor_air_view

        assert outdoor_air_view(_engine(air=air)) is None

    def test_no_line_when_the_engine_cannot_say(self):
        from custom_components.climate_advisor.api import outdoor_air_view

        class NoGetter:
            pass

        class Raises:
            def outdoor_air_status(self):
                raise RuntimeError("boom")

        class NotADict:
            def outdoor_air_status(self):
                return "on"

        assert outdoor_air_view(SimpleNamespace(fan_limits=NoGetter())) is None
        assert outdoor_air_view(SimpleNamespace(fan_limits=Raises())) is None
        assert outdoor_air_view(SimpleNamespace(fan_limits=NotADict())) is None


class TestEntityHealth:
    def test_unreadable_entity_is_reported_and_fails_open(self):
        from custom_components.climate_advisor.entity_health import (
            entity_health_consequence,
            run_entity_health_sweep,
        )

        hass = MagicMock()
        hass.services.has_service.return_value = True
        states = {AIR: MagicMock(state="unavailable")}
        hass.states.get.side_effect = lambda e: states.get(e, MagicMock(state="ok"))
        issues = [
            i
            for i in run_entity_health_sweep(hass, {CONF_OUTDOOR_AIR_BLOCK_ENTITY: AIR})
            if i.config_key == CONF_OUTDOOR_AIR_BLOCK_ENTITY
        ]
        assert len(issues) == 1 and issues[0].status == "unavailable" and issues[0].criticality == "optional"
        assert "treats the outdoor air as suitable" in entity_health_consequence(issues[0])
        # unset: never flagged
        assert not [i for i in run_entity_health_sweep(hass, {}) if i.config_key == CONF_OUTDOOR_AIR_BLOCK_ENTITY]


def _live(**kw: Any):
    from custom_components.climate_advisor.timeline_surfaces import CardLive

    base: dict[str, Any] = dict(
        unit="fahrenheit",
        indoor=76.0,
        outdoor=70.0,
        windows_open=False,
        direction_ok=True,
        heat_side_veto=False,
        armed_heat=68.0,
        armed_cool=76.0,
    )
    base.update(kw)
    return CardLive(**base)


class TestTimelineSurfaces:
    def test_open_step_held_and_close_card(self):
        from custom_components.climate_advisor.timeline_surfaces import _open_ok

        assert _open_ok("windows_open.cooling", _live()) is True
        assert _open_ok("windows_open.cooling", _live(outdoor_air_blocked=True)) is False

    def test_windows_recommended_reason(self):
        """In a planned window period the answer is off with ``outdoor_air``, windows shut or open."""
        from custom_components.climate_advisor.operation_timeline import StepKind, build_timeline
        from custom_components.climate_advisor.timeline_surfaces import windows_recommendation
        from tests.test_windows_recommended_1749 import _DAY
        from tests.test_windows_recommended_1749 import _live as live_1749
        from tests.timeline_fixtures import make_snapshot

        snap = make_snapshot("mild", now=_DAY.replace(hour=5, minute=15))
        tl = build_timeline(snap)
        opened = next(s.ts for s in tl.steps if s.kind == StepKind.WINDOWS_OPEN)
        inside = opened + timedelta(minutes=10)
        assert windows_recommendation(tl, inside, live_1749(snap, inside)).on is True
        for windows_open in (False, True):
            live = replace(live_1749(snap, inside, windows_open=windows_open), outdoor_air_blocked=True)
            reco = windows_recommendation(tl, inside, live)
            assert reco.on is False and reco.reason == "outdoor_air", windows_open
        far = replace(live_1749(snap, opened), outdoor_air_blocked=True)
        assert windows_recommendation(tl, opened - timedelta(hours=3), far).reason == "outdoor_air"

    def test_night_strategy_withholds_window_options(self):
        from custom_components.climate_advisor import night_strategy as ns
        from tests.test_night_strategy import warm_night

        strategy = ns.plan_night(warm_night())
        assert any(ns._SPECS[o.key].windows for o in strategy.options if o.key in ns._SPECS)
        withheld = ns.withhold_outdoor_air(strategy, None, outdoor_air_blocked=True)
        assert not any(ns._SPECS[o.key].windows for o in withheld.options if o.key in ns._SPECS)
        assert all(
            h.get("outdoor_air") for h in withheld.hidden if h.get("reasons") == ["outdoor air marked not suitable"]
        )
        assert ns.withhold_outdoor_air(strategy, None) is strategy  # not blocking: unchanged


class TestBriefing:
    def test_windows_row_says_why(self, frozen_now):
        from tests.test_humid_window_advice_1692 import _briefing as humid_briefing

        frozen_now(datetime(2026, 7, 15, 6, 0, tzinfo=UTC))
        from custom_components.climate_advisor import briefing

        real = briefing.generate_briefing_msg
        with patch.object(briefing, "generate_briefing_msg", lambda *a, **k: real(*a, outdoor_air_blocked=True, **k)):
            text = humid_briefing(None)
        assert "Windows: Closed for now — the outdoor air isn't suitable; I'll update the plan when it clears" in text
        assert "the outdoor air isn't suitable" not in humid_briefing(None)


# ── the real coordinator + engine (simulation harness) ────────────────────────────────────────────────────────────

WINDOW = "binary_sensor.living_room_window"
DAY = "2026-07-15"
COOL_EVENING = {"indoor_f": 76.0, "outdoor_f": 66.0, "humidity": 45.0, "outdoor_humidity": 40.0}


def _t(hhmm: str) -> str:
    return f"{DAY}T{hhmm}:00"


def _at(hhmm: str) -> datetime:
    return datetime.fromisoformat(_t(hhmm)).replace(tzinfo=UTC)


def _session(*, configured: bool = True, air: str = "off", **over: Any):
    from tools.sim_harness.run_production import FakeHassSession

    config: dict[str, Any] = {
        "comfort_heat": 68,
        "comfort_cool": 74,
        "setback_heat": 60,
        "setback_cool": 80,
        "sleep_time": "22:30",
        "wake_time": "06:30",
        "initial_thermostat_mode": "cool",
        "outdoor_temp_source": "sensor",
        "outdoor_temp_entity": "sensor.outdoor_temp",
        "door_window_sensors": [WINDOW],
        "fan_mode": FAN_MODE_WHOLE_HOUSE,
        "fan_entity": "fan.whf",
        **over,
    }
    if configured:
        config[CONF_OUTDOOR_AIR_BLOCK_ENTITY] = AIR
    scenario = {
        "name": "outdoor_air_block_1867",
        "use_coordinator": True,
        "skip_startup_coalesce": True,
        "config": config,
        "events": [{"time": _t("17:00"), "type": "temp_update", **COOL_EVENING}],
    }
    session = FakeHassSession(scenario, use_coordinator=True)
    session.fake_hass.states.async_set(AIR, air, {})
    session.feed(scenario["events"][0])
    return session


def _go(session, hhmm: str, event: dict, settle_s: int = 30) -> None:
    session.advance_to(_at(hhmm))
    session.feed({"time": _t(hhmm), **event})
    session.advance_to(_at(hhmm) + timedelta(seconds=settle_s))


def _window_evening(session) -> None:
    """A warm day with an evening window period (17:00-22:00) and the window opened at 17:10: Climate Advisor's
    whole-house fan session starts (the house is warmer than outside)."""
    _go(
        session,
        "17:05",
        {
            "type": "classification",
            "day_type": "warm",
            "hvac_mode": "off",
            "windows_recommended": True,
            "window_open_time": "17:00",
            "window_close_time": "22:00",
        },
    )
    _go(session, "17:06", {"type": "temp_update", **COOL_EVENING})
    _go(session, "17:10", {"type": "sensor_open", "entity": WINDOW})


def _air(session, hhmm: str, state: str) -> None:
    _go(session, hhmm, {"type": "external_entity_state_change", "entity": AIR, "state": state})


def _fan_offs(session) -> list[dict]:
    return [a for a in session.fake_hass.action_log if a.get("domain") == "fan" and a.get("service") == "turn_off"]


def _card(session, *, open_: bool) -> Any:
    c = session.coordinator
    return c.status.next_action(
        c._current_classification,
        indoor_temp=c.readings.indoor_temp(),
        outdoor_temp=c._last_outdoor_temp,
        windows_physically_open=open_,
        ae=c.automation_engine,
    )


class TestSessions:
    def test_turning_on_stops_climate_advisors_fan_and_says_close(self):
        from custom_components.climate_advisor.timeline_surfaces import advises_opening

        with _session() as session:
            _window_evening(session)
            ae, c = session.engine, session.coordinator
            assert ae.natural_vent.active is True  # control: CA's own fan session runs
            offs_before = len(_fan_offs(session))

            _air(session, "17:20", "on")
            assert ae.natural_vent.active is False
            assert len(_fan_offs(session)) > offs_before
            assert c._current_classification.windows_recommended is False
            card = _card(session, open_=True)
            assert card.code == "close_windows_outdoor_air"
            assert str(card).startswith("Close the windows")
            closed = _card(session, open_=False)
            assert closed.code == "keep_closed_outdoor_air" and not advises_opening(closed)

            # it stays off on the following ticks (the window is still open)
            session.advance_to(_at("17:50"))
            assert ae.natural_vent.active is False and not ae.fan_owner.active

    def test_no_start_while_on(self):
        with _session(air="on") as session:
            _window_evening(session)
            assert session.engine.natural_vent.active is False
            assert not [
                a for a in session.fake_hass.action_log if a.get("domain") == "fan" and a.get("service") == "turn_on"
            ]
            assert session.coordinator._current_classification.windows_recommended is False

    def test_hand_started_fan_is_never_touched(self):
        """The window is open (the entity on, so Climate Advisor does not start its own fan) and the occupant turns
        the whole-house fan on by hand; the entity then goes off and on again: their fan keeps running, also after
        the manual grace runs out (the reconcile neither adopts it nor turns it off as unwarranted)."""
        with _session(air="on", fan_state_feedback=True) as session:
            _go(session, "17:05", {"type": "external_fan_state_change", "entity": "fan.whf", "state": "off"})
            _go(session, "17:10", {"type": "sensor_open", "entity": WINDOW})
            assert session.engine.natural_vent.active is False
            _go(session, "17:15", {"type": "external_fan_state_change", "entity": "fan.whf", "state": "on"})
            ae = session.engine
            assert ae.fan_owner.override_active is True  # the occupant's fan
            offs_before = len(_fan_offs(session))
            _air(session, "17:18", "off")
            _air(session, "17:20", "on")
            session.advance_to(_at("17:45"))
            assert len(_fan_offs(session)) == offs_before
            assert session.fake_hass.states.get("fan.whf").state == "on"
            # the 15-minute grace has run out by now: the reconcile that follows leaves their fan alone too
            assert ae.natural_vent.active is False and ae.fan_owner.active is False

    @pytest.mark.parametrize(("configured", "state"), [(False, "on"), (True, "unavailable"), (True, "unknown")])
    def test_unset_or_unreadable_is_todays_behaviour(self, configured, state):
        with _session(configured=configured) as session:
            _window_evening(session)
            assert session.engine.natural_vent.active is True
            _air(session, "17:20", state)
            session.advance_to(_at("17:40"))
            assert session.engine.natural_vent.active is True
            assert session.coordinator._current_classification.windows_recommended is True

    def test_turning_off_lets_the_plan_back(self):
        with _session(air="on") as session:
            _go(
                session,
                "17:05",
                {
                    "type": "classification",
                    "day_type": "warm",
                    "hvac_mode": "off",
                    "windows_recommended": True,
                    "window_open_time": "19:00",
                    "window_close_time": "22:00",
                },
            )
            _go(session, "17:06", {"type": "temp_update", **COOL_EVENING})
            assert _card(session, open_=False).code == "keep_closed_outdoor_air"
            assert session.coordinator._current_classification.windows_recommended is False
            _air(session, "17:20", "off")
            # the next classification cycle's window advice survives the gate again (as after a humid spell)
            _go(
                session,
                "17:25",
                {
                    "type": "classification",
                    "day_type": "warm",
                    "hvac_mode": "off",
                    "windows_recommended": True,
                    "window_open_time": "19:00",
                    "window_close_time": "22:00",
                },
            )
            _go(session, "17:26", {"type": "temp_update", **COOL_EVENING})
            assert session.coordinator._current_classification.windows_recommended is True
            card = _card(session, open_=False)
            assert card.code != "keep_closed_outdoor_air" and "outdoor air" not in str(card)


# ── the zone part when something it reads fails ───────────────────────────────────────────────────────────────────


class TestTheStepNeverBreaksTheZone:
    def test_an_unreadable_entity_does_not_block(self):
        with _session(air="on") as session:
            session.engine.fan_limits.outdoor_air_blocked = MagicMock(side_effect=RuntimeError("boom"))
            assert session.coordinator.outdoor_air.blocked() is False

    def test_the_stop_waits_while_the_zone_settles_after_a_restart(self):
        with _session(air="on") as session:
            session.engine.fan_limits.stop_fan_for_outdoor_air = AsyncMock(return_value=False)
            session.coordinator._startup_coalesce_active = True
            asyncio.run(session.coordinator.outdoor_air.async_update("tick"))
            session.engine.fan_limits.stop_fan_for_outdoor_air.assert_not_called()

    def test_a_failing_stop_is_logged_and_not_raised(self, caplog):
        with _session(air="on") as session:
            session.engine.fan_limits.stop_fan_for_outdoor_air = AsyncMock(side_effect=RuntimeError("boom"))
            asyncio.run(session.coordinator.outdoor_air.async_update("tick"))
            assert "Outdoor-air step failed (trigger=tick)" in caplog.text
