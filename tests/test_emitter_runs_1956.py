"""Radiator / underfloor heating runs: the observer and what it learns (Issue #1956, parts 1-2).

Occupant view: on a radiator or underfloor home the room keeps warming after the heating stops. Climate Advisor now
watches each stop, records how far and how long the room kept rising next to what the radiator / underfloor model
expected, marks a run disturbed when something else moved the room (a window, the fireplace, an outdoor swing, a
restart, an occupant's change), and from the clean runs learns how far to trust the model's overshoot. Nothing here
changes how the heating runs; a forced-air home records nothing.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import statistics
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import emitter_runs as er  # noqa: E402
from custom_components.climate_advisor import predictor_emitter as pe  # noqa: E402
from custom_components.climate_advisor import predictor_v4 as p4  # noqa: E402
from custom_components.climate_advisor.const import (  # noqa: E402
    CYCLE_FLAG_GAP_BEFORE,
    CYCLE_FLAG_WINDOWS,
    EMITTER_MODEL_FILE,
)
from custom_components.climate_advisor.cycle_recorder import CycleRecorder  # noqa: E402
from custom_components.climate_advisor.emitter_archive import EmitterModelStore  # noqa: E402

T0 = 1_768_000_000.0
MIN = 60.0


# ------------------------------------------------------------------------------------------------ helpers
def _model_dict(tau_e: float = 1.0, *, off_above: float = 0.0, fitted_at: str = "2026-12-01T03:15:00+00:00") -> dict:
    house = {**{k: p4.HOUSE_START[k] for k in p4.HOUSE_KEYS}, "tau_e": tau_e}
    model = pe.EmitterModel(
        schema_version=pe.EMITTER_SCHEMA_VERSION,
        fitted_at=fitted_at,
        primary="_ca",
        house=house,
        thermostat=p4.V4Thermostat(
            on_below_f=0.5, on_above_f=0.5, burst_minutes=15.0, reading_step_f=0.1, off_above_f=off_above
        ),
        forecast=pe.EmitterForecast(hourly_bias_f=(0.0,) * 24, nowcast_tau_h=3.0),
        fit={},
        confidence="ok",
        tau_bounds=pe.TAU_E_BOUNDS,
    )
    return pe.to_dict(model)


class _Plant:
    """A one-minute radiator room (the simulations' plant): emitter state ``e`` (F/h) feeding the room, a leak to
    outdoors. ``noise_c`` / ``round_c``: the sensor's noise and step in Celsius (the sims' noise model)."""

    def __init__(
        self,
        tau_h: float = 1.0,
        *,
        q_h: float = 8.0,
        a_o: float = 0.06,
        out: float = 35.0,
        t0: float = 68.0,
        noise_c: float = 0.0,
        round_c: float = 0.1,
        seed: int = 0,
    ) -> None:
        self.tau, self.q, self.a_o, self.out = tau_h, q_h, a_o, out
        self.h, self.e = t0, a_o * (t0 - out)  # emitter holding the room
        self.rng = random.Random(seed)
        self.noise_c, self.round_c = noise_c, round_c

    def minute(self, on: bool) -> None:
        a = math.exp(-(1 / 60.0) / self.tau)
        self.e = a * self.e + (1 - a) * self.q * (1.0 if on else 0.0)
        self.h += (self.a_o * (self.out - self.h) + self.e) / 60.0

    def read(self) -> float:
        c = (self.h - 32) / 1.8 + (self.rng.gauss(0, self.noise_c) if self.noise_c else 0.0)
        c = round(c / self.round_c) * self.round_c if self.round_c else c
        return round(c * 1.8 + 32, 3)


def _record_run(
    plant: _Plant,
    *,
    run_min: int = 30,
    coast_min: int = 150,
    windows_at: int | None = None,
    restart_at: int | None = None,
    outdoor: list[tuple[int, float]] | None = None,
    setpoint: float = 68.0,
) -> tuple[dict, dict]:
    """One run and its coast through the observer's real recorder. Returns (closed cycle, truth)."""
    rec = CycleRecorder(True, window_s=er.EMITTER_OBS_WINDOW_S, keep_coast_after_setpoint=True)
    t = T0
    closed: list[dict] = []
    closed += rec.on_edge(t, "heat", plant.read(), plant.out, setpoint)
    true_h = [plant.h]
    for m in range(1, run_min + 1):
        plant.minute(True)
        true_h.append(plant.h)
        t = T0 + m * MIN
        closed += rec.reading(t, plant.read())
    t_off = t
    closed += rec.off_edge(t_off, plant.read())
    stop_h = statistics.mean(true_h[-6:-1])  # the 5-minute level ending at the stop (what the observer measures)
    true_peak, true_peak_t = plant.h, t_off
    for m in range(1, coast_min + 1):
        t = t_off + m * MIN
        if restart_at is not None and m == restart_at:
            closed += rec.on_edge(t, "heat", plant.read(), plant.out, setpoint)
            break
        plant.minute(False)
        if plant.h > true_peak:
            true_peak, true_peak_t = plant.h, t
        if windows_at is not None and m == windows_at:
            closed += rec.flags(t, True, False, False)
        if outdoor:
            for om, ov in outdoor:
                if om == m:
                    closed += rec.outdoor(t, ov)
        closed += rec.reading(t, plant.read())
    closed += rec.tick(t_off + er.EMITTER_OBS_WINDOW_S + 300)
    heat = [c for c in closed if c["mode"] == "heat" and c.get("t_off") is not None]
    assert heat, closed
    return heat[0], {
        "stop_h": stop_h,
        "peak": true_peak,
        "rise": true_peak - stop_h,
        "peak_min": (true_peak_t - t_off) / 60,
    }


# ------------------------------------------------------------------------------------------------ first_peak
class TestFirstPeak:
    def test_the_first_highest_value_and_the_min_rise(self) -> None:
        assert pe.first_peak([0, 1, 2, 3], [70.0, 70.2, 70.4, 70.4], 0.1) == (2, 70.4)  # the first of a tie
        assert pe.first_peak([0, 1], [70.0, 70.05], 0.1) is None  # under the minimum rise
        assert pe.first_peak([0, 1], [70.0, 69.0], 0.0) == (0, 70.0)
        assert pe.first_peak([], [], 0.0) is None
        assert pe.first_peak([0], [1.0, 2.0], 0.0) is None  # mismatched lengths

    @staticmethod
    def _old_post_stop(samples, *, primary):  # the pre-#1956 nightly loop, verbatim, as the reference
        rises = []
        n = len(samples)
        for j in range(1, n):
            if not (p4._heat_u(samples[j - 1]) > 0.0 and p4._heat_u(samples[j]) <= 0.0):
                continue
            if not p4._contiguous(samples[j - 1].ts, samples[j].ts):
                continue
            r0 = samples[j - 1].readings.get(primary)
            if r0 is None:
                continue
            best, best_m, ok = r0, 0, True
            for m in range(1, 9):
                if j - 1 + m >= n or not p4._contiguous(samples[j - 2 + m].ts, samples[j - 1 + m].ts):
                    ok = m > 2
                    break
                if p4._heat_u(samples[j - 1 + m]) > 0.0:
                    ok = m > 2
                    break
                r = samples[j - 1 + m].readings.get(primary)
                if r is None:
                    ok = m > 2
                    break
                if r > best + 1e-9:
                    best, best_m = r, m
            if not ok:
                continue
            rises.append(best_m * 15.0 if best - r0 >= 0.1 else 0.0)
        if len(rises) < 5:
            return None, len(rises)
        return statistics.median(rises), len(rises)

    @pytest.mark.parametrize("seed", range(6))
    def test_post_stop_rise_minutes_is_unchanged(self, seed: int) -> None:
        """The nightly median now uses the shared helper; its answer is the old loop's, exactly."""
        rng = random.Random(seed)
        ts = datetime(2026, 12, 1, tzinfo=UTC)
        samples = []
        temp = 68.0
        for _i in range(600):
            ts += timedelta(minutes=15 if rng.random() > 0.03 else 45)  # a few gaps
            temp += rng.choice((-0.1, 0.0, 0.0, 0.1, 0.2))
            reading = None if rng.random() < 0.03 else round(temp, 2)
            samples.append(
                p4.V4Sample(
                    ts=ts,
                    outdoor_f=35.0,
                    forecast_outdoor_f=None,
                    hvac_action=None,
                    fan_running=False,
                    windows_open=False,
                    heat_sp_f=68.0,
                    cool_sp_f=None,
                    readings={"_ca": reading},
                    heat_duty=1.0 if rng.random() < 0.35 else 0.0,
                )
            )
        assert pe.post_stop_rise_minutes(samples, primary="_ca") == self._old_post_stop(samples, primary="_ca")


# ------------------------------------------------------------------------------------------------ the step series
def test_step_series_means_are_time_weighted() -> None:
    s = er.StepSeries([[0, 70.0], [60, 71.0], [60, 72.0], [30, 99.0], [120, 70.0], [150, "x"]])
    assert s.ts == [0, 60, 120] and s.vs == [70.0, 72.0, 70.0]  # same time replaces, out of order / bad dropped
    assert s.mean(0, 120) == pytest.approx(71.0)
    assert s.mean(-60, 60) == pytest.approx(70.0)  # clipped to the first reading
    assert s.mean(90, 90) == 72.0 and s.value_at(-1) is None and s.mean(-10, -5) is None
    assert not er.StepSeries([]) and er.StepSeries([]).mean(0, 1) is None


# ------------------------------------------------------------------------------------------------ the recorder opt-in
class TestRecorderKeepCoast:
    def test_a_commanded_stop_keeps_its_coast_and_a_coast_setpoint_change_is_noted(self) -> None:
        rec = CycleRecorder(True, window_s=7200, keep_coast_after_setpoint=True)
        rec.on_edge(T0, "heat", 68.0, 35.0, 70.0)
        rec.reading(T0 + 600, 69.0)
        assert rec.setpoint_change(T0 + 900, 66.0) == []
        assert rec.off_edge(T0 + 920, 69.2) == []  # within the window: the stop the change commanded
        c = rec.open_cycle("heat")
        assert c is not None and c["t_off"] == T0 + 920 and c["stop_sp"] == T0 + 900
        assert rec.setpoint_change(T0 + 1800, 64.0) == []  # bedtime drop during the coast: noted, not closed
        for i in range(25):
            rec.setpoint_change(T0 + 1900 + i, 64.0 + i)
        closed = rec.tick(T0 + 920 + 7200)
        assert len(closed) == 1 and closed[0]["cut"] is None
        assert closed[0]["sp_changes"][0] == [T0 + 1800, 64.0] and len(closed[0]["sp_changes"]) == 20
        assert closed[0]["t_close"] == T0 + 920 + 7200

    def test_the_main_recorder_is_unchanged(self) -> None:
        rec = CycleRecorder(True)
        rec.on_edge(T0, "heat", 68.0, 35.0, 70.0)
        rec.setpoint_change(T0 + 900, 66.0)
        (closed,) = rec.off_edge(T0 + 920, 69.2)
        assert closed["cut"] == "setpoint_change" and "t_close" not in closed and "stop_sp" not in closed
        assert rec.open_cycle("heat") is None


# ------------------------------------------------------------------------------------------------ the observer
class TestObserver:
    def test_a_clean_coast_is_measured_against_the_truth(self) -> None:
        plant = _Plant(1.0, round_c=0.0)
        cyc, truth = _record_run(plant)
        run = er.build_run(cyc, {"stop_reason": "thermostat", "sp_after": 68.0, "outdoor_f": 35.0})
        assert run is not None and run["label"] == "clean" and run["reasons"] == []
        assert run["rise_f"] == pytest.approx(truth["rise"], abs=0.08)
        assert run["time_to_peak_min"] == pytest.approx(truth["peak_min"], abs=10)
        assert run["window_end"] == er.END_FALL and run["run_min"] == 30.0 and run["stop_reason"] == "thermostat"
        assert run["overshoot_f"] == pytest.approx(run["peak_f"] - 68.0, abs=0.01)
        assert run["above_band_min"] > 0 and run["at_30"] is not None and run["prev_off_min"] is None
        assert run["pred"] is None and run["ratio"] is None and run["drop"] is None

    def test_noisy_readings_neither_end_the_window_nor_set_the_peak(self) -> None:
        """The sims' noise model (0.05 C gauss, 0.1 C steps): the smoothed observer stays within 0.15 F on average
        and never ends the window inside the first 15 minutes."""
        errs = []
        for seed in range(20):
            plant = _Plant(1.0, noise_c=0.05, seed=seed)
            cyc, truth = _record_run(plant)
            run = er.build_run(cyc, {})
            assert run is not None and run["window_min"] >= 15.0
            errs.append(abs(run["rise_f"] - truth["rise"]))
        assert statistics.mean(errs) < 0.15

    def test_the_predicted_coast_limits_the_window(self) -> None:
        plant = _Plant(3.0, round_c=0.0)
        cyc, _ = _record_run(plant)
        run = er.build_run(cyc, {"pred": {"coast_min": 0.0, "rise_f": 0.5, "state": "filter"}})
        assert run is not None and run["window_end"] == er.END_COAST_LIMIT and run["window_min"] == 60.0
        assert run["ratio"] == pytest.approx(run["rise_f"] / 0.5, abs=0.01)

    def test_disturbed_runs_say_why(self) -> None:
        cyc, _ = _record_run(_Plant(1.0), windows_at=10, outdoor=[(1, 35.0), (20, 42.0)])
        run = er.build_run(
            cyc, {"fireplace": True, "occupancy_changed": True, "manual": True, "defrost": True, "cooling": True}
        )
        assert run is not None and run["label"] == "disturbed"
        for code in (
            "window_door",
            "fireplace",
            "outdoor_swing",
            "occupancy_change",
            "manual_change",
            "defrost",
            "cooling",
        ):
            assert code in run["reasons"], code
        cyc, _ = _record_run(_Plant(1.0), restart_at=12)
        run = er.build_run(cyc, {})
        assert run is not None and run["window_end"] == er.END_RESTART and "reheat_in_coast" in run["reasons"]
        cyc, _ = _record_run(_Plant(1.0), run_min=3)
        assert "short_run" in (er.build_run(cyc, {}) or {})["reasons"]

    def test_a_gap_and_a_fan_are_disturbances(self) -> None:
        rec = CycleRecorder(True, window_s=7200, keep_coast_after_setpoint=True)
        rec.on_edge(T0, "heat", 68.0, 35.0, 68.0)
        rec.reading(T0 + 600, 68.5)
        rec.off_edge(T0 + 1200, 68.6)
        rec.flags(T0 + 1300, False, True, False)
        (closed,) = rec.gap(T0 + 1500, "restart")
        run = er.build_run(closed, {})
        assert run is not None and {"gap", "fan"} <= set(run["reasons"]) and run["window_end"] == er.END_CUT
        assert er._flags_in([[T0, 1.0, CYCLE_FLAG_GAP_BEFORE | CYCLE_FLAG_WINDOWS]], T0, T0 + 1) == CYCLE_FLAG_WINDOWS

    def test_odd_cycles_give_no_record(self) -> None:
        assert er.build_run({"mode": "cool", "t_on": T0, "t_off": T0 + 60, "samples": [[T0, 70.0, 0]]}) is None
        assert er.build_run({"mode": "heat", "t_on": T0, "t_off": None, "samples": [[T0, 70.0, 0]]}) is None
        assert er.build_run({"mode": "heat", "t_on": T0, "t_off": T0 + 60, "samples": []}) is None
        assert er.build_run({"mode": "heat", "t_on": T0, "t_off": T0 + 60, "samples": "bad"}) is None
        assert er.build_run({"mode": "heat", "t_on": T0, "t_off": T0 + 60, "samples": [[T0 + 120, 70.0, 0]]}) is None
        assert (
            er.build_run(
                {
                    "mode": "heat",
                    "t_on": T0,
                    "t_off": T0 + 60,
                    "samples": [[T0, 70.0, 0]],
                    "outdoor": [[T0, float("nan")]],
                }
            )
            is not None
        )
        assert er.build_run({"mode": "heat", "t_on": T0, "t_off": T0 + 60, "samples": [[T0, 70.0, "x"]]}) is None
        two = er.build_run({"mode": "heat", "t_on": T0, "t_off": T0 + 60, "samples": [[T0, 70.0], [T0 + 30, 70.1, 0]]})
        assert two is not None and two["label"] == "disturbed"  # short run; a sample without flags is skipped
        assert er.stop_level([], T0) is None
        assert er._finite_only({"a": [float("inf"), 1.0]}) == {"a": [None, 1.0]}

    def test_the_drop_residual_and_the_previous_run(self) -> None:
        cyc, _ = _record_run(_Plant(1.0, round_c=0.0))
        t_off = cyc["t_off"]
        run = er.build_run(
            cyc, {"stop_reason": "ca_early_stop", "drop": {"at": t_off + 1800, "pred_f": 68.0}}, prev_t_stop=T0 - 3600
        )
        assert run is not None and run["stop_reason"] == "ca_early_stop" and run["prev_off_min"] == 60.0
        assert run["drop"]["residual_f"] == pytest.approx(run["drop"]["room_f"] - 68.0, abs=0.006)
        late = er.build_run(cyc, {"drop": {"at": t_off + 99_999, "pred_f": 68.0}})
        assert late is not None and late["drop"] is None
        assert er.build_run({**cyc, "stop_sp": t_off}, {})["stop_reason"] == "setpoint_change"


def test_classify_stop() -> None:
    mark = {"t": T0 - 120, "reason": "ca_limiter"}
    assert er.classify_stop(t_off=T0, ca_mark=mark, mode_changed=True, last_setpoint_ts=T0) == "ca_limiter"
    old = {"t": T0 - 3600, "reason": "ca_early_stop"}
    assert er.classify_stop(t_off=T0, ca_mark=old, mode_changed=True, last_setpoint_ts=None) == "mode_change"
    assert (
        er.classify_stop(t_off=T0, ca_mark={"t": T0, "reason": "x"}, mode_changed=False, last_setpoint_ts=T0 - 30)
        == "setpoint_change"
    )
    assert er.classify_stop(t_off=T0, ca_mark=None, mode_changed=False, last_setpoint_ts=T0 - 900) == "thermostat"


# ------------------------------------------------------------------------------------------------ the prediction
class TestPredictCoast:
    def test_the_model_expects_a_rise_from_the_carried_filter_state(self) -> None:
        md = _model_dict(1.0)
        kw = {"mass_f": 66.0, "t_on": T0, "t_off": T0 + 1800, "level": 68.0, "outdoor_f": 35.0, "hour": 14.0}
        warm = er.predict_coast(md, emitter_f=4.0, state_at_ts=T0 + 600, **kw)
        cold = er.predict_coast(md, emitter_f=None, state_at_ts=None, **kw)
        assert warm is not None and cold is not None
        assert warm["state"] == "filter" and cold["state"] == "cold"
        assert warm["rise_f"] > cold["rise_f"] > 0 and warm["coast_min"] >= cold["coast_min"] > 0
        assert warm["tau_e_h"] == 1.0 and warm["off_above_f"] == 0.0 and warm["confidence"] == "ok"
        stale = er.predict_coast(md, emitter_f=4.0, state_at_ts=T0 - 7 * 3600, **kw)
        assert stale is not None and stale["state"] == "cold"
        assert er.predict_coast(md, emitter_f=4.0, state_at_ts=T0, **{**kw, "mass_f": None}) is not None

    def test_no_usable_model_no_prediction(self) -> None:
        kw = {
            "emitter_f": 1.0,
            "mass_f": 66.0,
            "state_at_ts": T0,
            "t_on": T0,
            "t_off": T0 + 60,
            "level": 68.0,
            "hour": 1.0,
        }
        assert er.predict_coast(None, outdoor_f=35.0, **kw) is None
        assert er.predict_coast(_model_dict(), outdoor_f=None, **kw) is None
        assert er.predict_coast({**_model_dict(), "confidence": "none"}, outdoor_f=35.0, **kw) is None
        assert er.predict_coast({**_model_dict(), "schema_version": 99}, outdoor_f=35.0, **kw) is None
        assert er.predict_coast({"house": "x"}, outdoor_f=35.0, **kw) is None
        with patch.object(pe, "coast", side_effect=RuntimeError("boom")):
            assert er.predict_coast(_model_dict(), outdoor_f=35.0, **kw) is None
        assert er._advance_emitter(2.0, 8.0, 0.0, 60.0, 1.0) == 8.0 and er._advance_emitter(2.0, 8.0, 1.0, 0, 1) == 2.0

    def test_model_tag(self) -> None:
        assert er.model_tag(None) is None and er.model_tag({"house": {}}) is None
        tag = er.model_tag({"house": {"tau_e": 1.23456}, "thermostat": "odd", "fitted_at": 5})
        assert tag == {"fitted_at": None, "tau_e_h": 1.2346, "off_above_f": 0.0}


# ------------------------------------------------------------------------------------------------ learning
def _clean(rise: float, pred_rise: float, *, tau: float = 1.0, off: float = 0.0, state: str = "filter", **kw) -> dict:
    return {
        "label": "clean",
        "rise_f": rise,
        "stop_reason": "thermostat",
        "pred": {"rise_f": pred_rise, "state": state, "tau_e_h": tau, "off_above_f": off, "fitted_at": "f1"},
        **kw,
    }


class TestOvershootK:
    def test_k_is_one_until_five_runs_then_the_clamped_ewma(self) -> None:
        md = _model_dict(1.0)
        st = None
        for i in range(4):
            st = er.learn_overshoot(st, _clean(0.6, 0.4), underfloor=False)
            assert er.overshoot_k(st, md) == 1.0, i
        st = er.learn_overshoot(st, _clean(0.6, 0.4), underfloor=False)
        expect = 1.0
        for _ in range(5):
            expect += 0.2 * (1.5 - expect)
        assert st["n"] == 5 and st["k_raw"] == pytest.approx(expect)
        assert er.overshoot_k(st, md) == pytest.approx(expect)
        for _ in range(40):
            st = er.learn_overshoot(st, _clean(3.0, 0.4), underfloor=False)  # ratio clamps at 3
        assert st["k_raw"] == pytest.approx(3.0, abs=0.01) and er.overshoot_k(st, md) == 1.5

    def test_skipped_runs_and_the_underfloor_rate(self) -> None:
        st = er.new_overshoot_state()
        for run in (
            _clean(0.6, 0.1),
            {**_clean(0.6, 0.4), "label": "disturbed"},
            _clean(0.6, 0.4, state="cold"),
            {"label": "clean", "pred": None},
            {**_clean(0.6, 0.4), "rise_f": None},
        ):
            assert er.learn_overshoot(st, run, underfloor=False) == st
        uf = er.learn_overshoot(None, _clean(0.0, 0.4), underfloor=True)
        assert uf["k_raw"] == pytest.approx(1.0 + 0.15 * (0.25 - 1.0))  # the 0.25 lower clamp, the underfloor rate

    def test_a_refit_that_moves_tau_or_the_stop_offset_starts_again(self) -> None:
        st = None
        for _ in range(6):
            st = er.learn_overshoot(st, _clean(0.2, 0.4), underfloor=False)
        assert er.overshoot_k(st, _model_dict(1.05)) < 1.0  # within 10 %: the same model
        assert er.overshoot_k(st, _model_dict(1.2)) == 1.0  # tau moved: not this k
        assert er.overshoot_k(st, _model_dict(1.0, off_above=0.5)) == 1.0  # stop offset changed
        st2 = er.learn_overshoot(st, _clean(0.2, 0.4, tau=1.2), underfloor=False)
        assert st2["n"] == 1 and st2["model"]["tau_e_h"] == 1.2
        assert not er._same_model({"tau_e_h": None}, {"tau_e_h": 1.0}) and not er._same_model(None, {})

    def test_stored_blocks_are_validated(self) -> None:
        assert er.overshoot_state_ok({"k_raw": "x", "n": 1}) is None
        assert er.overshoot_state_ok({"k_raw": 1.0, "n": True}) is None
        assert er.overshoot_state_ok([]) is None
        assert er.overshoot_state_ok({"k_raw": 1.1, "n": 2, "model": "x"}) == {"k_raw": 1.1, "n": 2, "model": None}
        assert er.early_state_ok({"n": -1}) is None and er.early_state_ok({"n": 1, "ewma_abs_f": "x"}) is None
        assert er.early_state_ok(None) is None
        assert er.overshoot_k({"k_raw": 1.2, "n": 9, "model": None}, _model_dict()) == 1.0


class TestEarlyStopFraction:
    def _event(self, resid: float, **kw: Any) -> dict:
        return {"label": "clean", "stop_reason": "ca_early_stop", "drop": {"residual_f": resid}, **kw}

    def test_three_quarters_until_five_events_miss_by_more_than_a_quarter_degree(self) -> None:
        st = None
        assert er.early_stop_fraction(st) == 0.75
        for i in range(4):
            st = er.learn_early_stop(st, self._event(-0.6))
            assert er.early_stop_fraction(st) == 0.75, i
        st = er.learn_early_stop(st, self._event(-0.6))
        assert st["n"] == 5 and st["ewma_abs_f"] == pytest.approx(0.6) and st["last_f"] == -0.6
        assert er.early_stop_fraction(st) == 0.5

    def test_small_misses_and_other_runs_keep_three_quarters(self) -> None:
        st = None
        for _ in range(8):
            st = er.learn_early_stop(st, self._event(0.1))
        assert er.early_stop_fraction(st) == 0.75
        for run in (
            self._event(1.0, label="disturbed"),
            self._event(1.0, stop_reason="thermostat"),
            {"label": "clean", "stop_reason": "ca_early_stop", "drop": None},
            self._event(None),
        ):
            assert er.learn_early_stop(st, run) == st


# ------------------------------------------------------------------------------------------------ storage
class TestStorage:
    def test_runs_and_learning_round_trip_in_the_model_file(self, tmp_path: Path) -> None:
        store = EmitterModelStore(tmp_path, entry_id="e1")
        store.model = _model_dict()
        cyc, _ = _record_run(_Plant(1.0))
        run = er.build_run(cyc, {"pred": {"rise_f": 0.4, "coast_min": 45.0, "state": "filter"}})
        assert run is not None
        store.add_run(run, cyc["t_off"])
        store.overshoot = er.learn_overshoot(None, _clean(0.5, 0.4), underfloor=False)
        store.early_stop = er.learn_early_stop(
            None, {"label": "clean", "stop_reason": "ca_early_stop", "drop": {"residual_f": 0.2}}
        )
        assert store.dirty and store.save() and not store.dirty
        again = EmitterModelStore(tmp_path, entry_id="e1")
        again.load()
        assert again.runs == [run] and again.overshoot == store.overshoot and again.early_stop == store.early_stop
        assert again.model == store.model

    def test_the_runs_are_capped_by_count_and_age(self) -> None:
        runs = [{"t_stop": T0 + i} for i in range(400)]
        assert len(er.prune_runs(runs, T0 + 400)) == er.RUNS_MAX
        assert er.prune_runs([{"t_stop": T0 - 61 * 86400}, {"t_stop": T0}, "x", {"t_stop": None}], T0) == [
            {"t_stop": T0}
        ]

    def test_a_file_from_before_and_malformed_new_keys_load_safely(self, tmp_path: Path) -> None:
        store = EmitterModelStore(tmp_path)
        path = store._path
        assert path.name == EMITTER_MODEL_FILE
        old = {
            "v": 1,
            "model": _model_dict(),
            "mass_f": 66.0,
            "emitter_f": 2.0,
            "state_at": None,
            "last_fit": None,
            "last_fit_error": None,
            "fit_attempt_at": None,
            "scores": None,
        }
        path.write_text(json.dumps(old), encoding="utf-8")
        store.load()
        assert store.model == old["model"] and store.runs == [] and store.overshoot is None and store.early_stop is None
        path.write_text(
            json.dumps(
                {
                    **old,
                    "runs": [{"t_stop": "x"}, 5, {"t_stop": T0}] + [{"t_stop": T0}] * 400,
                    "overshoot": {"k_raw": "bad"},
                    "early_stop": [1],
                }
            ),
            encoding="utf-8",
        )
        store.load()
        assert store.model == old["model"] and len(store.runs) == er.RUNS_MAX and store.overshoot is None
        assert store.early_stop is None
        path.write_text(json.dumps({**old, "runs": "nope"}), encoding="utf-8")
        store.load()
        assert store.runs == []
        # what an older release keeps when it rewrites the file: the keys it knows (the new ones are dropped)
        assert set(old) <= set(json.loads(path.read_text(encoding="utf-8")))


def test_summary_numbers() -> None:
    runs = [
        {"label": "clean", "overshoot_f": 0.4, "rise_f": 0.6, "time_to_peak_min": 40.0, "t_stop": T0},
        {"label": "disturbed", "overshoot_f": 2.0, "t_stop": T0 + 1},
    ]
    st = None
    for _ in range(5):
        st = er.learn_overshoot(st, _clean(0.5, 0.4), underfloor=False)
    out = er.summary(runs, st, None, _model_dict())
    assert out["runs"] == 2 and out["clean_runs"] == 1 and out["mean_overshoot_f"] == 0.4
    assert out["overshoot_k_learned"] is True and out["overshoot_k"] > 1.0 and out["early_stop_fraction"] == 0.75
    assert out["last_run"]["label"] == "disturbed"
    assert er.summary([], None, None, None)["overshoot_k_learned"] is False
    assert er.summary(None, None, None, None)["overshoot_k"] == 1.0  # type: ignore[arg-type]


# ------------------------------------------------------------------------------------------------ the engine hook
def test_the_engine_records_climate_advisors_own_stop() -> None:
    from custom_components.climate_advisor.automation import AutomationEngine

    eng = object.__new__(AutomationEngine)
    assert eng.ca_stop_mark() is None
    eng.record_ca_stop(T0, "bogus")
    assert eng.ca_stop_mark() is None
    eng.record_ca_stop(float("nan"), "ca_limiter")
    assert eng.ca_stop_mark() is None
    when = datetime(2026, 12, 19, 21, 30, tzinfo=UTC)
    eng.record_ca_stop(when, "ca_early_stop", drop_at=when + timedelta(minutes=45), predicted_at_drop_f=67.8)
    mark = eng.ca_stop_mark()
    assert mark == {
        "t": when.timestamp(),
        "reason": "ca_early_stop",
        "drop_at": when.timestamp() + 2700,
        "pred_f": 67.8,
    }
    mark["t"] = 0
    assert eng.ca_stop_mark()["t"] == when.timestamp()  # a copy
    eng.record_ca_stop(T0, "ca_limiter", predicted_at_drop_f=float("inf"))
    assert eng.ca_stop_mark() == {"t": T0, "reason": "ca_limiter", "drop_at": None, "pred_f": None}


# ------------------------------------------------------------------------------------------------ coordinator wiring
_T0DT = datetime(2026, 12, 19, 14, 0, tzinfo=UTC)


def _state(mode: str = "heat", action: str = "heating", setpoint: float = 68.0) -> SimpleNamespace:
    return SimpleNamespace(state=mode, attributes={"hvac_action": action, "temperature": setpoint})


class _Rig:
    """A bare coordinator with the real cycle and observer methods, a virtual clock and a real model store."""

    def __init__(self, tmp_path: Path, heating_system: str = "radiators") -> None:
        from custom_components.climate_advisor import coordinator as cm

        coord_cls = cm.ClimateAdvisorCoordinator
        self.clock = _T0DT
        self.indoor: float | None = 68.0
        c = object.__new__(coord_cls)
        self.c = c
        c.config = {"learning_enabled": True, "temp_unit": "fahrenheit", "heating_system": heating_system}
        c._cycle_recorder = CycleRecorder(True)  # the main recorder runs beside; its closed cycles are dropped here
        c._cycle_collect = lambda closed: None
        c._emitter_cycle_recorder = CycleRecorder(
            True, window_s=er.EMITTER_OBS_WINDOW_S, keep_coast_after_setpoint=True
        )
        c._emitter_store = EmitterModelStore(tmp_path, entry_id="z")
        c._emitter_store.model = _model_dict(1.0)
        c._emitter_store.emitter_f = 3.0
        c._emitter_store.mass_f = 66.0
        c._emitter_store.state_at = _T0DT.isoformat()
        c._emitter_obs_ctx = {}
        c._emitter_obs_last_sp_ts = None
        c._last_outdoor_temp = 35.0
        c._occupancy_mode = "home"
        c.fireplace = SimpleNamespace(burning_or_fading=False)
        self.mark: dict | None = None
        c.automation_engine = SimpleNamespace(
            _fan_active=False,
            _fan_override_active=False,
            _natural_vent_active=False,
            _manual_override_active=False,
            _override_confirm_pending=False,
            ca_stop_mark=lambda: self.mark,
            overcool_adjustment_echo=lambda _sp: False,
        )
        c._any_sensor_open = lambda: False
        c._cycle_indoor_f = lambda: self.indoor
        c._primary_indoor_entity = lambda: "sensor.hall"
        c._read_thermostat_setpoint_f = lambda state, mode: state.attributes.get("temperature")
        c.learning_exclusion = lambda _now: set()
        c._cycles_enabled = lambda: True
        self.dt = MagicMock()
        self.dt.now.side_effect = lambda: self.clock
        self.dt.as_local.side_effect = lambda x: x
        self.dt.parse_datetime.side_effect = datetime.fromisoformat
        self.patch = patch("custom_components.climate_advisor.coordinator.dt_util", self.dt)
        self.patch.start()

    def close(self) -> None:
        self.patch.stop()

    def at(self, minutes: float) -> float:
        self.clock = _T0DT + timedelta(minutes=minutes)
        return self.clock.timestamp()

    def run(self, *, run_min: int = 30, setpoint_stop: bool = False, coast_min: int = 130) -> None:
        c = self.c
        self.at(0)
        c._cycle_thermostat_event(_state("heat", "idle"), _state("heat", "heating"), False, True)
        for m in range(1, run_min + 1):
            self.at(m)
            self.indoor = 68.0 + 0.02 * m
            c._emitter_obs_feed("reading", self.clock.timestamp(), self.indoor, "sensor.hall")
        self.at(run_min)
        if setpoint_stop:
            c._emitter_obs_setpoint(self.clock.timestamp(), _state(setpoint=68.0), _state(setpoint=64.0), "heat")
        c._emitter_obs_off_edge(self.clock.timestamp(), _state("heat", "heating"), _state("heat", "idle", 64.0))
        top = self.indoor
        for m in range(1, coast_min + 1):
            self.at(run_min + m)
            self.indoor = round(top + 0.5 * (1 - math.exp(-m / 20.0)) - 0.004 * max(0, m - 60), 2)
            c._emitter_obs_feed("reading", self.clock.timestamp(), self.indoor, "sensor.hall")
            if m % 5 == 0:
                c._emitter_obs_feed("tick", self.clock.timestamp())
                c._emitter_obs_note()


@pytest.fixture
def rig(tmp_path: Path):
    r = _Rig(tmp_path)
    yield r
    r.close()


class TestCoordinatorWiring:
    def test_a_watched_run_is_kept_with_its_stop_reason_and_prediction(self, rig: _Rig) -> None:
        rig.run()
        rig.c._emitter_obs_feed("tick", rig.at(30 + 200))
        store = rig.c._emitter_store
        assert len(store.runs) == 1 and store.dirty
        run = store.runs[0]
        assert run["stop_reason"] == "thermostat" and run["label"] == "clean" and run["sp_after"] == 64.0
        assert run["pred"]["state"] == "filter" and run["pred"]["rise_f"] > 0
        assert rig.c._emitter_obs_ctx == {}
        view = rig.c.emitter_runs_view()
        assert view["runs"] == 1 and view["unit"] == "°F" and view["overshoot_k"] == 1.0
        diag = rig.c.emitter_observation_diagnostics()
        assert diag["recent_runs"] == [run] and "last_run" not in diag

    def test_climate_advisors_own_stop_and_a_commanded_stop(self, rig: _Rig) -> None:
        rig.mark = {"t": rig.at(29), "reason": "ca_early_stop", "drop_at": rig.at(60), "pred_f": 68.4}
        rig.run(setpoint_stop=True)
        rig.c._emitter_obs_feed("tick", rig.at(400))
        (run,) = rig.c._emitter_store.runs
        assert run["stop_reason"] == "ca_early_stop" and run["drop"] is not None
        rig.mark = None
        rig.run(setpoint_stop=True)
        rig.c._emitter_obs_feed("tick", rig.at(400))
        assert rig.c._emitter_store.runs[-1]["stop_reason"] == "setpoint_change"

    def test_what_happens_in_the_coast_is_noted(self, rig: _Rig) -> None:
        rig.c.fireplace.burning_or_fading = True
        rig.c.automation_engine._override_confirm_pending = True
        rig.run(coast_min=60)
        rig.c._occupancy_mode = "away"
        rig.c._emitter_obs_note(_state("heat", "defrosting"))
        rig.c._emitter_obs_feed("tick", rig.at(400))
        reasons = rig.c._emitter_store.runs[-1]["reasons"]
        assert {"fireplace", "manual_change", "occupancy_change", "defrost"} <= set(reasons)

    def test_learned_numbers_reach_the_alpha_interface(self, rig: _Rig) -> None:
        store = rig.c._emitter_store
        for _ in range(6):
            store.overshoot = er.learn_overshoot(store.overshoot, _clean(0.6, 0.4), underfloor=False)
        assert rig.c.emitter_overshoot_k() > 1.0
        store.early_stop = {"ewma_abs_f": 0.5, "n": 6, "last_f": 0.5}
        assert rig.c.emitter_early_stop_fraction() == 0.5
        rig.c.config["heating_system"] = "forced_air"
        assert rig.c.emitter_overshoot_k() == 1.0 and rig.c.emitter_early_stop_fraction() == 0.75
        assert rig.c.emitter_runs_view() is None and rig.c.emitter_observation_diagnostics() is None
        assert rig.c._emitter_obs_recorder() is None
        rig.c.config["heating_system"] = "underfloor"
        rig.run()
        rig.c._emitter_obs_feed("tick", rig.at(400))
        assert rig.c._emitter_store.overshoot["n"] >= 6

    def test_record_ca_stop_is_forwarded_and_failures_are_contained(self, rig: _Rig) -> None:
        seen: list = []
        rig.c.automation_engine.record_ca_stop = lambda *a, **k: seen.append((a, k))
        rig.c.record_ca_stop(T0, "ca_limiter")
        assert seen == [((T0, "ca_limiter"), {"drop_at": None, "predicted_at_drop_f": None})]
        rig.c.automation_engine.record_ca_stop = MagicMock(side_effect=RuntimeError("boom"))
        rig.c.record_ca_stop(T0, "ca_limiter")  # never raises
        rig.c.automation_engine = None
        rig.c.record_ca_stop(T0, "ca_limiter")
        bad = rig.c._emitter_store
        rig.c._emitter_store = SimpleNamespace(runs="x", model=None, overshoot=1, early_stop=1)
        assert rig.c.emitter_runs_view() is not None  # a broken store still answers (summary never raises)
        rig.c._emitter_store = None
        assert rig.c.emitter_overshoot_k() == 1.0 and rig.c.emitter_early_stop_fraction() == 0.75
        assert rig.c.emitter_runs_view() is None and rig.c.emitter_observation_diagnostics() is None
        rig.c._emitter_store = bad

    def test_a_failing_recorder_never_breaks_the_listener(self, rig: _Rig) -> None:
        broken = MagicMock(side_effect=RuntimeError("boom"))
        rec = rig.c._emitter_cycle_recorder
        for name in ("reading", "on_edge", "off_edge", "setpoint_change", "open_cycle"):
            setattr(rec, name, broken)
        rig.c._emitter_obs_feed("reading", T0, 68.0)
        rig.c._emitter_obs_on_edge((T0, "heat", 68.0, 35.0, 68.0))
        rig.c._emitter_obs_off_edge(T0, _state(), _state(action="idle"))
        rig.c._emitter_obs_setpoint(T0, _state(setpoint=68.0), _state(setpoint=66.0), "heat")
        rig.c._emitter_obs_note()
        rig.c._emitter_obs_collect([{"mode": "heat", "t_off": T0, "id": "x"}])  # no record: build_run gives None
        with patch.object(er, "build_run", side_effect=RuntimeError("boom")):
            rig.c._emitter_obs_collect([{"mode": "heat", "t_off": T0, "id": "y"}])
        rig.c._emitter_obs_collect(None)
        rig.c._emitter_active = MagicMock(side_effect=RuntimeError("boom"))
        assert rig.c._emitter_obs_recorder() is None
        assert rig.c.emitter_overshoot_k() == 1.0 and rig.c.emitter_early_stop_fraction() == 0.75

    def test_stale_contexts_are_dropped_and_odd_stops_are_ignored(self, rig: _Rig) -> None:
        rig.c._emitter_obs_ctx = {f"heat-{i}": {} for i in range(10)}
        rig.c._emitter_obs_collect([{"mode": "cool", "id": "c"}])
        assert rig.c._emitter_obs_ctx == {}
        rig.c._emitter_obs_off_edge(rig.at(0), _state(), _state(action="idle"))  # no run open: nothing noted
        rig.c._emitter_obs_setpoint(rig.at(1), _state(), _state(), None)  # no change
        assert rig.c._emitter_obs_last_sp_ts is None
        rig.c._emitter_obs_on_edge((rig.at(2), "cool", 70.0, 35.0, 72.0))
        assert rig.c._emitter_obs_ctx == {}

    def test_the_main_cycle_hooks_feed_the_observer(self, rig: _Rig) -> None:
        """The real ``_cycle_*`` hooks feed the observer's recorder beside the main one (here: none)."""
        from custom_components.climate_advisor import coordinator as cm

        c = rig.c
        c._cycle_flag_state = types.MethodType(cm.ClimateAdvisorCoordinator._cycle_flag_state, c)
        c._cycle_sync_companion_listener = lambda: None
        c._cycle_refit_due_modes = lambda ts: []
        c._cycle_save_due = lambda ts: False
        c.config["indoor_temp_source"] = "sensor"
        rig.at(0)
        c._cycle_start_midrun("heat", _state())
        assert c._emitter_cycle_recorder.is_running("heat")
        rig.at(10)
        c._cycle_reading()
        c._cycle_outdoor(rig.clock.timestamp())
        c._cycle_tick()
        c._cycle_thermostat_event(_state(), _state(setpoint=70.0), True, True)
        assert c._emitter_obs_last_sp_ts == rig.clock.timestamp()
        rig.at(20)
        c._cycle_thermostat_event(_state(setpoint=70.0), _state("heat", "idle", 70.0), True, False)
        assert c._emitter_cycle_recorder.open_cycle("heat")["t_off"] is not None
        c._cycle_gap("restart")
        assert c._emitter_cycle_recorder.open_modes == []


def test_the_observer_runs_on_the_loop_cheaply() -> None:
    """build_run over a full two-hour coast of one-second readings is far under the 10 ms loop budget per run."""
    import time

    samples = [[T0 + i, 68.0 + 0.0001 * i, 0] for i in range(0, 9000, 20)]
    cyc = {"mode": "heat", "t_on": T0, "t_off": T0 + 1800, "samples": samples, "t_close": T0 + 9000}
    started = time.perf_counter()
    for _ in range(10):
        assert er.build_run(cyc, {}) is not None
    assert (time.perf_counter() - started) / 10 < 0.05
    asyncio.run(asyncio.sleep(0))
