"""Issue #1546 (part 2): each heat source learned on its own, and planning from the source in use.

Occupant story (#1350): a pellet boiler on radiators (Netatmo thermostat) and a Daikin split heat the same living room.
The owner's automations pick the source. Climate Advisor learns the house once and each source's own response: the
boiler's heating rate and after-heat, the split's heating and cooling rate. Pre-heat, the early turn-down before
bedtime, the time-of-use pre-heat and the chart follow the source in use, and a change of the selector re-plans them.
With Both, planning uses the slower source until enough time with both running has been seen.

Layers: the pure attribution / view / planning functions (``source_learning``), the store's round trip, the stepper
override (``prediction_engines``), and the real coordinator (attribution, the learning mask, planning per source and on
a switch, restart, one-thermostat zones unchanged). Also the part-1 review leftovers (the fire re-route target, the
fireplace listener on a forced-air second thermostat). Revert proofs are in the PR report.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor import (
    emitter_shadow,  # noqa: E402
    fireplace_live,  # noqa: E402
    v4_shadow,  # noqa: E402
)
from custom_components.climate_advisor import prediction_engines as pe  # noqa: E402
from custom_components.climate_advisor import source_learning as sl  # noqa: E402
from custom_components.climate_advisor.const import ENTRY_SCOPED_FILES, SOURCE_LEARNING_FILE  # noqa: E402
from custom_components.climate_advisor.source_learning_store import SourceLearningStore  # noqa: E402
from tests.test_heat_sources_1546 import (  # noqa: E402
    MAIN,
    NOW,
    SECOND,
    SPLIT_MODES,
    _coordinator,
    _run,
    _sp,
    _steer_engine,
)
from tools.sim_harness.build_coordinator import build_headless_coordinator  # noqa: E402
from tools.sim_harness.scenario_model import v4_model_from_spec  # noqa: E402

T0 = NOW.timestamp()
H = 3600.0


def _row(offset_s: float, **kw: Any) -> dict[str, Any]:
    ts = datetime.fromtimestamp(T0 + offset_s, tz=UTC).isoformat()
    return {"ts": ts, "indoor": kw.pop("indoor", 66.0), "outdoor": kw.pop("outdoor", 40.0), **kw}


def _model(q_h: float, q_c: float = 7.0, *, modes: dict[str, str] | None = None, tau_e: float | None = None) -> dict:
    model = v4_model_from_spec({"confidence": "ok", "house": {"a_o": 0.05, "q_h": q_h, "q_c": q_c, "c_mh": 0.15}})
    if modes is not None:
        model["fit"] = {**model.get("fit", {}), "modes": {m: {"grade": g} for m, g in modes.items()}}
    if tau_e is not None:
        model["house"] = {**model["house"], "tau_e": tau_e}
    return model


def _runs(*spans: tuple[str, float, float | None, str], since: float | None = None) -> sl.SourceRuns:
    runs = sl.SourceRuns(since=T0 - 10 * H if since is None else since, seen=T0 + 48 * H)
    for source, start, end, mode in spans:
        runs.runs[source].append([T0 + start, None if end is None else T0 + end, mode])
    return runs


def _masked(view: list[dict], i: int) -> bool:
    return "other_source" in (view[i].get("learn_excl") or [])


# ---------------------------------------------------------------------------------------------- attribution


def test_runs_record_each_source_alone_and_both_and_a_mode_change():
    runs = sl.SourceRuns()
    assert runs.observe(T0, {"main": "heat", "second": None}) is True
    assert runs.observe(T0 + 300, {"main": "heat", "second": None}) is False  # nothing new
    assert runs.observe(T0 + 600, {"main": "heat", "second": "heat"}) is True  # both run
    assert runs.observe(T0 + 900, {"main": None, "second": "cool"}) is True  # main stops, second switches mode
    assert runs.runs["main"] == [[T0, T0 + 900, "heat"]]
    assert runs.runs["second"] == [[T0 + 600, T0 + 900, "heat"], [T0 + 900, None, "cool"]]
    assert runs.running("second") == "cool" and runs.running("main") is None
    assert runs.since == T0 and runs.seen == T0 + 900
    runs.observe(T0 + 800, {"main": None, "second": None})  # a clock that went back never ends a run before it began
    assert runs.runs["second"][-1] == [T0 + 900, T0 + 900, "cool"]


def test_the_second_sources_view_masks_the_main_sources_heat_and_both_running():
    # main alone 0-1 h, second alone 2-3 h, both 4-5 h; forced air: no after-heat
    runs = _runs(("main", 0, H, "heat"), ("second", 2 * H, 3 * H, "heat"), ("main", 4 * H, 5 * H, "heat"))
    runs.runs["second"].append([T0 + 4 * H, T0 + 5 * H, "heat"])
    rows = [_row(t * H / 2) for t in range(12)]  # every 30 min, 0 .. 5.5 h
    tails = {"main": 0.0, "second": 0.0}
    second = sl.source_view(rows, runs, "second", tails=tails, now_ts=T0 + 6 * H)
    main = sl.source_view(rows, runs, "main", tails=tails, now_ts=T0 + 6 * H)
    assert [_masked(second, i) for i in range(12)] == [
        True,
        True,
        True,
        False,
        False,
        False,
        False,
        False,
        True,
        True,
        True,
        False,
    ]
    assert [_masked(main, i) for i in range(12)] == [
        False,
        False,
        False,
        False,
        True,
        True,
        True,
        False,
        True,
        True,
        True,
        False,
    ]
    assert rows[0] == _row(0)  # the rows themselves are never changed


def test_the_second_sources_own_mask_is_dropped_and_rows_before_recording_are_masked():
    runs = _runs(("second", 0, H, "heat"), since=T0 - H / 2)
    rows = [_row(-H, learn_excl=["second_source"]), _row(H / 2, learn_excl=["second_source", "recal"])]
    view = sl.source_view(rows, runs, "second", tails={"main": 0.0, "second": 0.0}, now_ts=T0 + 2 * H)
    assert _masked(view, 0)  # before the runs were recorded: nobody knows whose heat it was
    assert view[1]["learn_excl"] == ["recal"]  # its own heat is what it learns from; other reasons stay
    clean = sl.source_view([_row(H / 2, learn_excl=["second_source"])], runs, "second", tails={}, now_ts=T0 + 2 * H)
    assert "learn_excl" not in clean[0]


def test_after_a_switch_from_the_radiators_their_remaining_heat_is_not_credited_to_the_split():
    # the boiler on radiators heats until 2 h; the split takes over at 2 h (Second selected)
    runs = _runs(("main", 0, 2 * H, "heat"), ("second", 2 * H, 8 * H, "heat"))
    tail = sl.after_heat_s("radiators", 1.0)
    assert tail == 3 * H  # three emitter time constants
    rows = [_row(t * H) for t in range(9)]
    view = sl.source_view(rows, runs, "second", tails={"main": tail, "second": 0.0}, now_ts=T0 + 9 * H)
    assert [_masked(view, i) for i in range(9)] == [True, True, True, True, True, True, False, False, False]
    no_tail = sl.source_view(rows, runs, "second", tails={"main": 0.0, "second": 0.0}, now_ts=T0 + 9 * H)
    assert not _masked(no_tail, 3)  # without the after-heat the boiler's coast would teach the split


def test_after_heat_lengths():
    assert sl.after_heat_s("forced_air") == 0.0 and sl.after_heat_s(None) == 0.0
    assert sl.after_heat_s("radiators") == 3 * H  # the prior: 1 h time constant
    assert sl.after_heat_s("underfloor") == 9 * H
    assert sl.after_heat_s("underfloor", 8.0) == sl.AFTER_HEAT_MAX_S
    assert sl.after_heat_s("radiators", 0.1) == sl.AFTER_HEAT_MIN_S
    runs = _runs(("second", 0, H, "heat"))
    assert sl.after_heat_present(runs, "second", T0 + 2 * H, 3 * H) is True
    assert sl.after_heat_present(runs, "second", T0 + 5 * H, 3 * H) is False
    assert sl.after_heat_present(runs, "second", T0 + 2 * H, 0.0) is False
    assert sl.after_heat_present(_runs(("second", 0, H, "cool")), "second", T0 + 2 * H, 3 * H) is False


def test_runs_round_trip_close_an_open_run_at_the_last_observation_and_prune():
    runs = sl.SourceRuns()
    runs.observe(T0, {"main": "heat"})
    runs.observe(T0 + 600, {"main": "heat"})
    back = sl.SourceRuns.from_dict(json.loads(json.dumps(runs.to_dict())))
    assert back.runs["main"] == [[T0, T0 + 600, "heat"]]  # Home Assistant stopped: nothing inferred past the last seen
    bad = sl.SourceRuns.from_dict(
        {"runs": {"main": [[1, 0, "heat"], ["x", 2, "heat"], [1, 2, "dry"], 5]}, "since": "x"}
    )
    assert bad.runs["main"] == [] and bad.since is None
    assert sl.SourceRuns.from_dict(None).runs == {"main": [], "second": []}
    runs.prune(T0 + sl.RUNS_KEEP_S + 700)
    assert runs.runs["main"] == [] or runs.runs["main"][0][1] is None


# ---------------------------------------------------------------------------------------------- both running


def test_both_running_measures_the_combined_rate_and_counts_toward_the_threshold():
    spans = []
    rows = []
    for day in range(5):
        start = day * 24 * H
        spans += [("main", start, start + H + H / 2, "heat"), ("second", start, start + H + H / 2, "heat")]
        rows += [_row(start + k * 1800, indoor=64.0 + 1.5 * k, outdoor=40.0) for k in range(4)]
    runs = _runs(*spans)
    stats = sl.both_stats(rows, runs, "heat", k_passive=-0.05, now_ts=T0 + 6 * 24 * H)
    assert stats.runs == 5 and stats.hours == pytest.approx(7.5)
    # 3 F/h rise plus the leak (0.05 x the mean 26.25 F gap)
    assert stats.rate == pytest.approx(3.0 + 0.05 * 26.25)
    assert stats.learned is True
    assert sl.both_stats(rows, runs, "heat", k_passive=None, now_ts=T0 + 6 * 24 * H).rate is None
    assert sl.both_stats(rows, runs, "cool", k_passive=-0.05, now_ts=T0 + 6 * 24 * H).runs == 0
    four = sl.both_stats(rows[:16], _runs(*spans[:8]), "heat", k_passive=-0.05, now_ts=T0 + 6 * 24 * H)
    assert four.runs == 4 and four.learned is False  # BOTH_MIN_RUNS separate times are needed
    assert sl.BothStats.from_dict(stats.to_dict()) == sl.BothStats(5, 7.5, round(stats.rate, 3))
    assert sl.BothStats.from_dict({"runs": True, "hours": "x"}) == sl.BothStats()


def test_both_running_skips_rows_another_learning_reason_masks_and_short_overlaps():
    runs = _runs(("main", 0, 2 * H, "heat"), ("second", 0, 2 * H, "heat"), ("main", 5 * H, 5 * H + 600, "heat"))
    runs.runs["second"].append([T0 + 5 * H, T0 + 5 * H + 600, "heat"])
    rows = [_row(0, indoor=64.0), _row(H, indoor=99.0, learn_excl=["fireplace"]), _row(2 * H, indoor=68.0)]
    stats = sl.both_stats(rows, runs, "heat", k_passive=0.0, now_ts=T0 + 6 * H)
    assert stats.runs == 1 and stats.rate == pytest.approx(2.0)  # the fire row is left out; the 10-minute overlap too


# ---------------------------------------------------------------------------------------------- planning


def test_odd_stored_values_are_read_as_nothing_learned(tmp_path):
    assert sl.row_epoch({"ts": 5}) is None and sl.row_epoch({"ts": "garbage"}) is None
    assert sl.row_epoch({"ts": "2026-12-08T10:00:00"}) is None  # no offset: the time is unknown
    raw = {
        "since": T0,
        "seen": T0 + H,
        "runs": {
            "main": [[T0, T0 + 60, "heat"], "x", [T0, T0 + 60, "dry"], [T0 + 60, T0, "heat"], ["a", None, "heat"]],
            "second": "not a list",
        },
    }
    runs = sl.SourceRuns.from_dict(raw)
    assert runs.runs["main"] == [[T0, T0 + 60, "heat"]] and runs.runs["second"] == []
    assert sl.SourceRuns.from_dict({"since": T0, "runs": "x"}).runs["main"] == []
    assert sl.BothStats.from_dict("x") == sl.BothStats()
    assert sl.model_rates({"confidence": "ok", "house": "x"}) is None
    assert (
        sl.overlay_house({"house": {"q_h": 1.0}}, {"heat": ({"house": "x"}, 2.0)}, heat_tau_e=None)["house"]["q_h"]
        == 1.0
    )
    # both running in different modes is not "both running" in either
    mixed = _runs(("main", 0, 2 * H, "heat"), ("second", 0, 2 * H, "cool"))
    assert sl.both_stats([_row(t * 600) for t in range(13)], mixed, "heat", k_passive=None, now_ts=T0 + 3 * H).runs == 0
    # a store file whose sections have odd shapes keeps what it can
    store = SourceLearningStore(tmp_path, "e1")
    store._path.write_text('{"v": 1, "second": "x", "both": "x", "last_fit": 3}', encoding="utf-8")
    store.load()
    assert store.second_entity is None and store.last_fit is None and not any(store.models.values())


def test_after_heat_running_into_the_next_run_is_one_span():
    # the radiators stop at 1 h, their 3 h after-heat runs into their next run at 2 h: one masked span until 6 h
    runs = _runs(("main", 0, H, "heat"), ("main", 2 * H, 3 * H, "heat"))
    rows = [_row(t * H) for t in range(8)]
    view = sl.source_view(rows, runs, "second", tails={"main": 3 * H, "second": 0.0}, now_ts=T0 + 8 * H)
    assert [_masked(view, i) for i in range(8)] == [True] * 7 + [False]


def test_a_store_save_failure_is_reported_and_leaves_no_temp_file(tmp_path, monkeypatch):
    store = SourceLearningStore(tmp_path, "e1")
    store.dirty = True

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("os.replace", boom)
    assert store.save() is False and store.dirty is True
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


def test_one_source_in_use_is_planned_from_itself():
    rates = {"main": {"heating_rate_f_per_hour": 2.0}, "second": {"heating_rate_f_per_hour": 4.0}}
    assert sl.choose_planning(("main",), "heat", rates) == sl.PlanningChoice("main")
    assert sl.choose_planning(("second",), "heat", rates) == sl.PlanningChoice("second")
    assert sl.choose_planning((), "heat", rates) == sl.PlanningChoice(None)


def test_both_is_planned_from_the_slower_source_until_both_running_is_learned():
    rates = {"main": {"heating_rate_f_per_hour": 2.0}, "second": {"heating_rate_f_per_hour": 4.0}}
    assert sl.choose_planning(("main", "second"), "heat", rates) == sl.PlanningChoice("main", "slower")
    flipped = {"main": rates["second"], "second": rates["main"]}
    assert sl.choose_planning(("main", "second"), "heat", flipped) == sl.PlanningChoice("second", "slower")
    unknown = {"main": rates["main"], "second": None}
    assert sl.choose_planning(("main", "second"), "heat", unknown).source == "second"  # waits for the unlearned one
    thin = sl.BothStats(runs=4, hours=10.0, rate=5.0)
    assert sl.choose_planning(("main", "second"), "heat", rates, thin).basis == "slower"
    learned = sl.BothStats(runs=5, hours=6.0, rate=5.0)
    choice = sl.choose_planning(("main", "second"), "heat", rates, learned)
    assert choice == sl.PlanningChoice("main", "combined", 2.5)  # 5 F/h measured, the slower's 2 F/h x 2.5
    huge = sl.BothStats(runs=5, hours=6.0, rate=50.0)
    assert sl.choose_planning(("main", "second"), "heat", rates, huge).scale == pytest.approx(3.0)  # at most the sum
    tiny = sl.BothStats(runs=5, hours=6.0, rate=1.0)
    assert sl.choose_planning(("main", "second"), "heat", rates, tiny).scale == pytest.approx(
        2.0
    )  # at least the faster


def test_model_rates_grades_and_overlays():
    model = _model(12.0, modes={"heat": "ok", "cool": "unseen"})
    rates = sl.model_rates(model)
    assert rates is not None and rates["heating_rate_f_per_hour"] > 0
    assert sl.mode_learned(model, "heat") and not sl.mode_learned(model, "cool")
    assert sl.mode_learned(_model(12.0), "cool")  # a model without per-mode grades counts as learned
    assert sl.model_rates({**model, "confidence": "none"}) is None and sl.model_rates(None) is None
    assert sl.model_rates({"confidence": "ok", "house": {"a_o": 1}}) is None
    base = {"k_active_heat": 1.0, "heating_rate_f_per_hour": 1.0, "k_passive": -0.05}
    over = sl.overlay_rates(base, "heat", rates, 2.0)
    assert over["k_active_heat"] == pytest.approx(rates["k_active_heat"] * 2.0) and over["k_passive"] == -0.05
    blank = sl.overlay_rates(base, "heat", None)
    assert blank["k_active_heat"] is None and blank["heating_rate_f_per_hour"] is None
    house = sl.overlay_house(_model(5.0, tau_e=2.0), {"heat": (model, 1.0)}, heat_tau_e=0.05)
    assert house["house"]["q_h"] == 12.0 and house["house"]["tau_e"] == 0.05
    assert sl.model_tau_e(_model(5.0, tau_e=2.0)) == 2.0 and sl.model_tau_e(None) is None
    assert sl.mode_rate(None, "heat") is None and sl.mode_rate({"cooling_rate_f_per_hour": 0}, "cool") is None


def test_the_stepper_takes_the_planning_sources_gain_and_after_heat():
    source = type("S", (), {})()
    source.v4 = type("P", (), {"store": type("V", (), {"v4_model": _model(7.0)})()})()
    plain = pe.control_stepper(source, {"primary_engine": "v4"})
    assert plain is not None and plain.heat_gain == 7.0 and plain.step_heat is None
    same = pe.control_stepper(source, {"primary_engine": "v4"}, gains=None, heat_tau_e=None)
    assert same is not None and (same.heat_gain, same.cool_gain) == (plain.heat_gain, plain.cool_gain)
    split = pe.control_stepper(source, {"primary_engine": "v4"}, gains={"heat": 12.0, "cool": 9.0})
    assert split is not None and (split.heat_gain, split.cool_gain) == (12.0, 9.0)
    radiators = pe.control_stepper(source, {"primary_engine": "v4"}, gains={"heat": 6.0}, heat_tau_e=1.5)
    assert radiators is not None and radiators.step_heat is not None and radiators.coast is not None
    assert pe.control_state(source, {"primary_engine": "v4"}) is source.v4.store.v4_model
    assert pe.control_state(source, {"primary_engine": "v3"}) is None


# ---------------------------------------------------------------------------------------------- the store


def test_the_store_keeps_both_models_across_a_restart_and_drops_another_thermostats(tmp_path):
    assert SOURCE_LEARNING_FILE in ENTRY_SCOPED_FILES  # deleted with the zone
    store = SourceLearningStore(tmp_path, "abc")
    assert store.adopt_second(SECOND, T0) is False
    store.models["v4"] = _model(12.0)
    store.runs.observe(T0, {"second": "heat"})
    store.both["heat"] = sl.BothStats(2, 3.0, 4.0)
    store.last_fit = {"ok": True}
    assert store.save() is True
    assert store.path.name == "climate_advisor_sources_abc.json"
    back = SourceLearningStore(tmp_path, "abc")
    back.load()
    assert back.second_entity == SECOND and back.models["v4"] == store.models["v4"]
    assert back.runs.runs["second"] == [[T0, T0, "heat"]] and back.both["heat"] == sl.BothStats(2, 3.0, 4.0)
    assert back.adopt_second(SECOND, T0) is False and back.models["v4"] is not None
    assert (
        back.adopt_second("climate.other", T0 + H) is True and back.models["v4"] is None
    )  # never another thermostat's
    # another thermostat starts afresh: its predecessor's runs are not its own and nothing before now is attributed
    assert back.runs.runs["second"] == [] and back.runs.since == T0 + H and back.dirty is True
    corrupt = tmp_path / "climate_advisor_sources_bad.json"
    corrupt.write_text("{nope", encoding="utf-8")
    broken = SourceLearningStore(tmp_path, "bad")
    broken.load()
    assert broken.models == {"v4": None, "emitter": None}
    (tmp_path / "climate_advisor_sources_list.json").write_text("[]", encoding="utf-8")
    odd = SourceLearningStore(tmp_path, "list")
    odd.load()
    assert odd.second_entity is None
    missing = SourceLearningStore(tmp_path / "nowhere", "x")
    missing.load()
    assert missing.save() is False


# ---------------------------------------------------------------------------------------------- the coordinator


def _with_models(coord, *, main: dict | None, second: dict | None, kind: str = "v4") -> None:
    coord.config.setdefault("primary_engine", "v4")
    coord.v4.store.v4_model = main
    store = coord.source_learning.store
    store.adopt_second(SECOND, T0)
    store.models[kind] = second


def _heat_rate(coord) -> float | None:
    return coord.predictions.control_thermal_model({}).get("heating_rate_f_per_hour")


def test_a_one_thermostat_zone_is_unchanged():
    coord, hass, scheduler, _ = build_headless_coordinator(
        config={"fan_mode": "disabled", "primary_engine": "v4"},
        climate_entity=MAIN,
        start_time=NOW,
        skip_startup_coalesce=True,
    )
    coord.v4.store.v4_model = _model(7.0)
    assert coord.source_learning._active_store() is None and coord.source_learning.status() is None
    assert coord.predictions.control_thermal_model({"x": 1}) == pe.control_model(coord, coord.config, {"x": 1})
    plain = coord.predictions.control_house_stepper()
    assert plain is not None and plain.heat_gain == 7.0
    coord.source_learning.observe(NOW)
    assert coord.source_learning.store.runs.since is None  # nothing recorded, no file
    assert coord.sources.chart_entity() == MAIN


def test_old_single_model_files_load_as_the_main_source():
    # a zone that had only the main source's models: with Main selected, planning is exactly the main model's
    coord, hass, scheduler, _ = _coordinator(selection="main", main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(7.0), second=None)
    assert coord.predictions.control_thermal_model({}) == pe.control_model(coord, coord.config, {})
    stepper = coord.predictions.control_house_stepper()
    assert stepper is not None and stepper.heat_gain == 7.0
    assert coord.v4.store.v4_model["house"]["q_h"] == 7.0  # the main source's file is the main source's model


def test_planning_follows_the_selected_source_and_a_switch_re_plans(monkeypatch):
    coord, hass, scheduler, _ = _coordinator(selection="main", main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(5.0), second=_model(12.0))
    main_rate = _heat_rate(coord)
    with scheduler.installed():
        coord.sources.apply_heat_source("second")
    second_rate = _heat_rate(coord)
    assert second_rate is not None and main_rate is not None and second_rate > main_rate * 2
    assert (
        coord.predictions.control_house_stepper().heat_gain == 12.0
    )  # the lead's house model carries the split's gain
    plan = coord.source_learning._planning()
    assert plan["heat"] == sl.PlanningChoice("second") and plan["cool"] == sl.PlanningChoice("second")
    calls: list[str] = []
    monkeypatch.setattr(
        coord.automation_engine.radiator,
        "reconcile_stop_early",
        lambda now, **kw: calls.append(f"stop {kw}") or "kept",
    )
    with scheduler.installed():
        coord.sources.apply_heat_source("main")
    assert calls == [
        "stop {'source_changed': True}"
    ]  # the early turn-down is re-evaluated for the new source, like a bedtime change
    assert _heat_rate(coord) == main_rate
    # the chart follows the source in use: the split's gain on the main source's house
    with scheduler.installed():
        coord.sources.apply_heat_source("second")
    chart = coord.source_learning._planning_model(coord.v4.store.v4_model)
    assert chart["house"]["q_h"] == 12.0 and chart["house"]["a_o"] == coord.v4.store.v4_model["house"]["a_o"]


def test_cooling_is_planned_from_the_split_even_with_the_boiler_selected():
    coord, hass, scheduler, _ = _coordinator(selection="main", main_modes=["off", "heat"])
    _with_models(coord, main=_model(5.0), second=_model(12.0, q_c=11.0))
    plan = coord.source_learning._planning()
    assert plan["heat"].source == "main" and plan["cool"].source == "second"
    rates = coord.predictions.control_thermal_model({})
    assert rates["cooling_rate_f_per_hour"] == sl.model_rates(_model(12.0, q_c=11.0))["cooling_rate_f_per_hour"]


def test_a_source_that_has_not_learned_its_mode_plans_on_the_defaults():
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(5.0), second=_model(12.0, 9.0, modes={"heat": "unseen", "cool": "ok"}))
    model = coord.predictions.control_thermal_model({})
    assert model["heating_rate_f_per_hour"] is None and model["k_active_heat"] is None  # still learning: the defaults
    assert model["cooling_rate_f_per_hour"] is not None
    # per mode: the house model stays for cooling (the split's own gain); heating has none, so its lead time falls
    # back to the formula on the starting values, never the boiler's gain
    stepper = coord.predictions.control_house_stepper()
    assert stepper is not None and stepper.heat_gain == 0.0 and stepper.cool_gain == 9.0
    from custom_components.climate_advisor.thermal_lead_time import stepper_lead_minutes  # noqa: PLC0415

    def lead(cooling: bool) -> float | None:
        return stepper_lead_minutes(
            stepper,
            start_temp=70.0 if cooling else 64.0,
            target_temp=67.0,
            cooling=cooling,
            outdoor_at=lambda _t: 50.0,
            start_ts=NOW,
        )

    assert lead(False) is None and lead(True) is not None
    chart = coord.source_learning._planning_model(coord.v4.store.v4_model)
    assert chart["house"]["q_h"] == 5.0  # the chart keeps the main source's heating line until the split learns


def test_both_is_planned_from_the_slower_source_then_the_combined_effect():
    coord, hass, scheduler, _ = _coordinator(selection="both", main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(5.0), second=_model(12.0))
    assert coord.source_learning._planning()["heat"] == sl.PlanningChoice("main", "slower")
    slow = _heat_rate(coord)
    assert slow == pe.control_model(coord, coord.config, {})["heating_rate_f_per_hour"]
    main_r = slow
    second_r = sl.model_rates(_model(12.0))["heating_rate_f_per_hour"]
    coord.source_learning.store.both["heat"] = sl.BothStats(runs=5, hours=6.0, rate=main_r + second_r - 1.0)
    choice = coord.source_learning._planning()["heat"]
    assert choice.basis == "combined" and choice.source == "main"
    assert _heat_rate(coord) == pytest.approx(main_r + second_r - 1.0, abs=0.02)
    assert coord.predictions.control_house_stepper().heat_gain == pytest.approx(5.0 * choice.scale)


def test_attribution_and_the_mask_with_a_radiator_second_source():
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat", sec_attrs={"hvac_action": "heating"})
    coord.config["second_heating_system"] = "radiators"
    with scheduler.installed():
        coord.source_learning.observe(scheduler.now())
        assert coord.source_learning.store.runs.running("second") == "heat"
        assert "second_source" in coord.learning_pause.exclusion()
        hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle"})
        scheduler.advance_by(1)
        assert coord.source_learning.store.runs.running("second") is None
        # its stored heat keeps the main source's learning masked for three time constants (the 1 h prior)
        assert "second_source" in coord.learning_pause.exclusion()
        scheduler.advance_by(int(2.9 * H))
        assert "second_source" in coord.learning_pause.exclusion()
        scheduler.advance_by(int(0.2 * H))
        assert "second_source" not in coord.learning_pause.exclusion()
    coord.config["second_heating_system"] = "forced_air"
    assert coord.source_learning._tails()["second"] == 0.0


def test_an_auto_reporting_source_is_credited_by_the_selector_and_the_last_command():
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat", sec_attrs={"hvac_action": "auto"})
    router = coord.automation_engine.source_router
    router.note_sent(SECOND, "heat", scheduler.now())
    with scheduler.installed():
        coord.source_learning.observe(scheduler.now())
    assert coord.source_learning.store.runs.running("second") == "heat"
    router.note_sent(SECOND, "cool", scheduler.now())  # the last command decides, not the zone's job
    with scheduler.installed():
        coord.source_learning.observe(scheduler.now() + timedelta(minutes=2))
    assert coord.source_learning.store.runs.running("second") == "cool"
    router.note_sent(SECOND, "off", scheduler.now())
    with scheduler.installed():
        coord.source_learning.observe(scheduler.now() + timedelta(minutes=5))
    assert coord.source_learning.store.runs.running("second") is None
    assert coord.source_learning._run_mode(router, MAIN) is None


def test_switching_never_overwrites_either_model():
    coord, hass, scheduler, _ = _coordinator(selection="main", main_modes=SPLIT_MODES)
    main_model, second_model = _model(5.0), _model(12.0)
    _with_models(coord, main=main_model, second=second_model)
    for option in ("second", "both", "main", "second"):
        with scheduler.installed():
            coord.sources.apply_heat_source(option)
            scheduler.advance_by(5)
    assert coord.v4.store.v4_model is main_model and coord.source_learning.store.models["v4"] is second_model


def test_the_second_sources_fit_trains_on_its_own_view_and_stores_apart(monkeypatch):
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(5.0), second=None)
    store = coord.source_learning.store
    store.runs = _runs(("main", -4 * H, -3 * H, "heat"), ("second", -2 * H, -H, "heat"), since=T0 - 5 * H)
    coord.chart.log._entries = [
        _row(-3.5 * H, hvac="heating"),
        _row(-1.5 * H, hvac="heating", learn_excl=["second_source"]),
    ]
    seen: dict[str, Any] = {}

    async def fake_job(job, payload_fn, _timeout):
        payload = payload_fn()
        seen["job"], seen["payload"] = job, payload
        return _model(12.0), 1.0, "fit ok"

    monkeypatch.setattr(coord, "_process_job", fake_job)
    monkeypatch.setattr(v4_shadow, "predictor_available", lambda: True)
    with scheduler.installed():
        assert coord.source_learning.start_fit("first") is True
        scheduler.advance_by(5)
    assert seen["job"] == "v4_fit" and seen["payload"]["climate_entity"] == SECOND
    rows = seen["payload"]["chart_entries"]
    assert "other_source" in rows[0]["learn_excl"] and "learn_excl" not in rows[1]
    assert store.models["v4"]["house"]["q_h"] == 12.0 and coord.v4.store.v4_model["house"]["q_h"] == 5.0
    assert store.last_fit["ok"] is True and store.last_fit["kind"] == "v4"

    # an unusable refit keeps the model in use
    async def none_job(job, payload_fn, _timeout):
        payload_fn()
        return {**_model(1.0), "confidence": "none"}, 1.0, "thin"

    monkeypatch.setattr(coord, "_process_job", none_job)
    with scheduler.installed():
        assert coord.source_learning.start_fit("nightly") is True
        scheduler.advance_by(5)
    assert store.models["v4"]["house"]["q_h"] == 12.0 and store.last_fit.get("unusable") is True
    # a radiator second source learns the radiator / underfloor model
    coord.config["second_heating_system"] = "underfloor"
    monkeypatch.setattr(coord, "_process_job", fake_job)
    with scheduler.installed():
        assert coord.source_learning.start_fit("nightly") is True
        scheduler.advance_by(5)
    assert seen["job"] == "emitter_fit" and seen["payload"]["heating_system"] == "underfloor"
    assert store.models["emitter"] is not None and store.models["v4"]["house"]["q_h"] == 12.0


def test_a_failed_fit_keeps_the_model_and_a_blocked_or_running_fit_does_not_start(monkeypatch):
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(5.0), second=_model(12.0))

    async def boom(job, payload_fn, _timeout):
        raise RuntimeError("worker died")

    monkeypatch.setattr(coord, "_process_job", boom)
    monkeypatch.setattr(v4_shadow, "predictor_available", lambda: True)
    with scheduler.installed():
        assert coord.source_learning.start_fit("nightly") is True
        scheduler.advance_by(5)
    assert coord.source_learning.store.models["v4"]["house"]["q_h"] == 12.0
    assert coord.source_learning.store.last_fit["ok"] is False
    coord.source_learning._fit_running = True
    assert coord.source_learning.start_fit("nightly") is False
    coord.source_learning._fit_running = False
    monkeypatch.setattr(coord.learning_pause, "fits_blocked", lambda: True)
    assert coord.source_learning.start_fit("nightly") is False


def test_restart_keeps_both_models_and_the_run_history(tmp_path):
    def build():
        return build_headless_coordinator(
            config={"fan_mode": "disabled", "second_climate_entity": SECOND, "primary_engine": "v4"},
            climate_entity=MAIN,
            climate_attributes={"hvac_modes": SPLIT_MODES},
            start_time=NOW,
            skip_startup_coalesce=True,
            config_dir=str(tmp_path),
        )

    coord, hass, scheduler, _ = build()
    store = coord.source_learning.store
    store.adopt_second(SECOND, T0)
    store.models["v4"] = _model(12.0)
    store.runs.observe(T0, {"second": "heat"})
    with scheduler.installed():
        asyncio.run(coord.source_learning.async_flush())
    again, hass2, scheduler2, _ = build()
    with scheduler2.installed():
        asyncio.run(again.source_learning.async_load())
    assert again.source_learning.store.models["v4"]["house"]["q_h"] == 12.0
    assert again.source_learning.store.runs.runs["second"][0][0] == T0
    assert (
        again.source_learning.store.runs.running("second") is None
    )  # closed at the last observation, nothing inferred


def test_the_debug_view_and_the_planning_log(caplog):
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(5.0), second=_model(12.0, modes={"heat": "ok", "cool": "unseen"}))
    status = coord.source_learning.status()
    assert status["second_model"] == "v4" and status["second_learned"] == ["heat"]
    assert status["planning"]["heat"] == {"source": "second", "basis": "in_use", "scale": 1.0}
    assert status["both_needed"] == {"runs": sl.BOTH_MIN_RUNS, "hours": sl.BOTH_MIN_HOURS}
    assert "heat_source_learning" in coord.debug.state()
    # Issue #1983: setup may already have logged the planning source (the second thermostat reports after setup, so
    # the main one is held for it meanwhile and planning already follows it); start from a clean log memory
    coord.source_learning._planning_logged.clear()
    with caplog.at_level("INFO"):
        coord.source_learning.note_planning()
        coord.source_learning.note_planning()
    lines = [r.message for r in caplog.records if "is planned from" in r.message]
    assert len(lines) == 2  # one per mode, once


def test_the_learning_cycle_starts_the_first_fit_and_saves(monkeypatch):
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    started: list[str] = []
    monkeypatch.setattr(coord.source_learning, "start_fit", lambda reason: started.append(reason) or True)
    saved: list[bool] = []
    monkeypatch.setattr(coord.source_learning.store, "write", lambda data: saved.append(True) or True)
    coord.source_learning.store.dirty = True  # a run was recorded since the last save
    with scheduler.installed():
        asyncio.run(coord.source_learning.async_cycle())
    assert started == ["first"] and saved == [True]
    coord.source_learning._last_fit_attempt = None
    coord.source_learning.store.models["v4"] = {**_model(1.0), "confidence": "none"}
    with scheduler.installed():
        asyncio.run(coord.source_learning.async_cycle())
    assert started == ["first", "retry"]


# ---------------------------------------------------------------------------------------------- part-1 leftovers


def _fire_reroute(*, sleep: bool) -> tuple[list[float], float]:
    engine, hass, scheduler = _steer_engine(selection="main", main_loc="thermostat", second_loc="thermostat")
    # Issue #1892: the fire hold is a per-zone option (default off); this test covers the hold
    engine.config.update({"setback_heat": 62.0, "sleep_heat": 60.0, "comfort_heat": 68.0, "fireplace_heat_hold": True})
    if sleep:
        engine.config.update({"sleep_time": "09:00", "wake_time": "11:00"})  # NOW (10:00) is inside the sleep window
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))  # the main leads the heating job
    engine.set_fireplace_state(lock=True, circulating=False)
    router = engine.source_router
    assert router.lead == MAIN and router.job == "heat"
    hass.states.async_set(MAIN, "off", {"hvac_modes": SPLIT_MODES, "temperature": 70.0})
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 70.0})
    # the job is heating, no source shows it and no target is remembered
    engine._pending_setpoint_target = engine._remote_target_f = None
    engine.config["heat_source"] = "second"
    n = len(hass.action_log)
    _run(scheduler, engine.reroute_heat_sources(why="test"))
    return _sp(hass, SECOND, n), engine._fireplace_heat_cap_f()


def test_a_re_route_during_a_fire_heats_to_the_fire_bands_floor_never_more():
    during_sleep, cap = _fire_reroute(sleep=True)
    assert cap == 62.0
    assert during_sleep == [60.0], "the fire made the re-route heat above the sleep floor"
    by_day, _cap = _fire_reroute(sleep=False)
    assert by_day == [62.0], "the re-route during a fire left the split at its own setpoint"


def test_the_fireplace_listener_watches_a_forced_air_second_thermostat(monkeypatch):
    coord, hass, scheduler, _ = _coordinator(selection="main")
    coord.config.update({"heating_system": "radiators", "second_heating_system": "forced_air"})
    monkeypatch.setattr(coord.fireplace, "_entity", lambda: "binary_sensor.fire")
    subscribed: list[list[str]] = []

    def track(hass_, entities, action):
        subscribed.append(list(entities))
        return lambda: None

    with scheduler.installed():  # the scheduler installs its own tracker: patch inside it
        monkeypatch.setattr(fireplace_live, "async_track_state_change_event", track)
        asyncio.run(coord.fireplace.async_start())
    assert subscribed and SECOND in subscribed[-1] and MAIN in subscribed[-1]
    coord.config["second_heating_system"] = "radiators"
    with scheduler.installed():
        monkeypatch.setattr(fireplace_live, "async_track_state_change_event", track)
        asyncio.run(coord.fireplace.async_start())
    assert SECOND not in subscribed[-1]


# ---------------------------------------------------------------------------------------------- review round 1


def test_a_source_change_ends_a_started_early_turn_down_the_new_source_cannot_carry():
    # the boiler on radiators started the turn-down an hour before bedtime; the user switches to the forced-air split
    coord, hass, scheduler, _ = _coordinator(selection="main", main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(5.0), second=_model(12.0))
    engine = coord.automation_engine
    with scheduler.installed():
        engine.radiator._stop_early_until = scheduler.now() + timedelta(minutes=60)
        assert engine.radiator.stop_early_active(scheduler.now())
        coord.sources.apply_heat_source("second")
    assert (
        engine.radiator._stop_early_until is None
    )  # the split stores no heat: the day band holds the room until bedtime
    # a bedtime change alone still keeps it (Issue #890 unchanged)
    with scheduler.installed():
        engine.radiator._stop_early_until = scheduler.now() + timedelta(minutes=60)
        assert engine.radiator.reconcile_stop_early(scheduler.now()) == "kept"


def test_the_early_turn_down_stays_when_the_new_source_still_carries_the_room(monkeypatch):
    from custom_components.climate_advisor import radiator_stop  # noqa: PLC0415

    coord, hass, scheduler, _ = _coordinator(selection="main", main_modes=SPLIT_MODES)
    engine = coord.automation_engine
    now = scheduler.now()
    engine.radiator._stop_early_until = now + timedelta(minutes=60)
    engine._current_classification = object()
    monkeypatch.setattr(engine, "_control_stepper", lambda: SimpleNamespace(step_heat=lambda *a: a))
    monkeypatch.setattr(engine, "_get_indoor_temp_f", lambda: 68.0)
    monkeypatch.setattr(radiator_stop, "select_comfort_band", lambda *a, **k: SimpleNamespace(floor=68.0))
    coast: list[float] = [90.0]
    monkeypatch.setattr(radiator_stop, "emitter_stop_early_minutes", lambda *a, **k: coast[0])
    assert (
        engine.radiator.reconcile_stop_early(now, source_changed=True) == "kept"
    )  # 90 min of after-heat for 60 min left
    coast[0] = 30.0
    assert (
        engine.radiator.reconcile_stop_early(now, source_changed=True) == "restarted"
    )  # too short: the day band returns
    assert engine.radiator._stop_early_until is None


def _display_setup(monkeypatch, *, emitter: bool):
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    if emitter:
        coord.config["heating_system"] = "radiators"
    main = _model(5.0, tau_e=1.0) if emitter else _model(5.0)
    _with_models(coord, main=main, second=_model(12.0))
    if emitter:
        coord.emitter.store.model = main
    now = scheduler.now()
    coord._current_classification = None
    monkeypatch.setattr(coord.chart.log, "last_entry", lambda: {"ts": now.isoformat(), "outdoor": 40.0})
    monkeypatch.setattr(
        coord.v4,
        "prediction_inputs",
        lambda now_, row, model_dict, week=False: {
            "model_dict": model_dict,
            "inputs": [object()],
            "readings": {},
            "sample_fields": {},
            "hvac_action_now": None,
            "run_elapsed_min": None,
            "ca_sleep_node": None,
            "ca_main_node": None,
            "ca_sleep_time": None,
            "ca_wake_time": None,
        },
    )
    recorded: list[Any] = []
    archive = coord.emitter.archive if emitter else coord.v4.archive
    monkeypatch.setattr(archive, "record", lambda at, predictions, node: recorded.append(predictions) or 1)
    monkeypatch.setattr(archive, "save", lambda: True)
    return coord, scheduler, recorded


def test_the_main_v4_files_keep_the_main_model_while_the_chart_follows_the_split(monkeypatch):
    coord, scheduler, recorded = _display_setup(monkeypatch, emitter=False)

    def run_cycle(**kw):
        q_h = kw["model_dict"]["house"]["q_h"]
        return [q_h], q_h  # predictions and the mass state, marked with the model they came from

    monkeypatch.setattr(v4_shadow, "run_cycle", run_cycle)
    monkeypatch.setattr(v4_shadow, "chart_extras", lambda **kw: ([], {}))
    monkeypatch.setattr(coord.v4.store, "save", lambda: True)
    coord.v4.store.night_validation = {}
    with scheduler.installed():
        asyncio.run(coord.v4._shadow_cycle_impl())
    assert coord.v4.store.v4_mass_f == 5.0 and recorded == [[5.0]]  # the main source's mass state and archive
    assert coord.v4.last_future["predictions"] == [12.0]  # the chart / Next 24 hours: the split's forecast


def test_the_main_radiator_files_keep_the_main_model_while_the_chart_follows_the_split(monkeypatch):
    coord, scheduler, recorded = _display_setup(monkeypatch, emitter=True)

    def run_cycle(**kw):
        q_h = kw["model_dict"]["house"]["q_h"]
        return [q_h], q_h, q_h  # predictions, mass and emitter filter states

    monkeypatch.setattr(emitter_shadow, "run_cycle", run_cycle)
    monkeypatch.setattr(coord.emitter, "_refresh_scores", lambda now: asyncio.sleep(0))
    monkeypatch.setattr(coord.emitter.store, "save", lambda: True)
    with scheduler.installed():
        asyncio.run(coord.emitter._shadow_cycle_impl())
    store = coord.emitter.store
    assert store.mass_f == 5.0 and store.emitter_f == 5.0 and recorded == [[5.0]]
    assert coord.emitter.last_future["predictions"] == [12.0]


def test_the_operation_timeline_steps_the_source_in_use(monkeypatch):
    from tests.test_debug_pane_words import _mild_day  # noqa: PLC0415

    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(5.0), second=_model(12.0))
    with scheduler.installed():
        snap = coord.timeline._snapshot(_mild_day())
    assert snap.house_stepper is not None and snap.house_stepper.heat_gain == 12.0


def test_the_chart_row_setpoint_is_the_running_sources_and_the_display_hold_reads_one_thermostat():
    coord, hass, scheduler, _ = _coordinator(selection="main", main_modes=SPLIT_MODES)
    with scheduler.installed():
        hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 64.0, "hvac_action": "idle"})
        hass.states.async_set(
            SECOND, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 71.0, "hvac_action": "heating"}
        )
        scheduler.advance_by(1)
    assert coord.sources.chart_entity() == SECOND and coord.chart.setpoint() == 71.0  # the row's run is the split's
    lead = coord._control_climate_entity()
    assert lead == MAIN
    coord._automation_enabled = False  # observe-only: the display holds the lead's own mode and setpoint
    assert coord.target_band.observed_thermostat() == ("heat", 64.0)


def test_rows_from_a_recording_gap_are_not_attributed_to_the_second_source():
    runs = sl.SourceRuns()
    runs.observe(T0, {"main": None, "second": None})
    runs.observe(T0 + 300, {"main": None, "second": None})
    assert runs.gaps == []
    runs.observe(T0 + 6 * H, {"main": None, "second": "heat"})  # an older version ran, or the thermostat was removed
    assert runs.gaps == [[T0 + 300, T0 + 6 * H]]
    rows = [_row(H), _row(7 * H)]
    view = sl.source_view(rows, runs, "second", tails={}, now_ts=T0 + 8 * H)
    assert _masked(view, 0) and not _masked(view, 1)
    back = sl.SourceRuns.from_dict(runs.to_dict())
    assert back.gaps == runs.gaps
    odd = sl.SourceRuns.from_dict({"gaps": [[1.0, 2.0], [3.0, 1.0], "x", [None, 4.0]]})
    assert odd.gaps == [[1.0, 2.0]]


def test_history_dropped_by_the_caps_moves_the_start_of_attribution(monkeypatch):
    monkeypatch.setattr(sl, "RUNS_MAX_PER_SOURCE", 2)
    monkeypatch.setattr(sl, "GAPS_MAX", 1)
    runs = _runs(("main", 0, 60, "heat"), ("main", 120, 180, "heat"), ("main", 240, 300, "heat"), since=T0 - H)
    runs.prune(T0 + H)
    assert [r[0] for r in runs.runs["main"]] == [T0 + 120, T0 + 240] and runs.since == T0 + 120
    runs.gaps = [[T0 + 400, T0 + 500], [T0 + 600, T0 + 700]]
    runs.prune(T0 + H)
    assert runs.gaps == [[T0 + 600, T0 + 700]] and runs.since == T0 + 600


def test_both_running_counts_only_times_whose_rate_was_measured():
    runs = _runs(("main", 0, 2 * H, "heat"), ("second", 0, 2 * H, "heat"), ("main", 4 * H, 6 * H, "heat"))
    runs.runs["second"].append([T0 + 4 * H, T0 + 6 * H, "heat"])
    rows = [_row(t * 600, indoor=66.0 + t * 0.1) for t in range(13)]  # readings only in the first time together
    stats = sl.both_stats(rows, runs, "heat", k_passive=-0.03, now_ts=T0 + 8 * H)
    assert stats.runs == 1 and stats.hours == pytest.approx(2.0)
    assert sl.both_stats(rows, runs, "heat", k_passive=float("nan"), now_ts=T0 + 8 * H) == sl.BothStats()


def test_the_second_sources_rates_roll_out_on_the_shared_house(monkeypatch):
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    own = _model(12.0)
    own["house"] = {**own["house"], "a_o": 0.2, "c_mh": 0.5}  # its own fit found other house terms
    _with_models(coord, main=_model(5.0), second=own)
    shared = sl.overlay_house(_model(5.0), {"heat": (own, 1.0), "cool": (own, 1.0)}, heat_tau_e=None)
    assert coord.source_learning._rates() == sl.model_rates(shared) != sl.model_rates(own)
    assert (
        coord.predictions.control_house_stepper().heat_gain == 12.0
    )  # the stepper steps the same house with the same gain
    monkeypatch.setattr(pe, "control_state", lambda source, config: None)
    assert coord.source_learning._rates() == sl.model_rates(own)  # no main house model: its own fit's terms


def test_the_second_sources_served_modes_survive_it_going_unavailable():
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    model = _model(12.0)
    model["fit"] = {**model.get("fit", {}), "served_modes": ["cool"]}
    _with_models(coord, main=_model(5.0), second=model)
    with scheduler.installed():
        hass.states.async_set(SECOND, "cool", {"hvac_modes": ["off", "cool"]})
        scheduler.advance_by(1)
    assert coord.source_learning._served_modes() == ["cool"]
    with scheduler.installed():
        hass.states.async_set(SECOND, "unavailable", {})
        scheduler.advance_by(1)
    assert coord.source_learning._served_modes() == ["cool"]  # the modes it was fitted on, not "both"
    coord.source_learning.store.models["v4"] = _model(12.0)
    assert coord.source_learning._served_modes() is None


def test_a_save_writes_a_snapshot_taken_before_the_loop_records_more(tmp_path):
    store = SourceLearningStore(tmp_path, "e1")
    store.adopt_second(SECOND, T0)
    store.runs.observe(T0, {"second": "heat"})
    data = store.snapshot()
    assert store.dirty is False
    store.runs.observe(T0 + 300, {"second": None})  # the loop ends the run while the executor writes
    assert data["runs"]["runs"]["second"] == [[T0, None, "heat"]]
    assert store.write(data) is True
    back = SourceLearningStore(tmp_path, "e1")
    back.load()
    assert back.runs.runs["second"] == [[T0, T0, "heat"]]  # what was snapshotted (closed at its last observation)


# ---------------------------------------------------------------------------------------------- fallbacks and errors
# Every path below is a "never raises" promise of the per-source code: a failure or a missing piece falls back to the
# main source's models (as one thermostat plans) and leaves the stored learning as it was.


def _two(selection: str = "second"):
    coord, hass, scheduler, _ = _coordinator(selection=selection, main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(5.0), second=_model(12.0))
    return coord, hass, scheduler


def test_models_learned_for_another_thermostat_or_no_store_plan_from_the_main_source():
    coord, hass, scheduler = _two()
    assert coord.source_learning._rates() is not None
    coord.source_learning.store.second_entity = "climate.old_split"  # learned for the thermostat that was replaced
    assert coord.source_learning._model() is None and coord.source_learning._rates() is None
    assert (
        coord.source_learning._planning_model(coord.v4.store.v4_model)["house"]["q_h"] == 5.0
    )  # the chart keeps the main gain
    coord.source_learning.store = None  # no store: nothing per source
    assert coord.source_learning._active_store() is None
    assert coord.source_learning._planning() is None and coord.source_learning.status() is None
    assert coord.source_learning.second_running() is False  # the split is off and no after-heat can be read
    assert coord.source_learning.start_fit("nightly") is False
    assert coord.source_learning._planning_model(coord.v4.store.v4_model) is coord.v4.store.v4_model


def test_the_second_sources_rates_use_its_own_fit_while_the_main_source_has_no_house(monkeypatch):
    coord, hass, scheduler = _two()
    shared = coord.source_learning._rates()
    monkeypatch.setattr(pe, "control_state", lambda *a, **k: None)
    own = coord.source_learning._rates()
    assert own == sl.model_rates(coord.source_learning._model()) and own is not None
    monkeypatch.setattr(pe, "control_state", lambda *a, **k: {"house": {}})
    monkeypatch.setattr(sl, "overlay_house", lambda *a, **k: {"house": {}})
    calls: list[Any] = []
    real = sl.model_rates
    monkeypatch.setattr(sl, "model_rates", lambda m: calls.append(m) or (None if m == {"house": {}} else real(m)))
    assert coord.source_learning._rates() == own  # the shared house rolls out nothing: the split's own fit
    assert calls[0] == {"house": {}} and shared is not None
    coord.source_learning.store.models["v4"] = {**_model(12.0), "confidence": "none"}
    assert coord.source_learning._rates() is None  # an unusable fit plans nothing


def test_the_first_observation_adopts_the_second_thermostat_and_a_failure_records_nothing(monkeypatch, caplog):
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES, sec="heat")
    store = coord.source_learning.store
    store.second_entity = "climate.old_split"  # a model learned for the split that was replaced
    store.models["v4"] = _model(9.0)
    with caplog.at_level("INFO"):
        coord.source_learning.observe(NOW)
    assert store.second_entity == SECOND and store.models["v4"] is None
    assert any("its own models learn afresh" in r.getMessage() for r in caplog.records)
    before = store.runs.to_dict()

    def boom(*a, **k):
        raise RuntimeError("bad record")

    monkeypatch.setattr(store.runs, "observe", boom)
    coord.source_learning.observe(NOW + timedelta(minutes=5))  # does not raise
    assert store.runs.to_dict() == before


def test_loading_adopts_a_new_thermostat_restores_the_fit_throttle_and_survives_a_broken_store(monkeypatch, caplog):
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    store = coord.source_learning.store

    def load_old():
        store.second_entity = "climate.old_split"
        store.models["v4"] = _model(9.0)
        store.fit_attempt_at = NOW.isoformat()

    monkeypatch.setattr(store, "load", load_old)
    coord.source_learning._last_fit_attempt = None
    with scheduler.installed(), caplog.at_level("INFO"):
        asyncio.run(coord.source_learning.async_load())
    assert store.second_entity == SECOND and store.models["v4"] is None  # the old split's model is not this one's
    assert any("its own models learn afresh" in r.getMessage() for r in caplog.records)
    assert coord.source_learning._last_fit_attempt is not None  # a restart does not refit at once

    def broken():
        raise OSError("disk gone")

    monkeypatch.setattr(store, "load", broken)
    caplog.clear()
    with scheduler.installed(), caplog.at_level("WARNING"):
        asyncio.run(coord.source_learning.async_load())  # does not raise
    assert any("could not load the per-source learning" in r.getMessage() for r in caplog.records)


def test_the_restore_at_setup_loads_the_per_source_store(monkeypatch):
    from tools.sim_harness._loop import run_coro  # noqa: PLC0415

    coord, hass, scheduler = _two()
    loads: list[bool] = []

    async def load():
        loads.append(True)

    monkeypatch.setattr(coord.source_learning, "async_load", load)
    with scheduler.installed():
        run_coro(coord.async_restore_state())
    assert loads == [True]


def test_a_failed_save_at_shutdown_or_in_the_cycle_is_logged_and_a_cancel_passes_through(monkeypatch, caplog):
    coord, hass, scheduler = _two()
    store = coord.source_learning.store

    def fail(data):
        raise OSError("read-only")  # the real write catches its own errors; anything else must not escape either

    monkeypatch.setattr(store, "write", fail)
    with scheduler.installed(), caplog.at_level("DEBUG"):
        asyncio.run(coord.source_learning.async_flush())
        store.dirty = True  # a run was recorded since the last save
        asyncio.run(coord.source_learning.async_cycle())
    messages = [r.getMessage() for r in caplog.records]
    assert any("could not save the per-source learning on shutdown" in m for m in messages)
    assert any("per-source learning cycle failed" in m for m in messages)

    def cancel(data):
        raise asyncio.CancelledError

    monkeypatch.setattr(store, "write", cancel)
    for job in (coord.source_learning.async_flush, coord.source_learning.async_cycle):
        store.dirty = True
        with scheduler.installed(), pytest.raises(asyncio.CancelledError):
            asyncio.run(job())


def test_the_v4_shutdown_flush_also_writes_the_per_source_store(monkeypatch):
    coord, hass, scheduler = _two()
    written: list[dict] = []
    monkeypatch.setattr(coord.source_learning.store, "write", lambda data: written.append(data) or True)
    with scheduler.installed():
        asyncio.run(coord._flush_prediction_files())
    assert written and written[0]["second"]["climate_entity"] == SECOND


def test_a_fit_does_not_start_while_shutting_down_without_the_predictor_or_when_spawning_fails(monkeypatch):
    coord, hass, scheduler = _two()
    monkeypatch.setattr(v4_shadow, "predictor_available", lambda: False)
    assert coord.source_learning.start_fit("nightly") is False
    monkeypatch.setattr(v4_shadow, "predictor_available", lambda: True)
    coord._shut_down = True
    assert coord.source_learning.start_fit("nightly") is False
    coord._shut_down = False
    closed: list[Any] = []

    def spawn(coro, background=False):
        closed.append(coro)
        raise RuntimeError("loop closed")

    monkeypatch.setattr(coord, "_spawn", spawn)
    with pytest.raises(RuntimeError):
        coord.source_learning.start_fit("nightly")
    assert coord.source_learning._fit_running is False  # the next fit can start
    assert closed and closed[0].cr_frame is None  # the coroutine was closed, never left pending


def test_the_nightly_timer_keeps_the_main_fit_when_the_second_sources_start_raises(monkeypatch, caplog):
    from tools.sim_harness._loop import run_coro  # noqa: PLC0415

    coord, hass, scheduler = _two()
    started: list[str] = []
    monkeypatch.setattr(coord.v4, "start_fit", lambda reason: started.append(reason) or True)

    def boom(reason):
        raise RuntimeError("no loop")

    monkeypatch.setattr(coord.source_learning, "start_fit", boom)
    with scheduler.installed(), caplog.at_level("WARNING"):
        run_coro(coord.v4._nightly_fit())
    assert started == ["nightly"]
    assert any("second source fit (nightly): could not start" in r.getMessage() for r in caplog.records)


def test_a_fit_that_ends_after_shutdown_stores_nothing_and_a_cancel_passes_through(monkeypatch):
    coord, hass, scheduler = _two()
    monkeypatch.setattr(v4_shadow, "predictor_available", lambda: True)

    async def late(job, payload_fn, _timeout):
        coord._shut_down = True  # the zone unloaded while the worker ran
        return _model(20.0), 1.0, "fit"

    monkeypatch.setattr(coord, "_process_job", late)
    with scheduler.installed():
        asyncio.run(coord.source_learning._run_fit("nightly"))
    assert (
        coord.source_learning.store.models["v4"]["house"]["q_h"] == 12.0 and coord.source_learning._fit_running is False
    )
    coord._shut_down = False

    async def cancelled(job, payload_fn, _timeout):
        raise asyncio.CancelledError

    monkeypatch.setattr(coord, "_process_job", cancelled)
    with scheduler.installed(), pytest.raises(asyncio.CancelledError):
        asyncio.run(coord.source_learning._run_fit("nightly"))
    assert (
        coord.source_learning._fit_running is False and coord.source_learning.store.models["v4"]["house"]["q_h"] == 12.0
    )


def test_the_served_modes_need_a_second_thermostat():
    coord, hass, scheduler, _ = build_headless_coordinator(
        config={"fan_mode": "disabled"}, climate_entity=MAIN, start_time=NOW, skip_startup_coalesce=True
    )
    assert coord.source_learning._served_modes() is None


def test_a_planning_failure_reads_the_main_sources_models(monkeypatch, caplog):
    coord, hass, scheduler = _two()
    main_only = pe.control_model(coord, coord.config, {})
    assert coord.predictions.control_thermal_model({}) != main_only  # the split plans heating

    def boom(router):
        raise RuntimeError("bad view")

    monkeypatch.setattr(coord.automation_engine, "_source_views", boom)
    assert coord.source_learning._planning() is None
    assert coord.predictions.control_thermal_model({}) == main_only
    assert coord.source_learning._planning_model(coord.v4.store.v4_model) is coord.v4.store.v4_model
    stepper = coord.predictions.control_house_stepper()
    assert stepper is not None and stepper.heat_gain == 5.0  # the main source's own house model
    assert coord.source_learning.status()["planning"] == {}


def test_a_stepper_failure_falls_back_to_the_formula(monkeypatch):
    coord, hass, scheduler = _two()
    assert coord.predictions.control_house_stepper() is not None

    def boom(main_dict):
        raise RuntimeError("bad gains")

    monkeypatch.setattr(coord.source_learning, "planning_gains", boom)
    assert coord.predictions.control_house_stepper() is None  # no house model: the leak-aware formula applies


def test_the_chart_model_overlay_failure_draws_the_main_model(monkeypatch):
    coord, hass, scheduler = _two()
    main = coord.v4.store.v4_model
    assert coord.source_learning._planning_model(main)["house"]["q_h"] == 12.0
    real = sl.overlay_house

    def chart_only_failure(model, gains, *, heat_tau_e):
        if heat_tau_e is not None:  # the chart's overlay carries the heat lag; the rates' overlay does not
            raise RuntimeError("bad overlay")
        return real(model, gains, heat_tau_e=heat_tau_e)

    monkeypatch.setattr(sl, "overlay_house", chart_only_failure)
    assert coord.source_learning._planning()["heat"].source == "second"  # planning itself still works
    assert coord.source_learning._planning_model(main) is main


def test_a_combined_rate_scales_the_main_sources_gain_on_the_chart(monkeypatch):
    coord, hass, scheduler = _two(selection="both")
    choice = sl.PlanningChoice("main", "combined", 1.5)
    monkeypatch.setattr(coord.source_learning, "_planning", lambda: {"heat": choice, "cool": sl.PlanningChoice("main")})
    main = coord.v4.store.v4_model
    chart = coord.source_learning._planning_model(main)
    assert chart["house"]["q_h"] == pytest.approx(5.0 * 1.5) and chart["house"]["q_c"] == main["house"]["q_c"]


def test_the_planning_forecast_shows_the_main_forecast_when_nothing_changes_or_the_run_fails(monkeypatch, caplog):
    coord, hass, scheduler = _two(selection="main")
    model = coord.v4.store.v4_model
    calls: list[dict] = []

    def run(**kw):
        calls.append(kw)
        return [kw["model_dict"]["house"]["q_h"]], None

    with scheduler.installed():
        assert asyncio.run(coord.source_learning.async_display_run(model, [5.0], run, {"model_dict": model})) == [5.0]
    assert calls == []  # Main plans from the main model: no second run
    with scheduler.installed():
        coord.sources.apply_heat_source("second")
        assert asyncio.run(coord.source_learning.async_display_run(model, [5.0], run, {"model_dict": model})) == [12.0]
        assert asyncio.run(coord.source_learning.async_display_run(model, [], run, {"model_dict": model})) == []
        empty = asyncio.run(
            coord.source_learning.async_display_run(model, [5.0], lambda **kw: ([], None), {"model_dict": model})
        )
    assert empty == [5.0]  # the planning run gave nothing: the main forecast shows

    def boom(**kw):
        raise RuntimeError("worker")

    with scheduler.installed(), caplog.at_level("DEBUG"):
        assert asyncio.run(coord.source_learning.async_display_run(model, [5.0], boom, {"model_dict": model})) == [5.0]
    assert any("planning forecast failed" in r.getMessage() for r in caplog.records)

    def cancel(**kw):
        raise asyncio.CancelledError

    with scheduler.installed(), pytest.raises(asyncio.CancelledError):
        asyncio.run(coord.source_learning.async_display_run(model, [5.0], cancel, {"model_dict": model}))


def test_a_switch_whose_re_plan_fails_still_switches_and_refreshes(monkeypatch, caplog):
    coord, hass, scheduler = _two(selection="main")

    def boom(now, **kw):
        raise RuntimeError("plan read")

    monkeypatch.setattr(coord.automation_engine.radiator, "reconcile_stop_early", boom)
    refreshed: list[bool] = []
    monkeypatch.setattr(coord, "async_request_refresh", lambda: refreshed.append(True) or asyncio.sleep(0))
    with scheduler.installed(), caplog.at_level("INFO"):
        coord.sources.apply_heat_source("second")
        scheduler.advance_by(1)
    messages = [r.getMessage() for r in caplog.records]
    assert any("Heat source main -> second: planning follows the new source" in m for m in messages)
    assert refreshed == [True] and coord.automation_engine.heat_source_selection() == "second"
    assert _heat_rate(coord) is not None


def test_the_debug_view_reports_an_error_instead_of_failing(monkeypatch):
    coord, hass, scheduler = _two()
    monkeypatch.setattr(coord.source_learning, "_tails", lambda: 1 / 0)
    assert coord.source_learning.status() == {"error": True}


def test_a_combined_rate_scales_the_main_sources_gain_in_the_lead_times(monkeypatch):
    coord, hass, scheduler = _two(selection="both")
    monkeypatch.setattr(
        coord.source_learning,
        "_planning",
        lambda: {"heat": sl.PlanningChoice("main", "combined", 1.5), "cool": sl.PlanningChoice("main")},
    )
    stepper = coord.predictions.control_house_stepper()
    assert stepper.heat_gain == pytest.approx(7.5) and stepper.cool_gain == pytest.approx(7.0)


def test_a_switch_with_no_turn_down_running_logs_only_the_new_source(monkeypatch, caplog):
    coord, hass, scheduler = _two(selection="main")
    monkeypatch.setattr(coord.automation_engine.radiator, "reconcile_stop_early", lambda now, **kw: None)
    monkeypatch.setattr(coord.pre_cool, "replan", lambda: [])
    with scheduler.installed(), caplog.at_level("INFO"):
        coord.sources.apply_heat_source("second")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Heat source main -> second")]
    assert lines == ["Heat source main -> second: planning follows the new source"]


def test_a_fit_with_its_store_gone_is_recorded_as_failed_and_frees_the_next_fit(caplog):
    coord, hass, scheduler = _two()
    coord.source_learning.store = None  # the zone lost its second thermostat while the fit was queued
    coord.source_learning._fit_running = True
    with scheduler.installed(), caplog.at_level("WARNING"):
        asyncio.run(coord.source_learning._run_fit("nightly"))
    assert coord.source_learning._fit_running is False
    assert any("second source fit (nightly) failed" in r.getMessage() for r in caplog.records)


def test_a_coordinator_without_a_per_source_store_restores_cycles_and_flushes_without_it(monkeypatch):
    from tools.sim_harness._loop import run_coro  # noqa: PLC0415

    coord, hass, scheduler = _two()
    store = coord.source_learning.store
    coord.source_learning.store = None
    touched: list[str] = []
    monkeypatch.setattr(store, "write", lambda data: touched.append("write") or True)
    monkeypatch.setattr(store, "load", lambda: touched.append("load"))
    with scheduler.installed():
        run_coro(coord.async_restore_state())
        asyncio.run(coord._flush_prediction_files())
    assert touched == []
    one, hass1, scheduler1, _ = build_headless_coordinator(
        config={"fan_mode": "disabled"}, climate_entity=MAIN, start_time=NOW, skip_startup_coalesce=True
    )
    monkeypatch.setattr(one.source_learning.store, "write", lambda data: touched.append("write") or True)
    with scheduler1.installed():
        asyncio.run(one.source_learning.async_flush())  # one thermostat: no per-source file is written
    assert touched == []


def test_a_split_that_has_not_learned_cooling_plans_cooling_on_the_formula_and_heating_on_its_gain():
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    _with_models(coord, main=_model(5.0), second=_model(12.0, modes={"heat": "ok", "cool": "unseen"}))
    stepper = coord.predictions.control_house_stepper()
    assert stepper.heat_gain == 12.0  # learned: the split's own heating
    assert stepper.cool_gain == 0.0  # not learned: cooling lead times use the starting values


def test_a_v4_cycle_that_ends_after_shutdown_records_nothing_and_failed_chart_extras_still_show_the_forecast(
    monkeypatch,
):
    coord, scheduler, recorded = _display_setup(monkeypatch, emitter=False)

    def run_cycle(**kw):
        q_h = kw["model_dict"]["house"]["q_h"]
        return [q_h], q_h

    def extras_fail(**kw):
        raise RuntimeError("no corrected line")

    monkeypatch.setattr(v4_shadow, "run_cycle", run_cycle)
    monkeypatch.setattr(v4_shadow, "chart_extras", extras_fail)
    monkeypatch.setattr(coord.v4.store, "save", lambda: True)
    coord.v4.store.night_validation = {}
    with scheduler.installed():
        asyncio.run(coord.v4._shadow_cycle_impl())
    future = coord.v4.last_future
    assert future["predictions"] == [12.0] and future["corrected"] == [] and future["baseline"] == {}
    assert recorded == [[5.0]]

    def late_run(**kw):
        coord._shut_down = True  # the zone unloaded while the worker ran
        return run_cycle(**kw)

    monkeypatch.setattr(v4_shadow, "run_cycle", late_run)
    mass_before = coord.v4.store.v4_mass_f
    with scheduler.installed():
        asyncio.run(coord.v4._shadow_cycle_impl())
    assert recorded == [[5.0]] and coord.v4.last_future is future  # nothing recorded or redrawn after shutdown
    assert coord.v4.store.v4_mass_f == mass_before


def test_the_radiator_decision_forecast_needs_a_usable_model_and_a_live_zone(monkeypatch):
    coord, scheduler, _recorded = _display_setup(monkeypatch, emitter=True)
    monkeypatch.setattr(coord.emitter, "_filter_state", lambda now, store: (66.0, 66.0, 0))
    monkeypatch.setattr(
        coord.v4,
        "prediction_inputs",
        lambda now_, row, model_dict, week=False: {
            "tz": UTC,
            "readings": {"_ca": 66.0},
            "sample_fields": {},
            "inputs": [object()],
            "outdoor_now_f": 40.0,
            "forecast_now_f": 40.0,
            "hvac_action_now": None,
            "run_elapsed_min": None,
        },
    )
    outcome: list[Any] = [({"_ca": [66.0]}, 66.0, 66.0)]

    def run_cycle(**kw):
        result = outcome[0]
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(emitter_shadow, "run_cycle", run_cycle)
    with scheduler.installed():
        asyncio.run(coord.emitter.control_cycle())
    assert coord.emitter.control_future["predictions"] == {"_ca": [66.0]}
    outcome[0] = ({}, 66.0, 66.0)  # the model predicted nothing
    with scheduler.installed():
        asyncio.run(coord.emitter.control_cycle())
    assert coord.emitter.control_future is None  # the decisions use the schedule estimate
    outcome[0] = asyncio.CancelledError()
    with scheduler.installed(), pytest.raises(asyncio.CancelledError):
        asyncio.run(coord.emitter.control_cycle())
    coord.emitter.store.model = {**coord.emitter.store.model, "confidence": "none"}
    outcome[0] = ({"_ca": [66.0]}, 66.0, 66.0)
    with scheduler.installed():
        asyncio.run(coord.emitter.control_cycle())
    assert coord.emitter.control_future is None  # still learning: no radiator forecast for the decisions


def test_the_runs_are_pruned_when_a_run_changes_or_on_the_tick_not_on_every_thermostat_change():
    """Security review N2: a chatty thermostat's state events do not rebuild the stored run lists each time."""
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat", sec_attrs={"hvac_action": "heating"})
    pruned: list = []
    runs = coord.source_learning.store.runs
    real = runs.prune
    runs.prune = lambda now_ts: (pruned.append(now_ts), real(now_ts))[1]
    with scheduler.installed():
        assert runs.running("second") == "heat"  # the run started when the split reported (at setup)
        coord.source_learning.observe(scheduler.now())  # the tick prunes
        assert len(pruned) == 1
        for i in range(5):  # temperature ticks of the running split: nothing starts or ends
            attrs = {"hvac_modes": SPLIT_MODES, "hvac_action": "heating", "current_temperature": 66.0 + i / 10}
            hass.states.async_set(SECOND, "heat", attrs)
            scheduler.advance_by(1)
        assert len(pruned) == 1, "every thermostat event pruned the runs"
        hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle"})
        scheduler.advance_by(1)
        assert len(pruned) == 2  # the run ended
        coord.source_learning.observe(scheduler.now())  # the tick
        assert len(pruned) == 3


@pytest.mark.parametrize(
    ("second_system", "kind", "second_tau", "kept"),
    [("radiators", "emitter", 3.0, True), ("forced_air", "v4", None, False)],
    ids=["radiators_to_radiators_kept", "radiators_to_forced_air_ended"],
)
def test_a_source_change_replans_the_early_turn_down_from_the_new_sources_own_after_heat(
    second_system, kind, second_tau, kept
):
    """The boiler on radiators started the turn-down 30 minutes before bedtime; the user switches to the second
    source. Real models and the real planning path; only the readings (day, room, outdoor) are set."""
    from tests.test_remote_offset_1194a import _classification

    coord, hass, scheduler, _ = _coordinator(selection="main", main_modes=SPLIT_MODES)
    coord.config.update({"heating_system": "radiators", "second_heating_system": second_system})
    coord.config["primary_engine"] = "emitter"
    main = _model(5.0, tau_e=3.0)
    _with_models(coord, main=main, second=_model(12.0, tau_e=second_tau), kind=kind)
    coord.emitter.store.model = main
    engine = coord.automation_engine
    engine._current_classification = _classification("heat")
    engine._last_outdoor_temp = 40.0
    with scheduler.installed():
        hass.states.async_set(
            MAIN, "heat", {"hvac_modes": SPLIT_MODES, "current_temperature": 70.5, "temperature": 68.0}
        )
        scheduler.advance_by(1)
        engine.radiator._stop_early_until = until = scheduler.now() + timedelta(minutes=30)
        assert engine.radiator.stop_early_active(scheduler.now())
        coord.sources.apply_heat_source("second")
        scheduler.advance_by(1)
    assert (engine.radiator._stop_early_until == until) is kept, (
        "the turn-down did not follow the new source's after-heat"
    )


def test_an_unavailable_second_source_that_still_lists_its_modes_keeps_the_fitted_modes():
    """The ``not view.available`` branch on its own: the unavailable state still carries ``hvac_modes`` (both)."""
    coord, hass, scheduler, _ = _coordinator(selection="second", main_modes=SPLIT_MODES)
    model = _model(12.0)
    model["fit"] = {**model.get("fit", {}), "served_modes": ["cool"]}
    _with_models(coord, main=_model(5.0), second=model)
    with scheduler.installed():
        hass.states.async_set(SECOND, "unavailable", {"hvac_modes": SPLIT_MODES})
        scheduler.advance_by(1)
    view = coord.automation_engine._source_views(coord.sources.router)[SECOND]
    assert view.hvac_modes and not view.available
    assert coord.source_learning._served_modes() == ["cool"], "an unavailable thermostat's listed modes were trusted"
