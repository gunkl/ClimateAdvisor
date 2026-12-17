"""Issue #1914 (part B): mechanical ventilation (ERV / HRV) in the v4 house model.

Occupant view: in a house with an ERV, the hours it runs - recovering heat, or bringing outdoor air in around its
core (bypass) - are no longer learned as the house itself leaking. v4 learns two extra leak terms, ``a_v`` (heat
recovery) and ``a_b`` (outdoor air), from the chart log's ``vent_on`` / ``vent_bypass`` shares, so the envelope
leak ``a_o`` stays the house's own and the forecast is right whether the ventilator runs or not. Models saved before
the terms existed keep loading, unchanged.

The synthetic house is simulated by an independent implementation of the physics (this file), not the module.
"""

from __future__ import annotations

import dataclasses
import math
import random
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor import predictor_v4 as p4
from custom_components.climate_advisor import v4_shadow
from custom_components.climate_advisor.predictor_v4 import V4Input, V4Sample

TZ = ZoneInfo("America/Los_Angeles")
HALL = "sensor.hall"
DT = 0.25
T0 = datetime(2026, 10, 1, 0, 0, tzinfo=TZ)

TRUE_HOUSE = {
    "a_o": 0.04,
    "a_w": 0.15,
    "a_f": 0.5,
    "c_hm": 0.8,
    "c_mh": 0.3,
    "s": 0.6,
    "phase": 1.0,
    "q_h": 9.0,
    "q_c": 11.0,
    "a_v": 0.06,
    "a_b": 0.30,
}


def _sun(hour: float, phase: float) -> float:
    e = hour - phase
    return math.sin((e - 8.0) / 10.0 * math.pi) if 8.0 <= e < 18.0 else 0.0


def _vent(ts: datetime) -> tuple[float, float]:
    """The ERV schedule: heat recovery overnight (part of the hour on the shoulders), bypass on some evenings."""
    lt = ts.astimezone(TZ)
    h = lt.hour
    recovery = 1.0 if (h >= 23 or h < 6) else 0.5 if h == 6 else 0.0
    bypass = 1.0 if (18 <= h < 22 and lt.day % 2 == 0) else 0.0
    return recovery, bypass


def _outdoor(ts: datetime) -> float:
    lt = ts.astimezone(TZ)
    h = lt.hour + lt.minute / 60.0
    day = (ts - datetime(2026, 1, 1, tzinfo=UTC)).total_seconds() / 86400.0
    return 50.0 + 9.0 * math.sin((h - 9.0) / 24.0 * 2 * math.pi) + 4.0 * math.sin(day / 3.7 * 2 * math.pi)


def simulate(days: float, *, house=None, vent_fn=_vent, noise: float = 0.03, seed: int = 11):
    """15-min samples of a heated house with a ventilator; ``(samples, truth)``. Heats to 68 F by day, 64 F at night
    with whole 15-min bursts (start 1 F below, stop 0.5 F above)."""
    hp = house or TRUE_HOUSE
    rng = random.Random(seed)
    h = m = 66.0
    mode = 0
    out_samples: list[V4Sample] = []
    truth: dict[datetime, float] = {}
    for k in range(1, int(days * 96) + 1):
        ts = (T0.astimezone(UTC) + timedelta(minutes=15 * k)).astimezone(TZ)
        lt = ts.astimezone(TZ)
        hsp = 64.0 if (lt.hour >= 22 or lt.hour < 6) else 68.0
        if mode == 1 and h >= hsp + 0.5:
            mode = 0
        if mode == 0 and h <= hsp - 1.0:
            mode = 1
        uh = 1.0 if mode == 1 else 0.0
        o = _outdoor(ts)
        vent, bypass = vent_fn(ts)
        leak = hp["a_o"] + hp["a_v"] * vent + hp["a_b"] * bypass
        sun = _sun(lt.hour + lt.minute / 60.0, hp["phase"])
        dh = leak * (o - h) + hp["c_hm"] * (m - h) + hp["s"] * sun + hp["q_h"] * uh
        dm = hp["c_mh"] * (h - m)
        h += dh * DT
        m += dm * DT
        out_samples.append(
            V4Sample(
                ts=ts,
                outdoor_f=round(o, 2),
                forecast_outdoor_f=None,
                hvac_action="heating" if uh else "idle",
                fan_running=False,
                windows_open=False,
                heat_sp_f=hsp,
                cool_sp_f=None,
                readings={HALL: round(h + rng.gauss(0, noise), 2)},
                heat_duty=uh,
                cool_duty=0.0,
                vent=vent,
                bypass=bypass,
            )
        )
        truth[ts] = h
    return out_samples, truth


SPLIT = 14 * 96


@pytest.fixture(scope="module")
def vent_fits():
    """The same history fitted with the ventilation recorded, and blind to it (what v4 did before #1914)."""
    samples, truth = simulate(18)
    train = samples[:SPLIT]
    now = samples[SPLIT].ts
    seen = p4.fit(train, primary=HALL, sensors=[HALL], tz=TZ, now=now)
    blind_train = [dataclasses.replace(s, vent=0.0, bypass=0.0) for s in train]
    blind = p4.fit(blind_train, primary=HALL, sensors=[HALL], tz=TZ, now=now)
    return seen, blind, samples, truth


def _inputs(samples, i, n, *, with_vent=True):
    return [
        V4Input(
            ts=s.ts,
            outdoor_f=s.outdoor_f,
            heat_sp_f=s.heat_sp_f,
            cool_sp_f=None,
            vent=s.vent if with_vent else 0.0,
            bypass=s.bypass if with_vent else 0.0,
        )
        for s in samples[i + 1 : i + 1 + n]
    ]


# ------------------------------------------------------------------------------------------------ learning
class TestLearning:
    def test_ventilation_is_learned_and_the_house_leak_stays_the_houses_own(self, vent_fits):
        seen, blind, _s, _t = vent_fits
        assert seen.confidence in ("low", "ok")
        assert "h/a_v" not in seen.fit["frozen"] and "h/a_b" not in seen.fit["frozen"]
        assert seen.house["a_o"] == pytest.approx(TRUE_HOUSE["a_o"], rel=0.3)
        assert seen.house["a_v"] == pytest.approx(TRUE_HOUSE["a_v"], abs=0.04)
        assert seen.house["a_b"] == pytest.approx(TRUE_HOUSE["a_b"], rel=0.35)

    def test_a_fit_blind_to_the_ventilator_learns_a_leakier_house(self, vent_fits):
        """The bug in the issue: ERV hours folded into the envelope leak."""
        seen, blind, _s, _t = vent_fits
        assert {"h/a_v", "h/a_b"} <= set(blind.fit["frozen"])
        assert blind.house["a_o"] > 1.3 * TRUE_HOUSE["a_o"]
        assert abs(seen.house["a_o"] - TRUE_HOUSE["a_o"]) < abs(blind.house["a_o"] - TRUE_HOUSE["a_o"])

    def test_the_forecast_with_the_planned_ventilation_beats_one_without(self, vent_fits):
        seen, _blind, samples, truth = vent_fits
        err_with, err_without = [], []
        for i in range(SPLIT, len(samples) - 49, 8):
            for flag, errs in ((True, err_with), (False, err_without)):
                pred = p4.predict(
                    seen,
                    now=samples[i].ts,
                    readings=samples[i].readings,
                    mass_f=None,
                    inputs=_inputs(samples, i, 32, with_vent=flag),
                    tz=TZ,
                )
                assert pred is not None
                errs.append(abs(pred[HALL][-1][1] - truth[samples[i + 32].ts]))
        assert sum(err_with) < 0.8 * sum(err_without)

    def test_the_learned_rates_are_exported_in_v3_sign(self, vent_fits):
        seen, blind, _s, _t = vent_fits
        rates = p4.control_rates(seen)
        a_o = seen.house["a_o"]
        assert rates["k_vent_mech"] == pytest.approx(-(a_o + seen.house["a_v"]))
        assert rates["k_vent_bypass"] == pytest.approx(-(a_o + seen.house["a_b"]))
        # no data behind them: their start value is not a measurement, nothing is exported
        blind_rates = p4.control_rates(blind)
        assert "k_vent_mech" not in blind_rates and "k_vent_bypass" not in blind_rates


class TestFreezeGate:
    def test_a_term_whose_mode_never_ran_stays_at_its_start(self):
        # bypass on some evenings, heat recovery never: only the bypass term is learned
        samples, _ = simulate(6, vent_fn=lambda ts: (0.0, _vent(ts)[1]))
        m = p4.fit(samples, primary=HALL, sensors=[HALL], tz=TZ, now=samples[-1].ts, max_iterations=20)
        assert "h/a_v" in m.fit["frozen"] and "h/a_b" not in m.fit["frozen"]
        assert m.house["a_v"] == p4.HOUSE_START["a_v"]

    def test_no_data_params_freeze_each_term_on_its_own(self):
        class Prob:
            win_steps = fan_steps = heat_steps = cool_steps = 100
            vent_steps = p4.GATE_MIN_MODE_STEPS
            bypass_steps = p4.GATE_MIN_MODE_STEPS - 1

        frozen = p4._no_data_params(Prob(), 0, True, True)  # type: ignore[arg-type]
        assert ("h", "a_b") in frozen and ("h", "a_v") not in frozen

    def test_a_learned_term_is_carried_through_a_window_without_the_ventilator(self, vent_fits):
        """A winter with bypass locked out keeps what the fall taught (the #1525 carry), not the start value."""
        seen, _blind, _s, _t = vent_fits
        quiet, _ = simulate(6, vent_fn=lambda ts: (0.0, 0.0), seed=5)
        m = p4.fit(quiet, primary=HALL, sensors=[HALL], tz=TZ, now=quiet[-1].ts, max_iterations=20, carry_from=seen)
        assert m.house["a_b"] == pytest.approx(seen.house["a_b"])
        assert "h/a_b" in m.fit["carried_params"] and "h/a_b" not in m.fit["frozen"]


# ------------------------------------------------------------------------------------------------ old models
def _old_dict(model: p4.V4Model) -> dict:
    d = p4.to_dict(model)
    for k in p4.VENT_HOUSE_KEYS:
        d["house"].pop(k)
    d["fit"]["frozen"] = [x for x in d["fit"]["frozen"] if x not in ("h/a_v", "h/a_b")]
    return d


class TestOldModels:
    @pytest.fixture(scope="class")
    def old(self):
        samples, _ = simulate(12, vent_fn=lambda ts: (0.0, 0.0))
        m = p4.fit(samples[: 11 * 96], primary=HALL, sensors=[HALL], tz=TZ, now=samples[11 * 96].ts)
        return _old_dict(m), samples

    def test_a_model_saved_before_the_terms_loads_with_them_unlearned(self, old):
        d, _ = old
        m = p4.from_dict(d)
        assert m is not None
        assert m.house["a_v"] == p4.HOUSE_START["a_v"] and m.house["a_b"] == p4.HOUSE_START["a_b"]
        assert {"h/a_v", "h/a_b"} <= set(m.fit["frozen"])
        assert "k_vent_mech" not in p4.control_rates(m)
        # nothing it learned is lost: the other terms are read as stored
        assert {k: m.house[k] for k in p4.HOUSE_KEYS} == d["house"]

    def test_it_predicts_exactly_what_the_nine_term_rollout_does(self, old):
        d, samples = old
        m = p4.from_dict(d)
        assert m is not None
        i = 11 * 96
        inputs = _inputs(samples, i, 48, with_vent=False)
        pred = p4.predict(m, now=samples[i].ts, readings=samples[i].readings, mass_f=66.0, inputs=inputs, tz=TZ)
        assert pred is not None
        roll = p4.rollout(
            [d["house"][k] for k in p4.HOUSE_KEYS],
            [],
            h0=samples[i].readings[HALL],
            m0=66.0,
            b0=[],
            out=p4._corrected_outdoor(
                m.forecast,
                raw=[x.outdoor_f for x in inputs],
                hours=[p4._local_hour(x.ts, TZ) for x in inputs],
                lead_h=[(x.ts.timestamp() - samples[i].ts.timestamp()) / 3600.0 for x in inputs],
                now_hour=p4._local_hour(samples[i].ts, TZ),
                outdoor_now=None,
                forecast_now=None,
            ),
            win=[0.0] * len(inputs),
            fan=[0.0] * len(inputs),
            hours=[p4._local_hour(x.ts, TZ) for x in inputs],
            thermostat=m.thermostat,
            heat_sp=[x.heat_sp_f for x in inputs],
            cool_sp=[None] * len(inputs),
        )
        assert [v for _, v in pred[HALL]] == roll.primary

    def test_a_round_trip_keeps_the_terms_unlearned(self, old):
        d, _ = old
        again = p4.from_dict(p4.to_dict(p4.from_dict(d)))  # type: ignore[arg-type]
        assert again is not None
        assert again.fit["frozen"].count("h/a_v") == 1 and again.fit["frozen"].count("h/a_b") == 1

    @pytest.mark.parametrize(
        ("key", "value"),
        [("a_v", "x"), ("a_v", 5.0), ("a_b", -0.1), ("a_b", float("nan")), ("a_o", None)],
    )
    def test_a_malformed_term_still_rejects_the_model(self, old, key, value):
        d, _ = old
        bad = {**d, "house": {**d["house"], key: value}}
        assert p4.from_dict(bad) is None

    def test_a_missing_base_term_still_rejects_the_model(self, old):
        d, _ = old
        house = dict(d["house"])
        house.pop("a_f")
        assert p4.from_dict({**d, "house": house}) is None


# ------------------------------------------------------------------------------------------------ chart log
def _row(ts: datetime, **extra) -> dict:
    return {
        "ts": ts.isoformat(),
        "indoor": 68.0,
        "outdoor": 50.0,
        "hvac": "idle",
        "fan_running": False,
        "windows_open": False,
        **extra,
    }


class TestChartLog:
    def test_the_ventilation_columns_are_read(self):
        rows = [_row(T0 + timedelta(minutes=5 * k), vent_on=0.75, vent_bypass=0.5) for k in range(13)]
        samples = p4.samples_from_chart_log(rows, tz=TZ)
        assert samples
        assert all(s.vent == 0.75 and s.bypass == 0.5 for s in samples)

    def test_rows_without_the_columns_are_the_ventilator_off(self):
        rows = [_row(T0 + timedelta(minutes=5 * k)) for k in range(13)]
        samples = p4.samples_from_chart_log(rows, tz=TZ)
        assert samples
        assert all(s.vent == 0.0 and s.bypass == 0.0 for s in samples)

    def test_shares_are_clamped_and_a_bool_counts_all_or_nothing(self):
        rows = [_row(T0 + timedelta(minutes=5 * k), vent_on=True, vent_bypass=3.0) for k in range(13)]
        samples = p4.samples_from_chart_log(rows, tz=TZ)
        assert samples and all(s.vent == 1.0 and s.bypass == 1.0 for s in samples)


# ------------------------------------------------------------------------------------------------ live inputs
class TestBuildInputs:
    NOW = datetime(2026, 10, 5, 12, 0, tzinfo=TZ)

    def _build(self, **kw):
        hourly = [(self.NOW + timedelta(hours=h), 50.0) for h in range(0, 8)]
        return v4_shadow.build_inputs(
            now=self.NOW, hourly=hourly, band=[(self.NOW, 66.0, 74.0)], horizon_hours=6, step_min=15, **kw
        )

    def test_without_a_plan_the_ventilator_is_off(self):
        assert all(i.vent == 0.0 and i.bypass == 0.0 for i in self._build())

    def test_each_step_takes_its_hours_planned_shares(self):
        plan = [(self.NOW + timedelta(hours=1), 1.0, 0.0), (self.NOW + timedelta(hours=2), 0.25, 0.5)]
        inputs = self._build(ventilation=plan)
        by_ts = {i.ts: (i.vent, i.bypass) for i in inputs}
        # the step ENDING at 13:00 is still the 12:00 hour (not planned): off
        assert by_ts[self.NOW + timedelta(hours=1)] == (0.0, 0.0)
        assert by_ts[self.NOW + timedelta(hours=1, minutes=15)] == (1.0, 0.0)
        assert by_ts[self.NOW + timedelta(hours=2)] == (1.0, 0.0)
        assert by_ts[self.NOW + timedelta(hours=2, minutes=30)] == (0.25, 0.5)
        assert by_ts[self.NOW + timedelta(hours=3, minutes=15)] == (0.0, 0.0)

    def test_a_malformed_plan_entry_is_skipped(self):
        plan = [("13:00", 1.0, 1.0), (self.NOW.replace(tzinfo=None), 1.0, 1.0), (self.NOW + timedelta(hours=1), "x", 0)]
        assert all(i.vent == 0.0 and i.bypass == 0.0 for i in self._build(ventilation=plan))

    def test_the_rollout_without_ventilation_is_unchanged_by_the_terms(self):
        """A nine-term house and the eleven-term one give the same steps while the ventilator is off."""
        nine = [TRUE_HOUSE[k] for k in p4.HOUSE_KEYS]
        eleven = [TRUE_HOUSE[k] for k in p4.MODEL_HOUSE_KEYS]
        common = {"h0": 66.0, "m0": 66.0, "b0": [], "out": [50.0] * 8, "win": [0.0] * 8, "fan": [0.0] * 8}
        a = p4.rollout(nine, [], hours=[float(h) for h in range(8)], **common)
        b = p4.rollout(eleven, [], hours=[float(h) for h in range(8)], vent=[0.0] * 8, bypass=[0.0] * 8, **common)
        c = p4.rollout(eleven, [], hours=[float(h) for h in range(8)], vent=[1.0] * 8, **common)
        assert a.primary == b.primary
        assert c.primary[-1] < a.primary[-1]  # recovery on a cold day loses a little heat


# ------------------------------------------------------------------------------------------------ stored-dict readers
class TestStoredDictReaders:
    def test_model_rates_reads_an_old_stored_model_and_a_learned_one(self, vent_fits):
        from custom_components.climate_advisor import source_learning

        seen, _blind, _s, _t = vent_fits
        new = p4.to_dict(seen)
        old = _old_dict(seen)
        rates_new = source_learning.model_rates(new)
        rates_old = source_learning.model_rates(old)
        assert rates_new is not None and rates_old is not None
        assert rates_new["k_vent_mech"] == pytest.approx(-(seen.house["a_o"] + seen.house["a_v"]))
        assert "k_vent_mech" not in rates_old and "k_vent_bypass" not in rates_old
        assert rates_old["k_passive"] == rates_new["k_passive"]

    def test_the_radiator_model_keeps_its_own_nine_terms(self):
        """The radiator / underfloor model does not learn v4's ventilation terms: its fit and stored house unchanged."""
        from custom_components.climate_advisor import predictor_emitter as pe

        samples, _ = simulate(6, vent_fn=lambda ts: (0.0, 0.0))
        m = pe.fit(samples, primary=HALL, tz=TZ, now=samples[-1].ts, max_iterations=10)
        assert not {"a_v", "a_b"} & set(m.fit["frozen"])
        assert list(pe.to_dict(m)["house"]) == [*p4.HOUSE_KEYS, "tau_e"]
        assert pe.from_dict(pe.to_dict(m)) is not None
        assert "k_vent_mech" not in pe.control_rates(m)
