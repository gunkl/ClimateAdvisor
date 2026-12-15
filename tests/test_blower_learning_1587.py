"""Issue #1587 step 4: the blower balancing learning's pure rules (``blower_learning.py``).

Occupant story: Climate Advisor watches every time the furnace blower runs on its own and learns, per situation,
whether that evens out the rooms. Normal drift (the rooms evening out on their own) must not count as help; a run cut
by heating, cooling, a fire or a window must not count at all; five runs are needed before it says "helps" or "doesn't
help"; vacation results only fill a gap. Tests run while the home is away, at most one an hour and six a day.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.climate_advisor import blower_learning as bl

T0 = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def _s(minutes: float, spread: float | None, *, blower=False, hvac=False, windows=False, fire=False) -> bl.Sample:
    return bl.Sample(
        at=T0 + timedelta(minutes=minutes),
        spread_f=spread,
        blower=blower,
        hvac=hvac,
        windows_open=windows,
        fire=fire,
    )


CTX = bl.context_key(bl.SEASON_HEATING, False, bl.SINCE_LONGER)


def _feed(obs: bl.RunObserver, samples: list[bl.Sample], source=bl.SOURCE_OTHER, occ=bl.OCC_AWAY) -> list:
    out = []
    for sample in samples:
        out.extend(obs.observe(sample, context=CTX, source=source, occupancy=occ))
    return out


# --------------------------------------------------------------------------- situations


def test_since_buckets_and_keys():
    assert bl.since_bucket(5, after_run=True) == bl.SINCE_AFTER_RUN
    assert bl.since_bucket(None, after_run=False) == bl.SINCE_LONGER
    assert bl.since_bucket(29.9, after_run=False) == bl.SINCE_UNDER_30
    assert bl.since_bucket(30, after_run=False) == bl.SINCE_30_120
    assert bl.since_bucket(120, after_run=False) == bl.SINCE_30_120
    assert bl.since_bucket(121, after_run=False) == bl.SINCE_LONGER
    key = bl.context_key(bl.SEASON_COOLING, True, bl.SINCE_UNDER_30)
    assert key == "cooling|open|under_30"
    assert bl.parse_context_key(key) == ("cooling", "open", "under_30")
    assert bl.parse_context_key("cooling|ajar|under_30") is None
    assert bl.parse_context_key(3) is None
    assert len(bl.ALL_CONTEXTS) == 16 and len(set(bl.ALL_CONTEXTS)) == 16


def test_season_from_thermostat_then_last_run():
    assert bl.season_of("heat", "cool") == bl.SEASON_HEATING
    assert bl.season_of("cool", None) == bl.SEASON_COOLING
    assert bl.season_of("off", "cool") == bl.SEASON_COOLING
    assert bl.season_of("heat_cool", "heat") == bl.SEASON_HEATING
    assert bl.season_of("off", None) is None


# --------------------------------------------------------------------------- the spread


def test_spread_is_each_rooms_distance_from_main_plus_offset():
    rooms = [
        bl.RoomInput(temp_f=66.0, offset_f=-2.0, priority="normal", in_use=True, balancing=True),  # on target
        bl.RoomInput(temp_f=65.0, offset_f=0.0, priority="normal", in_use=True, balancing=True),  # 3 F cold
    ]
    assert bl.relative_spread_f(68.0, rooms, away=False) == pytest.approx(1.5)


def test_spread_rooms_counted_home_vs_away():
    rooms = [
        bl.RoomInput(temp_f=64.0, offset_f=0.0, priority="normal", in_use=False, balancing=True),
        bl.RoomInput(temp_f=68.0, offset_f=0.0, priority="normal", in_use=True, balancing=True),
        bl.RoomInput(temp_f=60.0, offset_f=0.0, priority="normal", in_use=True, balancing=False),
        bl.RoomInput(temp_f=None, offset_f=0.0, priority="normal", in_use=True, balancing=True),
    ]
    # home: only the in-use balancing room that reads (on target)
    assert bl.relative_spread_f(68.0, rooms, away=False) == pytest.approx(0.0)
    # away: every balancing room that reads, in use or not
    assert bl.relative_spread_f(68.0, rooms, away=True) == pytest.approx(2.0)
    assert bl.relative_spread_f(None, rooms, away=True) is None
    assert bl.relative_spread_f(68.0, [], away=True) is None


def test_spread_weights_priority():
    rooms = [
        bl.RoomInput(temp_f=64.0, offset_f=0.0, priority="high", in_use=True, balancing=True),  # 4 F off, weight 2
        bl.RoomInput(temp_f=68.0, offset_f=0.0, priority="low", in_use=True, balancing=True),  # on target, weight .5
    ]
    assert bl.relative_spread_f(68.0, rooms, away=False) == pytest.approx(8.0 / 2.5)


# --------------------------------------------------------------------------- measuring runs


def test_run_improvement_is_net_of_the_drift_before_it():
    obs = bl.RunObserver()
    # quiet stretch: the spread falls 0.2 F in 15 minutes on its own
    measured = _feed(
        obs,
        [
            _s(0, 3.0),
            _s(5, 2.95),
            _s(10, 2.9),
            _s(15, 2.8),
            _s(15.1, 2.8, blower=True),  # the blower starts
            _s(20, 2.4, blower=True),
            _s(30.1, 1.8, blower=False),  # stops after 15 min: the spread fell 1.0 F
        ],
    )
    assert len(measured) == 1
    m = measured[0]
    assert m.stretch == "before" and m.context == CTX
    assert m.start_spread_f == pytest.approx(2.8) and m.end_spread_f == pytest.approx(1.8)
    # drift over the 15 minutes before (0 -> 15 min): 0.2 F; improvement = 1.0 - 0.2
    assert m.drift_f == pytest.approx(0.2, abs=0.01)
    assert m.result.improvement_f == pytest.approx(0.8, abs=0.01)
    assert m.result.source == bl.SOURCE_OTHER and m.result.occupancy == bl.OCC_AWAY


def test_after_run_fan_is_matched_with_the_stretch_after_it():
    obs = bl.RunObserver()
    samples = [
        _s(0, 3.0, hvac=True),
        _s(10, 3.2, hvac=True),
        _s(10.1, 3.2, blower=True),  # heating stopped, its after-run fan runs alone
        _s(20.1, 2.2, blower=True),
        _s(20.2, 2.2),  # the fan stops after 10 min (fell 1.0 F)
    ]
    assert _feed(obs, samples, source=bl.SOURCE_AFTER_RUN) == []  # no quiet stretch before: waits for the one after
    assert _feed(obs, [_s(25, 2.15)]) == []
    measured = _feed(obs, [_s(30.3, 2.1)])  # 10 min of quiet after: the spread fell 0.1 F on its own
    assert len(measured) == 1
    assert measured[0].stretch == "after"
    assert measured[0].result.source == bl.SOURCE_AFTER_RUN
    assert measured[0].result.improvement_f == pytest.approx(0.9, abs=0.02)


@pytest.mark.parametrize(
    ("cut", "why"),
    [
        (_s(20, 2.0, blower=True, hvac=True), "heating"),
        (_s(20, 2.0, blower=True, fire=True), "fire"),
        (_s(20, 2.0, blower=True, windows=True), "window"),
    ],
)
def test_a_run_cut_by_heating_a_fire_or_a_window_is_not_counted(cut, why):
    obs = bl.RunObserver()
    measured = _feed(obs, [_s(0, 3.0), _s(10, 3.0), _s(15, 3.0), _s(15.1, 3.0, blower=True), cut, _s(30, 1.0)])
    assert measured == [], why
    assert obs.run is None


def test_short_runs_and_even_rooms_are_not_counted():
    obs = bl.RunObserver()
    assert _feed(obs, [_s(0, 3.0), _s(15, 3.0), _s(15.1, 3.0, blower=True), _s(18, 2.0)]) == []
    assert any("short run" in why for why in obs.dropped)
    obs = bl.RunObserver()
    assert _feed(obs, [_s(0, 0.3), _s(15, 0.3), _s(15.1, 0.3, blower=True), _s(30.1, 0.1)]) == []
    assert any("even" in why for why in obs.dropped)


def test_a_long_run_is_measured_over_its_first_30_minutes_once():
    obs = bl.RunObserver()
    samples = [_s(m, 4.0) for m in range(0, 61, 5)]
    samples += [_s(60.1, 4.0, blower=True)] + [_s(60 + m, 4.0 - m * 0.05, blower=True) for m in range(5, 61, 5)]
    measured = _feed(obs, samples)
    assert len(measured) == 1
    # measured at the first sample 30 minutes or more into the run (samples come every 5 minutes)
    assert bl.MAX_MEASURED_S <= measured[0].length_s < bl.MAX_MEASURED_S + 300
    assert obs.run is None
    # the blower keeps running: no second run opens until it stops
    assert _feed(obs, [_s(125, 1.0, blower=True)]) == []
    assert obs.run is None


def test_no_run_opens_on_the_first_sample_or_without_a_situation():
    obs = bl.RunObserver()
    assert obs.observe(_s(0, 3.0, blower=True), context=CTX, source="other", occupancy="away") == []
    assert obs.run is None
    obs = bl.RunObserver()
    obs.observe(_s(0, 3.0), context=None, source="other", occupancy="away")
    obs.observe(_s(1, 3.0, blower=True), context=None, source="other", occupancy="away")
    assert obs.run is None


def test_the_quiet_stretch_after_a_run_can_be_cut_or_too_late():
    run = [_s(0, 3.0, hvac=True), _s(10, 3.2, hvac=True), _s(10.1, 3.2, blower=True), _s(20.2, 2.2)]
    obs = bl.RunObserver()
    _feed(obs, run)
    assert _feed(obs, [_s(25, 2.1, hvac=True)]) == []  # heating cut the after-stretch
    assert "the quiet stretch after the run was cut" in obs.dropped
    obs = bl.RunObserver()
    _feed(obs, run)
    assert _feed(obs, [_s(25, 2.1, windows=True)]) == []  # a window opened
    assert obs.dropped
    obs = bl.RunObserver()
    _feed(obs, run)
    assert _feed(obs, [_s(60, 2.1)]) == []  # the next sample came far too late to match
    assert obs.dropped


def test_runs_without_an_end_reading_or_a_stretch_are_not_counted():
    obs = bl.RunObserver()
    _feed(obs, [_s(0, 3.0), _s(15, 3.0), _s(15.1, 3.0, blower=True)])
    assert _feed(obs, [_s(30.2, None)]) == []
    assert "no spread at the end" in obs.dropped
    # a long run with heating just before it: no quiet stretch before, still going: not counted
    obs = bl.RunObserver()
    samples = [_s(0, 4.0, hvac=True), _s(5, 4.0)] + [_s(5 + m, 4.0, blower=True) for m in range(1, 40, 5)]
    drops: list[str] = []
    for sample in samples:
        assert obs.observe(sample, context=CTX, source=bl.SOURCE_OTHER, occupancy=bl.OCC_AWAY) == []
        drops.extend(obs.dropped)
    assert "no quiet stretch before a run still going" in drops
    # old samples are dropped from the history
    assert all(s.at >= samples[-1].at - timedelta(seconds=bl.HISTORY_KEPT_S) for s in obs.history)
    obs = bl.RunObserver()
    _feed(obs, [_s(m, 3.0) for m in range(0, 300, 30)])
    assert len(obs.history) <= bl.HISTORY_KEPT_S // 1800 + 1


def test_a_stretch_with_no_reading_measures_nothing():
    obs = bl.RunObserver()
    measured = _feed(obs, [_s(0, 3.0), _s(10, 3.0), _s(15, None), _s(15.1, 3.0, blower=True), _s(30.2, 2.0)])
    assert measured == []


# --------------------------------------------------------------------------- verdicts


def _r(imp: float, occ=bl.OCC_AWAY, minutes=0) -> bl.RunResult:
    return bl.RunResult(at=T0 + timedelta(minutes=minutes), improvement_f=imp, source="trial", occupancy=occ)


def test_verdict_needs_five_runs_and_half_a_degree():
    assert bl.verdict_of([]).code == bl.VERDICT_UNKNOWN
    assert bl.verdict_of([_r(1.0)] * 4).code == bl.VERDICT_UNKNOWN
    assert bl.verdict_of([_r(0.5)] * 5).code == bl.VERDICT_HELPS
    assert bl.verdict_of([_r(0.49)] * 5).code == bl.VERDICT_NO_HELP
    assert bl.verdict_of([_r(-0.8)] * 6).code == bl.VERDICT_NO_HELP


def test_vacation_results_only_fill_a_gap():
    vacation = [_r(1.0, bl.OCC_VACATION, i) for i in range(5)]
    v = bl.verdict_of(vacation)
    assert v.code == bl.VERDICT_HELPS and v.vacation_only
    # one home/away result replaces them all: not enough runs yet
    v = bl.verdict_of([*vacation, _r(-1.0, bl.OCC_HOME, 10)])
    assert v.code == bl.VERDICT_UNKNOWN and v.runs == 1 and not v.vacation_only


def test_store_round_trip_caps_and_rejects_bad_data():
    store = bl.BlowerBalanceStore()
    for i in range(25):
        store.add(CTX, _r(0.1 * i, bl.OCC_AWAY, i))
    for i in range(3):
        store.add(CTX, _r(2.0, bl.OCC_VACATION, 100 + i))
    store.add("nonsense", _r(1.0))
    assert len([r for r in store.results[CTX] if r.occupancy == bl.OCC_AWAY]) == bl.RESULTS_KEPT
    assert "nonsense" not in store.results
    store.trial_day, store.trials_today, store.home_trials_today = "2026-01-15", 2, 1
    store.last_trial_at = T0
    store.last_hvac_mode, store.last_hvac_end = "heat", T0
    store.off_pending = "climate.hall"
    raw = store.to_state()
    assert raw["version"] == bl.STORE_VERSION
    back = bl.BlowerBalanceStore.from_state(raw)
    assert back.to_state() == raw
    assert bl.BlowerBalanceStore.from_state({"version": 99, "results": raw["results"]}).results == {}
    assert bl.BlowerBalanceStore.from_state("x").to_state() == bl.BlowerBalanceStore().to_state()
    junk = {
        "version": 1,
        "results": {CTX: [{"at": "bad"}, {"at": T0.isoformat(), "imp": "x", "src": "trial", "occ": "away"}], 3: []},
        "trials_today": -1,
        "last_hvac_mode": "fan",
        "off_pending": "switch.nope",
    }
    parsed = bl.BlowerBalanceStore.from_state(junk)
    assert parsed.results == {} and parsed.trials_today == 0
    assert parsed.last_hvac_mode is None and parsed.off_pending is None


def test_roll_day_resets_counts():
    store = bl.BlowerBalanceStore(trial_day="2026-01-14", trials_today=6, home_trials_today=3)
    store.roll_day("2026-01-14")
    assert store.trials_today == 6
    store.roll_day("2026-01-15")
    assert (store.trials_today, store.home_trials_today) == (0, 0)


def test_verdict_summary_lists_every_situation():
    store = bl.BlowerBalanceStore()
    for i in range(5):
        store.add(CTX, _r(1.0, minutes=i))
    summary = bl.verdict_summary(store)
    assert set(summary) == set(bl.ALL_CONTEXTS)
    assert summary[CTX] == {"verdict": "helps", "runs": 5, "mean_f": 1.0, "vacation_only": False}


# --------------------------------------------------------------------------- trial runs


def _inputs(**over) -> bl.TrialInputs:
    base = {
        "now": T0,
        "learning_on": True,
        "blower_usable": True,
        "automation_on": True,
        "occupancy": bl.OCC_AWAY,
        "away_since": T0 - timedelta(minutes=11),
        "trials_when_home": False,
        "in_sleep_window": False,
        "hvac_running": False,
        "blower_on": False,
        "hvac_idle_s": None,
        "fire": False,
        "blocked": None,
        "spread_f": 1.0,
        "context": CTX,
        "context_verdict": bl.Verdict(bl.VERDICT_UNKNOWN, 2, 0.3, False),
        "trials_today": 0,
        "home_trials_today": 0,
        "last_trial_at": None,
    }
    base.update(over)
    return bl.TrialInputs(**base)


def test_a_trial_starts_ten_minutes_after_leaving_with_a_one_degree_spread():
    assert bl.trial_refusal(_inputs()) is None
    assert bl.trial_refusal(_inputs(away_since=T0 - timedelta(minutes=9))) == "just left"
    assert bl.trial_refusal(_inputs(away_since=None)) == "just left"
    assert bl.trial_refusal(_inputs(spread_f=0.9)) == "rooms even enough"
    assert bl.trial_refusal(_inputs(spread_f=None)) == "rooms not read"
    assert bl.trial_refusal(_inputs(occupancy=bl.OCC_VACATION)) is None


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"learning_on": False}, "learning off"),
        ({"blower_usable": False}, "no forced-air thermostat with usable fan modes"),
        ({"automation_on": False}, "observe only"),
        ({"occupancy": bl.OCC_HOME}, "home"),
        ({"fire": True}, "fireplace burning"),
        ({"blocked": "humid-air guard"}, "humid-air guard"),
        ({"blocked": "outdoor air not suitable"}, "outdoor air not suitable"),
        ({"blocked": "HVAC fan restriction (x)"}, "HVAC fan restriction (x)"),
        ({"hvac_running": True}, "heating or cooling running"),
        ({"blower_on": True}, "blower already running"),
        ({"hvac_idle_s": 60.0}, "heating or cooling just stopped"),
        ({"trials_today": 6}, "daily limit"),
        ({"last_trial_at": T0 - timedelta(minutes=59)}, "a trial ran within the hour"),
        ({"context": None}, "season not known"),
        ({"context_verdict": bl.Verdict(bl.VERDICT_HELPS, 5, 1.0, False)}, "verdict known"),
        ({"context_verdict": bl.Verdict(bl.VERDICT_NO_HELP, 5, 0.0, False)}, "verdict known"),
    ],
)
def test_trial_refusals(over, why):
    assert bl.trial_refusal(_inputs(**over)) == why


def test_trial_gap_and_daily_limit_edges():
    assert bl.trial_refusal(_inputs(last_trial_at=T0 - timedelta(minutes=60))) is None
    assert bl.trial_refusal(_inputs(trials_today=5)) is None
    assert bl.trial_refusal(_inputs(hvac_idle_s=120.0)) is None


def test_vacation_only_verdict_is_retested_while_away_not_on_vacation():
    vac = bl.Verdict(bl.VERDICT_HELPS, 5, 1.0, True)
    assert bl.trial_refusal(_inputs(context_verdict=vac)) is None
    assert bl.trial_refusal(_inputs(context_verdict=vac, occupancy=bl.OCC_VACATION)) == "verdict known"


def test_trials_at_home_need_the_setting_two_degrees_and_awake_hours():
    home = {"occupancy": bl.OCC_HOME, "trials_when_home": True, "away_since": None}
    assert bl.trial_refusal(_inputs(**home, spread_f=2.0)) is None
    assert bl.trial_refusal(_inputs(**home, spread_f=1.9)) == "rooms even enough"
    assert bl.trial_refusal(_inputs(**home, spread_f=3.0, in_sleep_window=True)) == "sleep hours"
    assert bl.trial_refusal(_inputs(**home, spread_f=3.0, home_trials_today=3)) == "daily limit at home"
