"""Windows recommended binary sensor (Issue #1749): the plan's window answer as a state for automations.

Occupant view: an automation that wants to announce "open the windows" on a speaker, drive a window opener or alert only
when someone is home used to have to match the wording of Your Next Action. The Windows recommended sensor is ``on``
while the plan says the windows should be open now, ``off`` when they should be closed or kept closed, and
unavailable before the first plan. It reads the same plan as the Next Action card, the briefing and the dashboard's
Next 24 hours strips, so the four can never disagree. Real-HA tier: ``tests_ha/test_windows_recommended_1749.py``.
"""

from __future__ import annotations

import asyncio
import json
import types
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor import binary_sensor as binary_sensor_platform
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.operation_timeline import Actor, StepKind, build_timeline
from custom_components.climate_advisor.timeline_live import TimelineLive
from custom_components.climate_advisor.timeline_surfaces import (
    WINDOWS_REASONS,
    CardLive,
    WindowsRecommendation,
    apply_direction_veto,
    is_direction_vetoed,
    planned_windows_open,
    strip_covers,
    strip_spans,
    timeline_windows,
    window_card_msg,
    window_periods,
    windows_recommendation,
)
from tests.test_chart_strips_1436 import _at, _step, _tl
from tests.timeline_fixtures import CONFIG, TZ, make_snapshot

_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"
_LANGS = (
    "ar",
    "de",
    "en",
    "es",
    "fr",
    "hi",
    "it",
    "ja",
    "ko",
    "nl",
    "pl",
    "pt",
    "ru",
    "tr",
    "uk",
    "zh-Hans",
    "zh-Hant",
)
_DAY = datetime(2026, 11, 4, tzinfo=TZ)

# The Next Action card messages that tell the occupant the windows are open-worthy right now, and the ones that tell
# them to close or keep closed (timeline_surfaces.window_card_msg).
_CARD_OPEN_NOW = {"timeline.card.open_cooler", "timeline.card.open_briefly", "timeline.card.open_unknown"}
_CARD_CLOSED = {"timeline.card.close_humid", "timeline.card.close_hold_heat", "timeline.card.close_not_helping"}


def _live(
    snap,
    at: datetime,
    *,
    windows_open: bool = False,
    humid_dp_f: float | None = None,
    outdoor_delta: float | None = None,
    direction_ok: bool | None = None,
) -> CardLive:
    """The card's live readings at ``at``: the sine day's outdoor (or indoor +/- a delta) against it."""
    indoor = snap.indoor
    outdoor = next(v for t, v in snap.hourly if t >= at) if outdoor_delta is None else indoor + outdoor_delta
    ok = (outdoor < indoor) if direction_ok is None else direction_ok
    return CardLive(
        unit=snap.unit,
        indoor=indoor,
        outdoor=outdoor,
        windows_open=windows_open,
        direction_ok=ok and humid_dp_f is None,
        heat_side_veto=outdoor < indoor,
        armed_heat=CONFIG["comfort_heat"],
        armed_cool=CONFIG["comfort_cool"],
        humid_dp_f=humid_dp_f,
    )


def _check_agreement(tl, snap, at: datetime, live: CardLive) -> WindowsRecommendation:
    """The sensor's answer at ``at`` against the card, the chart strip and the briefing's facts of the same plan."""
    reco = windows_recommendation(tl, at, live)
    plan = apply_direction_veto(tl, at, live)  # what every surface reads (coordinator.timeline.shown)

    # --- the dashboard's Win plan strip: on is always inside a strip span; off inside one only by the card's close rule
    in_strip = strip_covers(strip_spans(plan, at), "windowsplan", at)
    assert in_strip == planned_windows_open(plan, at)
    if reco.on:
        assert in_strip, (at, reco)
    elif in_strip:
        known = live.outdoor is not None and live.indoor is not None
        assert live.windows_open and (live.humid_dp_f is not None or (known and not live.direction_ok)), (at, reco)
    else:
        assert reco.reason in (
            "none",
            "humid_outside",
            "warming_outside",
            "too_cool",
        ), reco  # not in a period: closed because nothing is planned, or the live rule says so

    # --- the Next Action card ---------------------------------------------------------------------------------
    got = window_card_msg(tl, at, live)
    if got is not None:
        msg = got[0]
        key = getattr(msg, "key", "")
        if key in _CARD_OPEN_NOW:
            assert reco.on, (at, key, reco)
        if key in _CARD_CLOSED or "held.direction_veto" in key:
            assert not reco.on, (at, key, reco)
        if key == "timeline.card.open_at":
            assert not reco.on, (at, key, reco)

    # --- the briefing's window facts / the plan's own steps ---------------------------------------------------------
    periods = [p for p in timeline_windows(plan, at.date()).periods if p[1] > at]
    opens = sorted(o for o, _c in periods if o is not None and o > at)
    closes = sorted(c for _o, c in periods)
    day_opens = [o for o in opens if o.date() == at.date()]
    assert reco.planned_today == bool(day_opens)
    if reco.next_open is not None:
        assert reco.next_open > at and reco.next_open in {s.ts for s in plan.steps if s.kind == StepKind.WINDOWS_OPEN}
    if reco.next_close is not None:
        assert reco.next_close > at and reco.next_close in {
            s.ts for s in plan.steps if s.kind == StepKind.WINDOWS_CLOSE
        }
    # a vetoed period is no period (the briefing and the strips leave it out too)
    vetoed_closes = {
        c.ts for o, c in window_periods(plan) if o is not None and is_direction_vetoed(o) and c.ts > at
    } - set(closes)
    assert reco.next_close not in vetoed_closes
    assert reco.reason in WINDOWS_REASONS
    assert (reco.reason in ("cooler_outside", "free_heating")) == reco.on
    return reco


def _sweep(snap, *, step_min: int = 15, hours: int = 24, **live_kw) -> list[WindowsRecommendation]:
    tl = build_timeline(snap)
    out = []
    for i in range(hours * 60 // step_min):
        at = snap.now.replace(hour=0, minute=0) + timedelta(minutes=step_min * i)
        out.append(_check_agreement(tl, snap, at, _live(snap, at, **live_kw)))
    return out


# --- agreement with the timeline across representative days --------------------------------------------------------

_DAYS = [
    ("mild windows day", "mild", {}),
    ("warm windows day", "warm", {}),
    ("hot day", "hot", {}),
    ("cool day", "cool", {}),
    ("cold day", "cold", {}),
    ("away: no window advice for an empty house", "warm", {"occupancy": "away"}),
    ("cool-only zone (heat locked out)", "warm", {"can_heat": False}),
    ("heat-only zone (cool locked out)", "cold", {"can_cool": False}),
    ("no fan, windows only", "mild", {"fan_mode": "disabled"}),
]


@pytest.mark.parametrize(("label", "day_type", "kw"), _DAYS, ids=[d[0] for d in _DAYS])
def test_sensor_agrees_with_the_timeline_card_and_strips_all_day(label, day_type, kw) -> None:
    for start_hour in (5, 13):  # a plan made in the morning, and one made in the afternoon
        snap = make_snapshot(day_type, now=_DAY.replace(hour=start_hour, minute=15), **kw)
        for windows_open in (False, True):
            _sweep(snap, windows_open=windows_open)


def test_mild_windows_day_goes_on_off_with_the_plan_and_names_its_times() -> None:
    snap = make_snapshot("mild", now=_DAY.replace(hour=5, minute=15))
    answers = _sweep(snap, step_min=5)
    ons = [a for a in answers if a.on]
    assert ons, "the mild windows day must have a window period (not a vacuous sweep)"
    first = next(i for i, a in enumerate(answers) if a.on)
    assert answers[first - 1].on is False and answers[first - 1].reason == "none"
    assert answers[first - 1].next_open is not None, "before the period the plan's open time is the next open"
    assert answers[first - 1].planned_today is True
    assert ons[0].reason == "cooler_outside" and ons[0].next_close is not None
    last = max(i for i, a in enumerate(answers) if a.on)
    assert answers[last + 1].on is False and answers[last + 1].reason == "none"
    # state flips exactly at the plan's steps
    tl = build_timeline(snap)
    opened = next(s.ts for s in tl.steps if s.kind == StepKind.WINDOWS_OPEN)
    live = _live(snap, opened)
    assert windows_recommendation(tl, opened - timedelta(seconds=1), live).on is False
    assert windows_recommendation(tl, opened, live).on is True
    closed = next(s.ts for s in tl.steps if s.kind == StepKind.WINDOWS_CLOSE and s.ts > opened)
    assert windows_recommendation(tl, closed - timedelta(seconds=1), live).on is True
    assert windows_recommendation(tl, closed, live).on is False


def test_hot_day_and_cold_day_are_never_recommended() -> None:
    """A hot afternoon is never a window time, and a cold day has no window period at all (reason ``none``)."""
    hot = _sweep(make_snapshot("hot", now=_DAY.replace(hour=5, minute=15)))
    assert not any(a.on for a in hot)
    # the plan's early-morning period on a hot day is held by the live rule (the outside is warmer than the house)
    assert {a.reason for a in hot} <= {"none", "warming_outside"}
    cold = _sweep(make_snapshot("cold", now=_DAY.replace(hour=5, minute=15)))
    assert not any(a.on for a in cold)
    assert all(a.reason == "none" and a.next_open is None and a.next_close is None for a in cold)


def test_humid_night_keeps_the_windows_closed_and_says_why() -> None:
    """#1691/#1692: humid outdoor air never helps. In a window period the answer is off with ``humid_outside``."""
    snap = make_snapshot("mild", now=_DAY.replace(hour=5, minute=15))
    tl = build_timeline(snap)
    opened = next(s.ts for s in tl.steps if s.kind == StepKind.WINDOWS_OPEN)
    inside = opened + timedelta(minutes=10)
    dry = windows_recommendation(tl, inside, _live(snap, inside))
    assert dry.on is True
    for windows_open in (False, True):  # a closed house is told to stay shut; an open one is told to close
        humid = windows_recommendation(tl, inside, _live(snap, inside, windows_open=windows_open, humid_dp_f=66.0))
        assert humid.on is False and humid.reason == "humid_outside", windows_open
        _check_agreement(tl, snap, inside, _live(snap, inside, windows_open=windows_open, humid_dp_f=66.0))
    # the plan's own times are kept for the automation (the period is the plan's; the live air is what holds it back)
    assert humid.next_close == dry.next_close or humid.next_close is None
    # humid air with no period running is still "humid outside" (the plan would not open them anyway)
    far = windows_recommendation(tl, opened - timedelta(hours=3), _live(snap, opened, humid_dp_f=66.0))
    assert far.on is False and far.reason == "humid_outside"


def test_every_reason_code_is_reached_by_some_live_reading() -> None:
    snap = make_snapshot("mild", now=_DAY.replace(hour=5, minute=15))
    tl = build_timeline(snap)
    opened = next(s.ts for s in tl.steps if s.kind == StepKind.WINDOWS_OPEN)
    inside = opened + timedelta(minutes=10)
    reasons = {
        "cooler_outside": windows_recommendation(tl, inside, _live(snap, inside, outdoor_delta=-6.0)),
        "none": windows_recommendation(tl, opened - timedelta(hours=2), _live(snap, opened, outdoor_delta=-6.0)),
        "humid_outside": windows_recommendation(tl, inside, _live(snap, inside, humid_dp_f=66.0, outdoor_delta=-6.0)),
        # the period runs, the windows are shut, and outdoor is warmer than the house: the plan's open is vetoed
        "warming_outside": windows_recommendation(tl, inside, _live(snap, inside, outdoor_delta=4.0)),
        # outdoor cooler than a house the heat is holding at its floor: direction rule fails with the heat-side veto
        "too_cool": windows_recommendation(tl, inside, _live(snap, inside, outdoor_delta=-4.0, direction_ok=False)),
    }
    for want, got in reasons.items():
        assert got.reason == want, (want, got)
    assert reasons["cooler_outside"].on and not any(r.on for k, r in reasons.items() if k != "cooler_outside")
    # the card says the same for the vetoed ones (never an invitation)
    for key in ("warming_outside", "too_cool"):
        live = _live(snap, inside, outdoor_delta=4.0 if key == "warming_outside" else -4.0, direction_ok=False)
        msg = window_card_msg(tl, inside, live)[0]
        assert "held.direction_veto" in msg.key, (key, msg)


def test_windows_already_open_when_the_card_says_close_read_off() -> None:
    """The card's close branch (windows open, direction failing) is not a recommendation to keep them open."""
    snap = make_snapshot("mild", now=_DAY.replace(hour=5, minute=15))
    tl = build_timeline(snap)
    opened = next(s.ts for s in tl.steps if s.kind == StepKind.WINDOWS_OPEN)
    inside = opened + timedelta(minutes=10)
    warm = _live(snap, inside, windows_open=True, outdoor_delta=4.0, direction_ok=False)
    got = windows_recommendation(tl, inside, warm)
    assert got.on is False and got.reason == "warming_outside"
    assert window_card_msg(tl, inside, warm)[0].key == "timeline.card.close_not_helping"
    cold = _live(snap, inside, windows_open=True, outdoor_delta=-4.0, direction_ok=False)
    got = windows_recommendation(tl, inside, cold)
    assert got.on is False and got.reason == "too_cool"
    assert window_card_msg(tl, inside, cold)[0].key == "timeline.card.close_hold_heat"


def _overnight_plan():
    """A period across midnight: open 22:00, close 02:00 the next day."""
    return _tl(
        _step(_at(22, 0), StepKind.WINDOWS_OPEN, Actor.YOU, reason="windows_open"),
        _step(_at(2, 0, day=1), StepKind.WINDOWS_CLOSE, Actor.YOU),
    )


def _hand_plan(reason: str = "windows_open", *, with_open_step: bool = True):
    """A hand-built one-period plan (16:00-19:00) for the branches the day fixtures do not plan."""
    steps = [_step(_at(19, 0), StepKind.WINDOWS_CLOSE, Actor.YOU)]
    if with_open_step:
        steps.insert(0, _step(_at(16, 0), StepKind.WINDOWS_OPEN, Actor.YOU, reason=reason))
    return _tl(*steps)


def _hand_live(**kw) -> CardLive:
    base = {
        "unit": "fahrenheit",
        "indoor": 66.0,
        "outdoor": 72.0,
        "windows_open": False,
        "direction_ok": True,
        "heat_side_veto": False,
        "armed_heat": 68.0,
        "armed_cool": 74.0,
    }
    base.update(kw)
    return CardLive(**base)


def test_free_heating_period_reports_its_reason_when_outside_is_warmer() -> None:
    """An open to warm the house briefly (outdoor warmer than a house in the lower half of its band) is on."""
    tl = _hand_plan("windows_open.free_heating")
    live = _hand_live()
    got = windows_recommendation(tl, _at(16, 30), live)
    assert got.on is True and got.reason == "free_heating"
    assert window_card_msg(tl, _at(16, 30), live)[0].key == "timeline.card.open_briefly"
    # the same period with the outdoor cooler than the house is an ordinary cooling open
    cooler = windows_recommendation(tl, _at(16, 30), _hand_live(indoor=72.0, outdoor=66.0))
    assert cooler.on is True and cooler.reason == "cooler_outside"
    assert got.next_open is None and got.next_close == _at(19, 0)
    before = windows_recommendation(tl, _at(15, 0), live)
    assert before.on is False and before.reason == "none" and before.next_open == _at(16, 0)
    assert before.planned_today is True and before.next_close == _at(19, 0)


def test_a_period_already_open_when_the_plan_was_made_runs_to_its_close() -> None:
    tl = _hand_plan(with_open_step=False)  # the windows were already open at generation: a close step only
    got = windows_recommendation(tl, _at(10, 0), _hand_live(indoor=72.0, outdoor=66.0))
    assert got.on is True and got.reason == "cooler_outside"
    assert got.next_open is None and got.next_close == _at(19, 0) and got.planned_today is False
    assert windows_recommendation(tl, _at(19, 0), _hand_live()).on is False


def test_windows_shut_in_a_period_whose_open_step_is_not_the_cards_step_follow_the_live_rule() -> None:
    """(a) open at plan time and since closed, (b) a period across midnight, before and after midnight."""
    humid = _hand_live(indoor=72.0, outdoor=66.0, humid_dp_f=66.0, direction_ok=False)
    warm = _hand_live(indoor=70.0, outdoor=76.0, direction_ok=False)
    cold = _hand_live(indoor=70.0, outdoor=62.0, direction_ok=False, heat_side_veto=True)
    dry = _hand_live(indoor=72.0, outdoor=66.0)
    already_open = _hand_plan(with_open_step=False)
    for tl, at in ((already_open, _at(16, 0)), (_overnight_plan(), _at(22, 30)), (_overnight_plan(), _at(1, 0, day=1))):
        assert windows_recommendation(tl, at, dry).on is True
        for live, reason in ((humid, "humid_outside"), (warm, "warming_outside"), (cold, "too_cool")):
            got = windows_recommendation(tl, at, live)
            assert got.on is False and got.reason == reason, (at, reason, got)
            assert got.refresh_at is not None  # the timer drops the reason when the held period ends
        # with the windows OPEN the card's own close rule decides, as before
        assert windows_recommendation(tl, at, _hand_live(indoor=72.0, outdoor=66.0, windows_open=True)).on is True
    # the card has no window step for a period that closes tomorrow (its veto never sees it): the gap this closes
    assert window_card_msg(_overnight_plan(), _at(22, 30), warm) is None


def test_windows_open_with_outdoor_warmer_and_the_card_saying_close_by_report_free_heating() -> None:
    """The house is below its floor: the card says "close by" (the open helps), so the reason is not cooler_outside."""
    tl = _hand_plan("windows_open")
    for opened in (False, True):
        live = _hand_live(indoor=66.0, outdoor=72.0, direction_ok=True, windows_open=opened)
        if opened:
            got = windows_recommendation(tl, _at(17, 0), live)
            assert got.on is True and got.reason == "free_heating"
            assert window_card_msg(tl, _at(17, 0), live)[0].key == "timeline.card.close_by"
        else:  # shut: the card vetoes the open (outdoor warmer, not a free-heating step), the sensor says why
            got = windows_recommendation(tl, _at(17, 0), live)
            assert got.on is False and got.reason == "warming_outside"


def test_a_vetoed_period_is_not_counted_in_the_plans_times() -> None:
    """The briefing and the strips leave a live-vetoed period out; so do next_open, next_close and planned_today."""
    tl = _hand_plan()
    live = _hand_live(indoor=70.0, outdoor=75.0, direction_ok=False)
    got = windows_recommendation(tl, _at(16, 30), live)
    assert got.on is False and got.reason == "warming_outside"
    assert got.next_open is None and got.next_close is None and got.planned_today is False


# --- the entity ------------------------------------------------------------------------------------------------


def _entry():
    entry = MagicMock()
    entry.entry_id = "zone1"
    entry.title = "Living Room"
    return entry


def _entity(answer: WindowsRecommendation | None, *, update_ok: bool = True):
    coordinator = MagicMock()
    coordinator.windows_recommendation.return_value = answer
    coordinator.last_update_success = update_ok
    entry = _entry()
    entry.runtime_data = coordinator
    added: list = []
    asyncio.run(binary_sensor_platform.async_setup_entry(MagicMock(), entry, added.extend))
    (ent,) = added
    return ent, coordinator


NOW = datetime(2026, 11, 4, 9, 0, tzinfo=TZ)


def test_state_on_off_and_unavailable() -> None:
    on, _ = _entity(
        WindowsRecommendation(True, "cooler_outside", NOW + timedelta(hours=9), NOW + timedelta(hours=1), True)
    )
    assert on.is_on is True and on.available is True
    off, _ = _entity(WindowsRecommendation(False, "humid_outside", None, None, False))
    assert off.is_on is False and off.available is True
    none, _ = _entity(None)
    assert none.available is False and none.is_on is None and none.extra_state_attributes == {}
    failed, _ = _entity(WindowsRecommendation(True, "cooler_outside", None, None, False), update_ok=False)
    assert failed.available is False  # a failed coordinator update makes every entity unavailable (#1642)


def test_attributes_are_iso_timestamps_or_none_a_stable_code_and_a_bool() -> None:
    ent, _ = _entity(
        WindowsRecommendation(True, "cooler_outside", NOW + timedelta(hours=9), NOW + timedelta(hours=1), True)
    )
    attrs = ent.extra_state_attributes
    assert set(attrs) == {"next_open", "next_close", "reason", "planned_today"}
    assert attrs["next_open"] == (NOW + timedelta(hours=9)).isoformat()
    assert attrs["next_close"] == (NOW + timedelta(hours=1)).isoformat()
    assert datetime.fromisoformat(attrs["next_open"]).tzinfo is not None
    assert attrs["reason"] == "cooler_outside" and attrs["planned_today"] is True
    ent2, _ = _entity(WindowsRecommendation(False, "none", None, None, False))
    assert ent2.extra_state_attributes == {
        "next_open": None,
        "next_close": None,
        "reason": "none",
        "planned_today": False,
    }


def test_unique_id_is_stable_and_the_entity_uses_the_shared_base() -> None:
    from custom_components.climate_advisor.entity import ClimateAdvisorEntity

    ent, _ = _entity(None)
    assert ent._attr_unique_id == "zone1_windows_recommended"  # never change: it would orphan history and automations
    assert ent._attr_translation_key == "windows_recommended"
    assert isinstance(ent, ClimateAdvisorEntity) and ent._attr_has_entity_name is True
    assert not hasattr(ent, "_attr_name") and getattr(ent, "_attr_icon", None) is None
    assert getattr(ent, "_attr_entity_category", None) is None  # a primary entity, not diagnostic
    assert getattr(ent, "_attr_device_class", None) is None


def test_the_boundary_timer_is_armed_at_the_next_plan_step(monkeypatch: pytest.MonkeyPatch) -> None:
    ent, _ = _entity(
        WindowsRecommendation(
            False, "none", NOW + timedelta(hours=9), NOW + timedelta(hours=12), True, NOW + timedelta(hours=9)
        )
    )
    ent.hass = MagicMock()
    cancel = MagicMock()
    armed = MagicMock(return_value=cancel)
    monkeypatch.setattr(binary_sensor_platform, "async_track_point_in_time", armed)
    ent._arm_boundary()
    assert armed.call_args.args[2] == NOW + timedelta(hours=9)  # the earlier of next open / next close
    ent._arm_boundary()  # re-arming cancels the previous timer first
    assert cancel.call_count == 1
    ent.async_write_ha_state = MagicMock()
    ent._boundary_reached(NOW)
    assert ent.async_write_ha_state.called and armed.call_count == 3
    ent._cancel_boundary()
    assert ent._boundary_cancel is None
    no_plan, _ = _entity(None)
    no_plan.hass = MagicMock()
    armed.reset_mock()
    no_plan._arm_boundary()
    assert not armed.called


def test_added_to_hass_registers_the_refresh_and_removal_cancels_the_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.climate_advisor.entity import ClimateAdvisorEntity

    async def _noop(self) -> None:  # the stubbed CoordinatorEntity has no ``async_will_remove_from_hass``
        return None

    monkeypatch.setattr(ClimateAdvisorEntity, "async_will_remove_from_hass", _noop, raising=False)
    ent, coordinator = _entity(
        WindowsRecommendation(False, "none", NOW + timedelta(hours=2), None, True, NOW + timedelta(hours=2))
    )
    ent.hass = MagicMock()
    cancel = MagicMock()
    monkeypatch.setattr(binary_sensor_platform, "async_track_point_in_time", MagicMock(return_value=cancel))
    asyncio.run(ent.async_added_to_hass())
    coordinator.async_add_windows_recommendation_listener.assert_called_once_with(ent._refresh)
    assert ent._shown is not None and ent._boundary_cancel is cancel
    asyncio.run(ent.async_will_remove_from_hass())
    assert cancel.called and ent._boundary_cancel is None


# --- the coordinator reader ------------------------------------------------------------------------------------


def _coordinator(timeline, live):
    c = object.__new__(ClimateAdvisorCoordinator)
    c.timeline.shown = lambda live=True: timeline  # type: ignore[method-assign]
    c._card_live = lambda: live  # type: ignore[method-assign]
    c.data = {"x": 1}
    c._windows_reco_listeners = []
    c.windows_recommendation = types.MethodType(ClimateAdvisorCoordinator.windows_recommendation, c)  # type: ignore[method-assign]
    c._push_windows_recommendation = types.MethodType(ClimateAdvisorCoordinator._push_windows_recommendation, c)  # type: ignore[method-assign]
    c.async_add_windows_recommendation_listener = types.MethodType(  # type: ignore[method-assign]
        ClimateAdvisorCoordinator.async_add_windows_recommendation_listener, c
    )
    return c


def test_coordinator_has_no_answer_before_the_first_plan_or_when_readings_fail() -> None:
    assert _coordinator(None, None).windows_recommendation() is None
    snap = make_snapshot("mild", now=_DAY.replace(hour=5, minute=15))
    tl = build_timeline(snap)
    assert _coordinator(tl, None).windows_recommendation() is None  # no classification: nothing to judge against
    c = _coordinator(tl, None)
    c._card_live = MagicMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
    assert c.windows_recommendation() is None  # never raises


def test_coordinator_asks_the_entities_to_refresh_between_cycles_and_an_entity_writes_only_a_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = make_snapshot("mild", now=_DAY.replace(hour=5, minute=15))
    tl = build_timeline(snap)
    opened = next(s.ts for s in tl.steps if s.kind == StepKind.WINDOWS_OPEN)
    c = _coordinator(tl, _live(snap, opened))
    clock = {"now": opened - timedelta(minutes=30)}
    monkeypatch.setattr("custom_components.climate_advisor.coordinator.dt_util.now", lambda: clock["now"])
    ent = binary_sensor_platform.ClimateAdvisorWindowsRecommendedBinarySensor(c, _entry())
    ent.hass = MagicMock()
    ent.async_write_ha_state = MagicMock()
    monkeypatch.setattr(binary_sensor_platform, "async_track_point_in_time", MagicMock(return_value=MagicMock()))
    remove = c.async_add_windows_recommendation_listener(ent._refresh)
    c._push_windows_recommendation()
    assert ent.async_write_ha_state.call_count == 1  # the first answer is shown
    c._push_windows_recommendation()
    assert ent.async_write_ha_state.call_count == 1  # unchanged: no write
    clock["now"] = opened + timedelta(minutes=1)
    c._push_windows_recommendation()
    assert ent.async_write_ha_state.call_count == 2 and ent.is_on is True  # the period began between cycles
    remove()
    clock["now"] = opened - timedelta(minutes=30)
    c._push_windows_recommendation()
    assert ent.async_write_ha_state.call_count == 2  # a removed entity is no longer asked
    bad = MagicMock(side_effect=RuntimeError("boom"))
    c.async_add_windows_recommendation_listener(bad)
    c._push_windows_recommendation()  # a failing refresh never raises into the tick
    assert bad.called


def test_a_cycle_write_is_remembered_so_a_later_refresh_does_not_repeat_it(monkeypatch: pytest.MonkeyPatch) -> None:
    ent, _ = _entity(WindowsRecommendation(True, "cooler_outside", None, NOW + timedelta(hours=1), False))
    ent.hass = MagicMock()
    ent.async_write_ha_state = MagicMock()
    monkeypatch.setattr(binary_sensor_platform, "async_track_point_in_time", MagicMock(return_value=MagicMock()))
    from custom_components.climate_advisor.entity import ClimateAdvisorEntity

    # the stubbed CoordinatorEntity has no ``_handle_coordinator_update``; real HA's writes the state
    monkeypatch.setattr(
        ClimateAdvisorEntity, "_handle_coordinator_update", lambda self: self.async_write_ha_state(), raising=False
    )
    ent._handle_coordinator_update()  # the cycle's write
    assert ent.async_write_ha_state.call_count == 1
    ent._refresh()
    assert ent.async_write_ha_state.call_count == 1


def test_the_five_minute_tick_and_the_out_of_cycle_planning_steps_refresh_the_entity() -> None:
    """The tick asks the entities to re-read (a live reading may have moved); so does a non-cycle timeline run."""
    me = MagicMock()
    ClimateAdvisorCoordinator._async_thermal_sample_tick(me, NOW)
    me.timeline.tick.assert_called_once_with()
    me._push_windows_recommendation.assert_called_once_with()
    for trigger, pushed in (("occupancy", 1), ("briefing", 1), ("new_day", 1), ("cycle", 0)):
        run = MagicMock()
        TimelineLive(run).run(trigger)
        assert run._push_windows_recommendation.call_count == pushed, trigger


def test_the_plan_is_read_once_per_state_write(monkeypatch: pytest.MonkeyPatch) -> None:
    ent, coordinator = _entity(WindowsRecommendation(True, "cooler_outside", None, NOW + timedelta(hours=1), False))
    ent.hass = MagicMock()
    ent.async_write_ha_state = MagicMock()
    monkeypatch.setattr(binary_sensor_platform, "async_track_point_in_time", MagicMock(return_value=MagicMock()))
    ent._refresh()
    # what Home Assistant reads in one write: availability, state, attributes, plus the signature and the timer
    _ = (ent.available, ent.is_on, ent.extra_state_attributes, ent._signature())
    assert coordinator.windows_recommendation.call_count == 1


def test_the_timer_is_armed_at_a_held_periods_close_and_the_pick_of_next_step(monkeypatch: pytest.MonkeyPatch) -> None:
    tl = _hand_plan()  # 16:00-19:00
    live = _hand_live(indoor=70.0, outdoor=75.0, direction_ok=False)
    held = windows_recommendation(tl, _at(16, 30), live)
    assert held.on is False and held.next_close is None and held.refresh_at == _at(19, 0)
    dry = windows_recommendation(tl, _at(15, 0), _hand_live(indoor=72.0, outdoor=66.0))
    assert dry.refresh_at == _at(16, 0)


def test_the_entity_pickers_exclude_climate_advisors_own_entities_but_keep_a_stored_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.climate_advisor import config_flow
    from custom_components.climate_advisor.const import DOMAIN

    def ent(entity_id: str, platform: str = DOMAIN):
        return types.SimpleNamespace(entity_id=entity_id, platform=platform, domain=entity_id.split(".")[0])

    registry = types.SimpleNamespace(
        entities={
            "a": ent("binary_sensor.house_windows_recommended"),
            "b": ent("binary_sensor.den_windows_recommended"),
            "c": ent("binary_sensor.front_door", "esphome"),
            "d": ent("switch.house_automation"),
        }
    )
    monkeypatch.setattr(config_flow, "er", types.SimpleNamespace(async_get=lambda _hass: registry))

    class _Sel:  # the unit tier's selector module is a stub: keep what the picker passes
        def __init__(self, config=None):
            self.config = config

    monkeypatch.setattr(
        config_flow,
        "selector",
        types.SimpleNamespace(EntitySelector=_Sel, EntitySelectorConfig=lambda **kw: kw),
    )
    picked = config_flow._entity_selector(MagicMock(), ["binary_sensor"], multiple=True)
    assert picked.config["exclude_entities"] == [
        "binary_sensor.den_windows_recommended",
        "binary_sensor.house_windows_recommended",
    ]
    assert picked.config["multiple"] is True
    # a choice already stored stays selectable (no migration)
    kept = config_flow._entity_selector(
        MagicMock(), ["binary_sensor"], multiple=True, keep=["binary_sensor.den_windows_recommended"]
    )
    assert kept.config["exclude_entities"] == ["binary_sensor.house_windows_recommended"]
    one = config_flow._entity_selector(
        MagicMock(), ["input_boolean", "binary_sensor", "switch"], keep="binary_sensor.den_windows_recommended"
    )
    assert "switch.house_automation" in one.config["exclude_entities"]  # the zone's own switch is not a toggle either
    assert "binary_sensor.den_windows_recommended" not in one.config["exclude_entities"]
    monkeypatch.setattr(config_flow, "er", types.SimpleNamespace(async_get=MagicMock(side_effect=RuntimeError)))
    assert "exclude_entities" not in config_flow._entity_selector(MagicMock(), ["binary_sensor"]).config


# --- catalogs, icons, platform registration ----------------------------------------------------------------------


def test_every_language_names_the_entity_its_states_attributes_and_reasons() -> None:
    for lang in _LANGS:
        path = _PKG / ("strings.json" if lang == "en" else f"translations/{lang}.json")
        ent = json.loads(path.read_text(encoding="utf-8"))["entity"]["binary_sensor"]["windows_recommended"]
        assert ent["name"], lang
        assert set(ent["state"]) == {"on", "off"} and all(ent["state"].values()), lang
        attrs = ent["state_attributes"]
        assert set(attrs) == {"next_open", "next_close", "reason", "planned_today"}, lang
        assert all(a["name"] for a in attrs.values()), lang
        assert set(attrs["reason"]["state"]) == set(WINDOWS_REASONS), lang  # one text per reason code
        assert all(attrs["reason"]["state"].values()), lang
    english = json.loads((_PKG / "strings.json").read_text(encoding="utf-8"))
    assert english["entity"]["binary_sensor"]["windows_recommended"]["name"] == "Windows recommended"
    assert json.loads((_PKG / "translations/en.json").read_text(encoding="utf-8")) == english
    de = json.loads((_PKG / "translations/de.json").read_text(encoding="utf-8"))["entity"]["binary_sensor"]
    assert de["windows_recommended"]["name"] != "Windows recommended"  # really translated, not copied


def test_icon_follows_the_icon_translation_scheme_and_the_platform_is_registered() -> None:
    icons = json.loads((_PKG / "icons.json").read_text(encoding="utf-8"))["entity"]["binary_sensor"]
    assert icons["windows_recommended"] == {
        "default": "mdi:window-closed-variant",
        "state": {"on": "mdi:window-open-variant"},
    }
    from custom_components.climate_advisor import PLATFORMS

    assert "binary_sensor" in PLATFORMS and PLATFORMS == [
        "sensor",
        "binary_sensor",
        "switch",
        "time",
        "select",
        "number",
    ]  # Issue #1546: select; Issue #1915: number
    manifest = json.loads((_PKG / "manifest.json").read_text(encoding="utf-8"))
    from custom_components.climate_advisor.const import VERSION

    assert manifest["version"] == VERSION


def test_reason_codes_are_the_documented_machine_stable_set() -> None:
    assert WINDOWS_REASONS == (
        "cooler_outside",
        "free_heating",
        "humid_outside",
        "outdoor_air",  # Issue #1867
        "warming_outside",
        "too_cool",
        "none",
    )
