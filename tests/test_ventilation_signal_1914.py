"""Outdoor-air ventilation recommended (Issue #1914, part C): when an ERV bypass or fresh-air damper would help.

Occupant view: a house with an ERV whose own automation runs the bypass wants one signal: "bringing outdoor air in now
saves heating or cooling", with when to start and stop and how much it saves. Climate Advisor judges it the way it
judges windows (the plan simulated with and without the outdoor air, on rates learned from this house), but for a
closed house the home's automation runs at any hour: the thermostat keeps holding its band, nobody has to be awake or
home, and the bypass's own learned rate stands in for the window rate. Until that rate is learned the signal is off
with "learning". The window advice is unchanged (its tests and the golden scenarios pass as before).
"""

from __future__ import annotations

import asyncio
import json
import types
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import binary_sensor as binary_sensor_platform
from custom_components.climate_advisor import operation_timeline as ot
from custom_components.climate_advisor.const import CONF_VENTILATION_OUTDOOR_AIR_ENTITY
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.timeline_surfaces import CardLive
from custom_components.climate_advisor.ventilation_signal import (
    VENTILATION_REASONS,
    VentilationRecommendation,
    ventilation_recommendation,
)
from tests.test_operation_timeline import _evening_cooling
from tests.timeline_fixtures import MODEL, TZ

_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"
_LANGS = (
    *("ar", "de", "en", "es", "fr", "hi", "it", "ja", "ko"),
    *("nl", "pl", "pt", "ru", "tr", "uk", "zh-Hans", "zh-Hant"),
)
_BYPASS = "switch.erv_bypass"
_KEY = "ventilation_recommended"


def _model(k_bypass: float | None = -0.5, obs: int = 80) -> dict:
    model = dict(MODEL, observation_count_vent_bypass=obs)
    if k_bypass is not None:
        model["k_vent_bypass"] = k_bypass
    return model


def _snap(k_bypass: float | None = -0.5, obs: int = 80, **kw):
    """5:30 PM on a warm day: the house above its ceiling, the evening air falling well below it."""
    return _evening_cooling(thermal_model=_model(k_bypass, obs), **kw)


def _live(indoor: float = 76.0, outdoor: float = 68.0, **kw) -> CardLive:
    base = dict(
        unit="fahrenheit",
        indoor=indoor,
        outdoor=outdoor,
        windows_open=False,
        direction_ok=True,
        heat_side_veto=outdoor < indoor,
        armed_heat=68.0,
        armed_cool=74.0,
    )
    base.update(kw)
    return CardLive(**base)


# ---------------------------------------------------------------------------
# The simulation
# ---------------------------------------------------------------------------


def test_recommends_outdoor_air_when_it_saves_cooling_time() -> None:
    plan = ot.evaluate_ventilation(_snap(), running=False)
    assert plan.ready and plan.grade == "medium"
    assert plan.periods, "an evening of much cooler air with a fast bypass saves AC time"
    first = plan.periods[0]
    assert first.kind == "free_cooling" and first.cool_saved_min >= ot.WINDOW_MIN_HVAC_SAVED_MIN
    assert first.heat_saved_min == 0
    assert plan.spans() == sorted(plan.spans())


def test_does_not_recommend_when_it_saves_nothing_worth_it() -> None:
    plan = ot.evaluate_ventilation(_snap(k_bypass=-0.06), running=False)  # a weak bypass, still 1.9x the envelope
    assert plan.ready
    assert plan.candidates and all(c.reason == "no_benefit" for c in plan.candidates)
    assert plan.periods == ()


def test_runs_through_the_night_unlike_windows() -> None:
    """Windows close at bedtime (nobody awake to close them); the home's automation runs a ventilator at any hour."""
    snap = _snap()
    vent = ot.evaluate_ventilation(snap, running=False)
    bedtime = snap.now.replace(hour=20, minute=30)
    assert any(p.start >= bedtime and p.start.date() == snap.now.date() for p in vent.periods)
    windows = ot.build_timeline(_snap())
    assert all(c.end <= bedtime for c in windows.candidates if c.accepted and c.start.date() == snap.now.date())


def test_the_thermostat_keeps_holding_while_outdoor_air_comes_in() -> None:
    """A window period pauses the HVAC (the contact sensors); outdoor air through a closed house does not."""
    snap = replace(_snap(), fan_mode="disabled", house_stepper=None)
    rates = ot.model_rates(snap.thermal_model)
    assert rates is not None
    end = ot.promise_end(snap.now)
    index = ot._SegmentIndex(ot.build_segments(snap, end))
    span = [(snap.now, snap.now + timedelta(hours=2))]
    windows = ot._Simulator(snap, rates, index, end).run(span)
    vent = ot._Simulator(snap, rates, index, end, hold_while_open=True).run(span)
    assert windows is not None and vent is not None
    assert not any(s.hvac_mode for s in windows.steps if s.window_open)
    assert any(s.hvac_mode == "cool" for s in vent.steps if s.window_open)  # 77 F house: the AC still holds 74 F


def test_already_running_keeps_going_until_it_stops_helping() -> None:
    plan = ot.evaluate_ventilation(_snap(k_bypass=-0.25), running=True)
    assert plan.running and plan.periods[0].kind == "open_now" and plan.periods[0].start == _snap().now
    assert plan.period_at(_snap().now) is plan.periods[0]


@pytest.mark.parametrize(
    ("k_bypass", "obs", "grade"),
    [
        (None, 80, "none"),  # no learned bypass rate (a model from before part A)
        (-0.5, 30, "low"),  # learned from too few observations (medium needs 50)
        (-0.04, 80, "none"),  # not distinguishable from the closed house (ratio < 1.5)
    ],
)
def test_stays_learning_until_the_bypass_rate_is_ready(k_bypass, obs, grade) -> None:
    plan = ot.evaluate_ventilation(_snap(k_bypass, obs), running=False)
    assert not plan.ready and plan.grade == grade and plan.periods == () and plan.candidates == ()
    answer = ventilation_recommendation(plan, _snap().now, _live())
    assert answer == VentilationRecommendation(False, "learning", None, None, None, None)


def test_no_closed_house_rate_means_no_plan() -> None:
    plan = ot.evaluate_ventilation(_evening_cooling(thermal_model=dict(_model(), k_passive=None)), running=False)
    assert not plan.ready and plan.grade == "none"


def test_the_rate_is_read_from_part_as_rates_when_they_carry_it() -> None:
    rates = ot.model_rates(_model(k_bypass=None))
    assert ot.ventilation_rate(_model(k_bypass=None), rates) == (None, 80)
    carried = types.SimpleNamespace(k_vent_bypass=-0.3)
    assert ot.ventilation_rate(_model(k_bypass=None), carried) == (-0.3, 80)  # type: ignore[arg-type]
    assert ot.ventilation_rate(_model(k_bypass=-0.2), None) == (-0.2, 80)
    assert ot.ventilation_rate({"k_vent_bypass": True, "observation_count_vent_bypass": "x"}) == (None, 0)


def test_window_grade_is_unchanged_and_the_ventilation_grade_has_its_own_count() -> None:
    rates = ot.model_rates(MODEL)
    assert ot.window_effect_grade(rates) == "medium"  # 91 window observations
    assert ot.ventilation_effect_grade(-0.5, 120, rates.k_passive) == "high"  # type: ignore[union-attr]
    assert ot.ventilation_effect_grade(-0.5, 0, rates.k_passive) == "none"  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# The answer (live vetoes)
# ---------------------------------------------------------------------------


def _ready_plan():
    return ot.evaluate_ventilation(_snap(), running=False)


def test_on_inside_a_period_with_the_savings_and_off_outside() -> None:
    plan = _ready_plan()
    first, second = plan.periods[0], plan.periods[1]
    inside = first.start + timedelta(minutes=30)
    answer = ventilation_recommendation(plan, inside, _live())
    assert answer.on and answer.reason == "cooler_outside"
    assert answer.next_stop == first.end and answer.next_start == second.start
    assert answer.cooling_minutes_saved == round(first.cool_saved_min, 1) and answer.heating_minutes_saved == 0
    assert answer.refresh_at == first.end
    before = ventilation_recommendation(plan, first.start - timedelta(minutes=15), _live())
    assert not before.on and before.reason == "none" and before.next_start == first.start
    assert before.refresh_at == first.start


def test_humid_air_and_the_outdoor_air_entity_keep_it_off() -> None:
    plan = _ready_plan()
    inside = plan.periods[0].start + timedelta(minutes=30)
    humid = ventilation_recommendation(plan, inside, _live(humid_dp_f=66.0, direction_ok=False))
    assert not humid.on and humid.reason == "humid_outside"
    blocked = ventilation_recommendation(plan, inside, _live(outdoor_air_blocked=True, humid_dp_f=66.0))
    assert not blocked.on and blocked.reason == "outdoor_air"  # the user's entity first, as for windows


def test_the_live_direction_rule_holds_it_off() -> None:
    plan = _ready_plan()
    inside = plan.periods[0].start + timedelta(minutes=30)
    warmer = ventilation_recommendation(plan, inside, _live(indoor=75.0, outdoor=80.0, direction_ok=False))
    assert not warmer.on and warmer.reason == "warming_outside"
    cool = ventilation_recommendation(plan, inside, _live(indoor=68.0, outdoor=60.0, direction_ok=False))
    assert not cool.on and cool.reason == "too_cool"
    unknown = ventilation_recommendation(plan, inside, None)  # readings unavailable: the plan's own answer
    assert unknown.on and unknown.reason == "cooler_outside"
    warm_air = ventilation_recommendation(plan, inside, _live(indoor=66.0, outdoor=70.0))
    assert warm_air.on and warm_air.reason == "free_heating"


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------


def _coordinator(config: dict | None = None, bypass_state: str | None = "off"):
    c = object.__new__(ClimateAdvisorCoordinator)
    c.config = {CONF_VENTILATION_OUTDOOR_AIR_ENTITY: _BYPASS} if config is None else config
    c.hass = MagicMock()
    c.hass.states.get.return_value = None if bypass_state is None else types.SimpleNamespace(state=bypass_state)
    c.signals.card_live = lambda: _live()  # type: ignore[method-assign]
    return c


@pytest.mark.tz_sensitive
def test_coordinator_plans_only_with_the_setting_and_reads_the_bypass_state(monkeypatch) -> None:
    snap = _snap()
    from custom_components.climate_advisor import coordinator as coord_mod

    monkeypatch.setattr(coord_mod.dt_util, "now", lambda: snap.now)
    none = _coordinator(config={})
    none.outdoor_air.plan_ventilation(snap)
    assert none.outdoor_air._ventilation_plan is None and none.signals.ventilation_recommendation() is None
    assert none.outdoor_air.planned_ventilation_hours() == []
    c = _coordinator(bypass_state="on")
    c.outdoor_air.plan_ventilation(snap)
    assert c.outdoor_air._ventilation_plan is not None and c.outdoor_air._ventilation_plan.running is True
    c.hass.states.get.assert_called_with(_BYPASS)
    plan_spans = c.outdoor_air._ventilation_plan.spans()
    assert plan_spans != []
    planned = c.outdoor_air.planned_ventilation_hours()
    # the recommendation's periods, plus the hour now because outdoor-air mode is on (it carries on this hour)
    assert all(span in planned for span in plan_spans) and len(planned) == len(plan_spans) + 1
    assert c.signals.ventilation_recommendation() is not None
    # an older plan (the planning steps stopped) says nothing rather than guess; only the live hour is left
    later = snap.now + timedelta(hours=4)
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda: later)
    assert c.signals.ventilation_recommendation() is None
    # the live hour is the household's whole hour (Home Assistant's zone, Issue #1982): 21:30 in Los Angeles is
    # 11:00 in Kolkata, whose hours start at :30 past a Los Angeles hour
    live_hour = dt_util.as_local(later).replace(minute=0, second=0, microsecond=0)
    assert [a for a, _b in c.outdoor_air.planned_ventilation_hours()] == [live_hour]


def test_coordinator_learning_plan_has_no_hours_and_a_failure_keeps_the_last_plan(monkeypatch) -> None:
    snap = _snap(k_bypass=None)
    from custom_components.climate_advisor import coordinator as coord_mod
    from custom_components.climate_advisor import outdoor_air_live

    monkeypatch.setattr(coord_mod.dt_util, "now", lambda: snap.now)
    c = _coordinator(bypass_state=None)
    c.outdoor_air.plan_ventilation(snap)
    assert (
        c.outdoor_air._ventilation_plan is not None
        and not c.outdoor_air._ventilation_plan.ready
        and not c.outdoor_air._ventilation_plan.running
    )
    assert c.outdoor_air.planned_ventilation_hours() == []
    assert c.signals.ventilation_recommendation().reason == "learning"  # type: ignore[union-attr]
    kept = c.outdoor_air._ventilation_plan
    monkeypatch.setattr(outdoor_air_live, "evaluate_ventilation", MagicMock(side_effect=RuntimeError("boom")))
    c.outdoor_air.plan_ventilation(snap)  # never raises
    assert c.outdoor_air._ventilation_plan is kept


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
        "binary_sensor.living_room_outdoor_air_ventilation_recommended" if uid == f"zone1_{_KEY}" else None
    )
    registry.async_remove.side_effect = removed.append
    monkeypatch.setattr(binary_sensor_platform.er, "async_get", lambda _hass: registry)
    added: list = []
    asyncio.run(binary_sensor_platform.async_setup_entry(MagicMock(), entry, added.extend))
    return [e for e in added if isinstance(e, binary_sensor_platform.ClimateAdvisorVentilationRecommendedBinarySensor)]


def test_the_entity_exists_only_with_the_outdoor_air_ventilation_setting(monkeypatch) -> None:
    removed: list[str] = []
    (ent,) = _setup({CONF_VENTILATION_OUTDOOR_AIR_ENTITY: _BYPASS}, removed, monkeypatch)
    assert removed == []
    assert ent._attr_unique_id == "zone1_ventilation_recommended"  # owner-approved, never change
    assert ent._attr_translation_key == _KEY
    assert getattr(ent, "_attr_device_class", None) is None and getattr(ent, "_attr_entity_category", None) is None
    assert _setup({}, removed, monkeypatch) == []
    assert removed == ["binary_sensor.living_room_outdoor_air_ventilation_recommended"], "a stale entity is removed"
    assert _setup({CONF_VENTILATION_OUTDOOR_AIR_ENTITY: ""}, [], monkeypatch) == []


def test_the_entity_state_and_attributes(monkeypatch) -> None:
    (ent,) = _setup({CONF_VENTILATION_OUTDOOR_AIR_ENTITY: _BYPASS}, [], monkeypatch)
    at = datetime(2026, 11, 4, 18, 0, tzinfo=TZ)
    ent.coordinator.signals.ventilation_recommendation.return_value = VentilationRecommendation(
        True, "cooler_outside", at + timedelta(hours=24), at + timedelta(hours=2), 0.0, 21.6
    )
    assert ent.available is True and ent.is_on is True
    assert ent.extra_state_attributes == {
        "reason": "cooler_outside",
        "next_start": (at + timedelta(hours=24)).isoformat(),
        "next_stop": (at + timedelta(hours=2)).isoformat(),
        "heating_minutes_saved": 0,
        "cooling_minutes_saved": 22,
    }
    ent._recompute()
    ent.coordinator.signals.ventilation_recommendation.return_value = VentilationRecommendation(
        False, "learning", None, None, None, None
    )
    ent._recompute()
    assert ent.is_on is False and ent.extra_state_attributes["reason"] == "learning"
    assert ent.extra_state_attributes["cooling_minutes_saved"] is None
    ent.coordinator.signals.ventilation_recommendation.return_value = None
    ent._recompute()
    assert ent.available is False and ent.is_on is None and ent.extra_state_attributes == {}


def test_the_entity_follows_the_between_cycle_refreshes(monkeypatch) -> None:
    from custom_components.climate_advisor.entity import ClimateAdvisorEntity

    async def _noop(self) -> None:
        return None

    monkeypatch.setattr(ClimateAdvisorEntity, "async_will_remove_from_hass", _noop, raising=False)
    (ent,) = _setup({CONF_VENTILATION_OUTDOOR_AIR_ENTITY: _BYPASS}, [], monkeypatch)
    at = datetime(2026, 11, 4, 18, 0, tzinfo=TZ)
    ent.coordinator.signals.ventilation_recommendation.return_value = VentilationRecommendation(
        False, "none", at + timedelta(hours=1), at + timedelta(hours=3), None, 12.0, at + timedelta(hours=1)
    )
    ent.hass = MagicMock()
    armed = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(binary_sensor_platform, "async_track_point_in_time", armed)
    asyncio.run(ent.async_added_to_hass())
    ent.coordinator.signals.async_add_listener.assert_called_once_with(ent._refresh)
    assert armed.call_args.args[2] == at + timedelta(hours=1)  # the timer fires at the next start
    ent.async_write_ha_state = MagicMock()
    ent._refresh()
    assert not ent.async_write_ha_state.called  # unchanged answer: no write
    ent.coordinator.signals.ventilation_recommendation.return_value = VentilationRecommendation(
        True, "cooler_outside", None, at + timedelta(hours=3), None, 12.0, at + timedelta(hours=3)
    )
    ent._refresh()
    assert ent.async_write_ha_state.called


# ---------------------------------------------------------------------------
# Catalogs and icons
# ---------------------------------------------------------------------------


def test_every_language_names_the_entity_its_states_attributes_and_reasons() -> None:
    for lang in _LANGS:
        path = _PKG / ("strings.json" if lang == "en" else f"translations/{lang}.json")
        ent = json.loads(path.read_text(encoding="utf-8"))["entity"]["binary_sensor"][_KEY]
        assert ent["name"], lang
        assert set(ent["state"]) == {"on", "off"} and all(ent["state"].values()), lang
        attrs = ent["state_attributes"]
        assert set(attrs) == {"reason", "next_start", "next_stop", "heating_minutes_saved", "cooling_minutes_saved"}
        assert all(a["name"] for a in attrs.values()), lang
        assert set(attrs["reason"]["state"]) == set(VENTILATION_REASONS), lang
        assert all(attrs["reason"]["state"].values()), lang
    english = json.loads((_PKG / "strings.json").read_text(encoding="utf-8"))
    assert english["entity"]["binary_sensor"][_KEY]["name"] == "Outdoor-air ventilation recommended"
    assert json.loads((_PKG / "translations/en.json").read_text(encoding="utf-8")) == english
    de = json.loads((_PKG / "translations/de.json").read_text(encoding="utf-8"))["entity"]["binary_sensor"]
    assert de[_KEY]["name"] != "Outdoor-air ventilation recommended"


def test_icon_and_reason_codes() -> None:
    icons = json.loads((_PKG / "icons.json").read_text(encoding="utf-8"))["entity"]["binary_sensor"]
    assert icons[_KEY]["default"].startswith("mdi:") and icons[_KEY]["state"]["on"].startswith("mdi:")
    assert VENTILATION_REASONS == (
        "cooler_outside",
        "free_heating",
        "humid_outside",
        "outdoor_air",
        "warming_outside",
        "too_cool",
        "learning",
        "none",
    )
