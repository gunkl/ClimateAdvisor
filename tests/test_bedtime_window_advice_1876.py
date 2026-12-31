"""Issue #1876: bedtime window advice (advice only; Climate Advisor cannot close windows).

Occupant view: on a cool autumn evening with the windows open, Climate Advisor projects the bedroom (the sleep-window
comfort sensor) to wake time with the learned open-window rate and the forecast overnight low. If it would pass the
sleep floor before morning, the open-window advice is withdrawn and the occupant is told once that night: "Close the
windows before bed - the bedroom would drop to about X by morning". Not on a warm night, not while cooling is still
needed, not while away.

Each test fails if the behaviour it names is deleted.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.climate_advisor.bedtime_window_advice import (
    ADVICE_CLOSE,
    ADVICE_COOLING_NEEDED,
    ADVICE_NO_DATA,
    ADVICE_STAYS_ABOVE,
    BedtimeWindowInputs,
    decide_bedtime_window_advice,
    projected_temp,
)
from custom_components.climate_advisor.const import DEFAULT_OPEN_WINDOW_RATE_PER_H
from custom_components.climate_advisor.nat_vent_gate import (
    VENT_MODE_WINDOW,
    VENT_RATE_SOURCE_DEFAULT,
    VENT_RATE_SOURCE_WINDOW,
    hours_to_threshold,
    resolve_vent_rate,
)
from custom_components.climate_advisor.natural_ventilation import NaturalVentilation
from tools.sim_harness.run_production import FakeHassSession

# ── the pure projection ──────────────────────────────────────────────────────────────────────────────────────────


def _inputs(**over: Any) -> BedtimeWindowInputs:
    base: dict[str, Any] = {
        "bedroom_f": 67.0,
        "overnight_low_f": 48.0,
        "hours_to_wake": 9.0,
        "sleep_floor_f": 66.0,
        "rate": resolve_vent_rate(None, mode=VENT_MODE_WINDOW),
        "cooling_needed": False,
    }
    base.update(over)
    return BedtimeWindowInputs(**base)


class TestProjection:
    def test_cold_night_crosses_the_floor_before_wake(self):
        a = decide_bedtime_window_advice(_inputs())
        assert a.outcome == ADVICE_CLOSE and a.close_before_bed
        assert a.projected_wake_f == pytest.approx(48.0 + 19.0 * math.exp(-0.025 * 9.0))
        assert a.hours_to_floor == pytest.approx(
            hours_to_threshold(indoor=67.0, outdoor=48.0, threshold=66.0, rate_per_h=0.025)
        )

    def test_warm_night_stays_above_the_floor(self):
        a = decide_bedtime_window_advice(_inputs(bedroom_f=70.5, overnight_low_f=62.0))
        assert a.outcome == ADVICE_STAYS_ABOVE and not a.close_before_bed
        assert a.projected_wake_f > 66.0

    def test_low_at_or_above_the_floor_never_crosses(self):
        a = decide_bedtime_window_advice(_inputs(overnight_low_f=66.5))
        assert a.outcome == ADVICE_STAYS_ABOVE and a.hours_to_floor == math.inf

    def test_cooling_still_needed_withholds_the_advice(self):
        a = decide_bedtime_window_advice(_inputs(cooling_needed=True))
        assert a.outcome == ADVICE_COOLING_NEEDED and not a.close_before_bed

    @pytest.mark.parametrize("over", [{"bedroom_f": None}, {"overnight_low_f": None}, {"hours_to_wake": 0.0}])
    def test_missing_data_says_nothing(self, over):
        assert decide_bedtime_window_advice(_inputs(**over)).outcome == ADVICE_NO_DATA

    def test_bedroom_already_at_the_floor_is_told_to_close(self):
        assert decide_bedtime_window_advice(_inputs(bedroom_f=65.8)).close_before_bed

    def test_projection_is_the_forward_form_of_the_time_to_floor_helper(self):
        h = hours_to_threshold(indoor=67.0, outdoor=48.0, threshold=66.0, rate_per_h=0.025)
        assert projected_temp(indoor=67.0, outdoor=48.0, rate_per_h=0.025, hours=h) == pytest.approx(66.0)


class TestRate:
    def test_learned_window_rate_is_used(self):
        r = resolve_vent_rate({"k_vent_window": -0.023, "k_vent_fan": -0.103}, mode=VENT_MODE_WINDOW)
        assert r.per_h == pytest.approx(0.023) and r.source == VENT_RATE_SOURCE_WINDOW

    def test_fan_rate_never_stands_in_for_open_windows(self):
        r = resolve_vent_rate({"k_vent_fan": -0.103}, mode=VENT_MODE_WINDOW)
        assert r.per_h == DEFAULT_OPEN_WINDOW_RATE_PER_H and r.source == VENT_RATE_SOURCE_DEFAULT

    def test_a_faster_learned_rate_advises_sooner(self):
        slow = decide_bedtime_window_advice(_inputs(bedroom_f=69.0, overnight_low_f=58.0))
        fast = decide_bedtime_window_advice(
            _inputs(
                bedroom_f=69.0,
                overnight_low_f=58.0,
                rate=resolve_vent_rate({"k_vent_window": -0.08}, mode=VENT_MODE_WINDOW),
            )
        )
        assert not slow.close_before_bed and fast.close_before_bed


# ── the coordinator: surfaces, the notice, once per night (FakeHassSession = real coordinator + engine) ──────────

WINDOW = "binary_sensor.bedroom_window"


def _t(day: str, hhmm: str) -> str:
    return f"{day}T{hhmm}:00"


def _at(day: str, hhmm: str) -> datetime:
    return datetime.fromisoformat(_t(day, hhmm)).replace(tzinfo=UTC)


def _hourly(day: str, temps: list[float]) -> list[dict]:
    t0 = _at(day, "19:00")
    return [{"datetime": (t0 + timedelta(hours=i)).isoformat(), "temperature": v} for i, v in enumerate(temps)]


def _session(
    day: str, *, indoor: float, low: float, temps: list[float] | None = None, **config: Any
) -> FakeHassSession:
    temps = temps or [max(low, t) for t in (58, 56, 55, 54, 53, 52, 51, 50, 49)] + [low, low, low, low, low + 1]
    scenario = {
        "name": "bedtime_window_advice_1876",
        "use_coordinator": True,
        "skip_startup_coalesce": True,
        "hourly_forecast": _hourly(day, temps),
        "config": {
            "comfort_heat": 68,
            "comfort_cool": 74,
            "setback_heat": 60,
            "setback_cool": 80,
            "sleep_heat": 66,
            "sleep_time": "21:00",
            "wake_time": "06:30",
            "initial_thermostat_mode": "heat",
            "outdoor_temp_source": "sensor",
            "outdoor_temp_entity": "sensor.outdoor_temp",
            "door_window_sensors": [WINDOW],
            **config,
        },
        "events": [{"time": _t(day, "19:00"), "type": "temp_update", "indoor_f": indoor, "outdoor_f": 58.0}],
    }
    session = FakeHassSession(scenario, use_coordinator=True)
    session.feed(scenario["events"][0])
    _go(
        session,
        day,
        "19:01",
        {
            "type": "classification",
            "day_type": "mild",
            "hvac_mode": "heat",
            "today_high": 73,
            "today_low": 52,
            "tomorrow_low": low,
            "tomorrow_high": 70,
            "windows_recommended": True,
            "window_open_time": "17:00",
            "window_close_time": "23:00",
        },
    )
    return session


def _go(session: FakeHassSession, day: str, hhmm: str, event: dict, settle_s: int = 30) -> None:
    session.advance_to(_at(day, hhmm))
    session.feed({"time": _t(day, hhmm), **event})
    session.advance_to(_at(day, hhmm) + timedelta(seconds=settle_s))


def _notices(session: FakeHassSession) -> list[dict]:
    return [e for e in session.coordinator._event_log if e.get("type") == "bedtime_close_windows_advised"]


def _pushes(session: FakeHassSession) -> list[dict]:
    return [
        a
        for a in session.fake_hass.action_log
        if a.get("domain") == "notify" and "before bed" in str((a.get("data") or {}).get("message", ""))
    ]


DAY = "2026-10-24"


class TestCoordinator:
    def test_one_notice_per_night_with_the_window_open(self):
        with _session(DAY, indoor=67.0, low=48.0) as session:
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            session.advance_to(_at(DAY, "19:55"))
            assert _notices(session) == [], "not before the advice period (60 min before bed)"
            session.advance_to(_at(DAY, "20:10"))
            assert len(_notices(session)) == 1
            assert _pushes(session)[0]["data"]["message"] == (
                "Close the windows before bed — the house would drop to about 63°F by morning."
            )
            session.advance_to(_at(DAY, "23:30"))
            assert len(_notices(session)) == 1, "one per night"

    def test_open_window_advice_is_withdrawn(self):
        """69 F in a 68-74 band with cooler air outside: by the live readings alone the windows stay recommended."""
        with _session(DAY, indoor=69.0, low=48.0) as session:
            session.advance_to(_at(DAY, "20:10"))
            assert session.coordinator._current_classification.windows_recommended is False

    def test_card_with_the_window_open_says_close_before_bed(self):
        with _session(DAY, indoor=69.0, low=48.0) as session:
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            session.advance_to(_at(DAY, "20:10"))
            c = session.coordinator
            card = c.status.next_action(
                c._current_classification,
                indoor_temp=69.0,
                outdoor_temp=56.0,
                windows_physically_open=True,
                ae=c.automation_engine,
            )
            assert card.code == "close_windows_before_bed"
            assert str(card).startswith("Close the windows before bed")

    def test_warm_night_sends_nothing(self):
        with _session(DAY, indoor=70.5, low=62.0) as session:
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            session.advance_to(_at(DAY, "22:00"))
            assert _notices(session) == []

    def test_not_sent_while_away(self):
        with _session(DAY, indoor=67.0, low=48.0) as session:
            session.coordinator._occupancy_mode = "away"
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            session.advance_to(_at(DAY, "22:00"))
            assert _notices(session) == []

    def test_windows_closed_sends_nothing(self):
        with _session(DAY, indoor=67.0, low=48.0) as session:
            session.advance_to(_at(DAY, "22:00"))
            assert _notices(session) == []


# ── review follow-ups (A-F1, A-F3, A-F6, A-F8, owner decision: no session while the advice holds) ─────────────────

NEXT = "2026-10-25"


class TestOnlyBeforeBedAndOnlyWhenRelevant:
    def test_cold_morning_briefing_with_windows_shut_never_says_close_before_bed(self):
        """A-F1: the 06:00 briefing on a cold night, every window shut."""
        with _session(DAY, indoor=67.0, low=35.0) as session:
            session.advance_to(_at(NEXT, "06:00"))
            c = session.coordinator
            assert c.window_advice.bedtime_close_windows_f() is None
            full, _short = c.briefing.build_text(c._current_classification)
            assert "before bed" not in str(full)

    def test_inside_the_night_no_before_bed_text_even_with_a_window_open(self):
        with _session(DAY, indoor=67.0, low=48.0) as session:
            _go(session, DAY, "22:30", {"type": "sensor_open", "entity": WINDOW})
            session.advance_to(_at(DAY, "23:00"))
            c = session.coordinator
            assert c.window_advice.bedtime_close_windows_f() is None
            card = c.status.next_action(
                c._current_classification,
                indoor_temp=67.0,
                outdoor_temp=50.0,
                windows_physically_open=True,
                ae=c.automation_engine,
            )
            assert card.code != "close_windows_before_bed"
            assert _notices(session) == [], "no notice inside the sleep window"

    def test_in_the_night_an_invitation_to_open_becomes_keep_closed_tonight(self, monkeypatch):
        from types import SimpleNamespace

        from custom_components.climate_advisor import i18n, status_live
        from custom_components.climate_advisor.timeline_surfaces import ADVISES_OPENING_KEYS

        with _session(DAY, indoor=67.0, low=48.0) as session:
            session.advance_to(_at(DAY, "23:00"))
            key = "timeline.card.open_unknown"
            assert key in ADVISES_OPENING_KEYS
            monkeypatch.setattr(
                status_live, "window_card_text", lambda *_a, **_k: (i18n.Msg(key), SimpleNamespace(id="s"))
            )
            c = session.coordinator
            card = c.status.next_action(
                c._current_classification,
                indoor_temp=67.0,
                outdoor_temp=50.0,
                windows_physically_open=False,
                ae=c.automation_engine,
            )
            assert card.code == "keep_closed_tonight"
            assert str(card).startswith("Keep the windows closed tonight — with them open the house")

    def test_window_advice_comes_back_after_wake(self):
        with _session(DAY, indoor=69.0, low=48.0) as session:
            session.advance_to(_at(DAY, "20:10"))
            assert session.coordinator._current_classification.windows_recommended is False
            session.advance_to(_at(NEXT, "07:00"))
            assert session.coordinator.window_advice.bedtime_advice() is None, "the advice period ends at wake"
            _go(
                session,
                NEXT,
                "07:05",
                {
                    "type": "classification",
                    "day_type": "mild",
                    "hvac_mode": "heat",
                    "today_high": 73,
                    "today_low": 50,
                    "windows_recommended": True,
                    "window_open_time": "10:00",
                    "window_close_time": "18:00",
                },
            )
            session.coordinator.window_advice.apply_outdoor_gate()
            assert session.coordinator._current_classification.windows_recommended is True

    def test_notice_rearms_the_next_night(self):
        with _session(DAY, indoor=67.0, low=48.0) as session:
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            session.advance_to(_at(DAY, "20:10"))
            assert len(_notices(session)) == 1
            session.advance_to(_at(NEXT, "20:10"))
            assert len(_notices(session)) == 2, "a new wake date is a new night"


class TestNoWindowCoolingSessionWhileTheAdviceHolds:
    def test_bedtime_reactivation_is_refused_and_the_heat_stays_paused(self):
        """Owner decision 2026-12-10: no idle session beside a 'close the windows' push."""
        with _session(DAY, indoor=67.0, low=48.0, fan_mode="whole_house_fan") as session:
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            # the sleep window starts at 21:00: the paused re-activation is asked on these readings (without the
            # advice it starts an idle session here, 66.9 F being under the 68 F on-point)
            _go(session, DAY, "21:05", {"type": "temp_update", "indoor_f": 66.9, "outdoor_f": 55.0})
            _go(session, DAY, "21:35", {"type": "temp_update", "indoor_f": 66.9, "outdoor_f": 54.0})
            session.advance_to(_at(DAY, "21:40"))
            ae = session.engine
            assert ae.natural_vent.active is False, "no 'window cooling ready' while the advice says close"
            assert ae.fan_owner.active is False
            assert ae.is_paused_by_door is True
            assert not any(e.get("type") == "nat_vent_reactivated_while_paused" for e in session.coordinator._event_log)

    def test_control_without_the_advice_the_same_night_starts_idle(self):
        with _session(DAY, indoor=67.0, low=48.0, fan_mode="whole_house_fan") as session:
            session.engine._bedtime_advice_provider = lambda _now: False
            _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
            _go(session, DAY, "21:05", {"type": "temp_update", "indoor_f": 66.9, "outdoor_f": 55.0})
            session.advance_to(_at(DAY, "21:10"))
            assert session.engine.natural_vent.active is True and session.engine.fan_owner.active is False
            assert session.coordinator.fan.nat_vent_held_by() is None, "below the on-point: the cycling rule waits"


class TestRoomWording:
    def test_bedroom_with_a_sleep_sensor(self):
        with _session(DAY, indoor=67.0, low=48.0, sleep_indoor_temp_entity="sensor.bedroom_temp") as session:
            assert session.coordinator.window_advice.bedtime_room() == "bedroom"

    def test_house_without_one(self):
        with _session(DAY, indoor=67.0, low=48.0) as session:
            assert session.coordinator.window_advice.bedtime_room() == "house"


class _VentSession(SimpleNamespace):
    """A natural ventilation session as the notice gate sees it; the real method notes the advice."""

    note_close_windows_advised = NaturalVentilation.note_close_windows_advised


class TestOneCloseWindowsGate:
    def test_another_kind_within_the_hour_is_held_back(self):
        from types import SimpleNamespace

        from custom_components.climate_advisor.automation import (
            claim_close_windows_notice,
            close_windows_notice_refusal,
        )

        eng = SimpleNamespace(natural_vent=_VentSession(active=False, close_windows_advised=False))
        t0 = _at(DAY, "20:00")
        assert close_windows_notice_refusal(eng, "humid", t0) is None
        claim_close_windows_notice(eng, "humid", t0)
        assert close_windows_notice_refusal(eng, "bedtime", t0 + timedelta(minutes=20)) == "interval"
        assert close_windows_notice_refusal(eng, "bedtime", t0 + timedelta(minutes=61)) is None
        assert close_windows_notice_refusal(eng, "humid", t0 + timedelta(minutes=20)) is None, "same kind: own rule"

    def test_session_advised_by_any_kind_mutes_the_others(self):
        from types import SimpleNamespace

        from custom_components.climate_advisor.automation import (
            claim_close_windows_notice,
            close_windows_notice_refusal,
        )

        eng = SimpleNamespace(natural_vent=_VentSession(active=True, close_windows_advised=False))
        claim_close_windows_notice(eng, "bedtime", _at(DAY, "20:00"))
        assert eng.natural_vent.close_windows_advised is True
        assert close_windows_notice_refusal(eng, "blower", _at(DAY, "23:00")) == "session_advised"


class TestStatusNamesWhatHoldsTheFan:
    """A-F4: "fan starts at X" only when the cycling rule keeps the fan off; otherwise the block is named."""

    def _idle(self, session: FakeHassSession) -> None:
        session.engine._bedtime_advice_provider = lambda _now: False
        _go(session, DAY, "19:30", {"type": "sensor_open", "entity": WINDOW})
        _go(session, DAY, "21:05", {"type": "temp_update", "indoor_f": 66.9, "outdoor_f": 55.0})
        session.advance_to(_at(DAY, "21:10"))
        assert session.engine.natural_vent.active is True and session.engine.fan_owner.active is False

    @pytest.mark.parametrize(
        ("setup", "code"),
        [
            (lambda ae: setattr(ae, "_fireplace_lock", True), "fireplace"),
            (lambda ae: setattr(ae.fan_limits, "outdoor_air_blocked", lambda: True), "outdoor_air"),
            (lambda ae: None, "other"),
        ],
        ids=["fireplace", "outdoor_air", "other"],
    )
    def test_at_the_on_point_with_the_fan_off_the_block_is_named(self, setup, code):
        with _session(DAY, indoor=67.0, low=48.0, fan_mode="whole_house_fan") as session:
            self._idle(session)
            ae = session.engine
            ae._get_indoor_temp_f = lambda: 68.4
            setup(ae)
            assert session.coordinator.fan.nat_vent_held_by() == code


class TestTheGatesCoolingNeed:
    """Review A-F2/B-F1: the advice reads the start gate's ONE cooling-need predicate (same margin, band and facts)."""

    def test_a_forecast_high_at_the_cool_edge_withholds_the_advice(self):
        from custom_components.climate_advisor.bedtime_window_advice import ADVICE_COOLING_NEEDED

        warm_tomorrow = [58, 56, 55, 54, 53, 52, 51, 50, 49, 48, 48, 48, 48, 49, 55, 62, 68, 72, 74, 75, 74, 70, 65, 60]
        with _session(DAY, indoor=67.0, low=48.0, temps=warm_tomorrow) as session:
            session.advance_to(_at(DAY, "20:10"))
            advice = session.coordinator.window_advice.bedtime_advice()
            assert advice is not None and advice.outcome == ADVICE_COOLING_NEEDED

    def test_without_a_cool_edge_forecast_the_same_evening_is_advised(self):
        with _session(DAY, indoor=67.0, low=48.0) as session:
            session.advance_to(_at(DAY, "20:10"))
            advice = session.coordinator.window_advice.bedtime_advice()
            assert advice is not None and advice.close_before_bed


class TestEarlierSessionPushDoesNotMuteBedtime:
    """Review C5: a humid or blower push earlier in a long-running session must not cost tonight's bedtime push."""

    def test_an_afternoon_push_in_the_same_session_does_not_mute_the_bedtime_push(self):
        from types import SimpleNamespace

        from custom_components.climate_advisor.automation import (
            claim_close_windows_notice,
            close_windows_notice_refusal,
        )

        eng = SimpleNamespace(natural_vent=_VentSession(active=True, close_windows_advised=False))
        claim_close_windows_notice(eng, "humid", _at(DAY, "14:00"))
        assert eng.natural_vent.close_windows_advised is True
        assert close_windows_notice_refusal(eng, "blower", _at(DAY, "20:10")) == "session_advised"
        assert close_windows_notice_refusal(eng, "bedtime", _at(DAY, "20:10")) is None

    def test_a_push_of_another_kind_minutes_earlier_still_holds_it_back(self):
        from types import SimpleNamespace

        from custom_components.climate_advisor.automation import (
            claim_close_windows_notice,
            close_windows_notice_refusal,
        )

        eng = SimpleNamespace(natural_vent=_VentSession(active=True, close_windows_advised=False))
        claim_close_windows_notice(eng, "humid", _at(DAY, "19:50"))
        assert close_windows_notice_refusal(eng, "bedtime", _at(DAY, "20:10")) == "interval"
