"""Issue #2149 (alpha): an electric heater's own power reading as Heating Output.

Occupant view: a plug-in heater runs on medium most days and on high now and then. With its power sensor chosen,
Climate Advisor learns the heater whatever its size, plans with the setting it runs at now, and counts nothing it could
not read.
A home without a power sensor learns and plans exactly as before.
"""

from __future__ import annotations

import copy
import random
import sys
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import emitter_shadow, heating_demand_live, prediction_engines, v4_shadow  # noqa: E402
from custom_components.climate_advisor import heater_power as hp  # noqa: E402
from custom_components.climate_advisor import heater_power_live as hpl  # noqa: E402
from custom_components.climate_advisor import heating_output as ho  # noqa: E402
from custom_components.climate_advisor import predictor_v4 as p4  # noqa: E402
from custom_components.climate_advisor.chart_data import CHART_LOG_STATE_LOG_STRIPPED_KEYS  # noqa: E402
from custom_components.climate_advisor.chart_live import ChartLive  # noqa: E402
from custom_components.climate_advisor.chart_log import ChartStateLog  # noqa: E402
from custom_components.climate_advisor.v4_live import ForecastHost  # noqa: E402

PLUG = "sensor.heater_power"
MAIN = "climate.main"
CFG = {"climate_entity": MAIN, ho.CONF_HEATING_OUTPUT_ENTITY: PLUG}
T0 = datetime(2026, 1, 5, tzinfo=UTC)
E0 = T0.timestamp()


@pytest.fixture(autouse=True)
def _power_units(monkeypatch):
    """Home Assistant's converter, as far as these tests need it (tests_ha uses the real one)."""
    scale = {"W": 1.0, "kW": 1000.0, "mW": 0.001}
    module = ModuleType("homeassistant.util.unit_conversion")
    module.PowerConverter = SimpleNamespace(
        VALID_UNITS=set(scale), convert=lambda value, unit, to: value * scale[unit] / scale[to]
    )
    monkeypatch.setitem(sys.modules, module.__name__, module)


def _col(value, unit="W", *, cfg=CFG, action="heating", source=MAIN):
    state = SimpleNamespace(state=value, attributes={"unit_of_measurement": unit} if unit else {})
    return ho.row_column(lambda _e: state, cfg, action=action, source=source)


def _row(minute, hvac, **kw):
    base = {"fan": False, "indoor": 70.0, "outdoor": 40.0, "windows_open": False, "lower": 70.0, "upper": 76.0}
    return {"ts": (T0 + timedelta(minutes=minute)).isoformat(), "hvac": hvac, **base, **kw}


def _runs(*powers, start=0, on=60, off=60):
    """One heating run per given wattage, ``on`` minutes each, then idle."""
    rows = []
    for k, watts in enumerate(powers):
        at = start + k * (on + off)
        rows += [_row(at, "heating", heat_w=watts), _row(at + on, "idle")]
    return rows


def _timed(rows):
    return hp.timed_rows(rows)


def _samples(rows, **kw):
    return {round((s.ts.timestamp() - E0) / 60): s for s in p4.samples_from_chart_log(rows, tz=UTC, **kw)}


# ------------------------------------------------------------------------------------------------ the chart row
class TestColumn:
    @pytest.mark.parametrize(
        ("value", "unit", "watts"),
        [("750.4", "W", 750.4), ("1.34", "kW", 1340.0), ("-3", "W", 0.0), ("0", "W", 0.0), ("unavailable", "W", None)]
        + [("nan", "W", None), ("inf", "kW", None)],
    )
    def test_a_power_sensor_is_kept_in_watts(self, value, unit, watts):
        assert _col(value, unit) == {"heat_w": watts}

    @pytest.mark.parametrize("unit", ["%", None, "kWh", "Hz"])
    def test_anything_else_is_the_percentage_it_was(self, unit):
        assert _col("40", unit) == {"heat_out": 0.4}

    def test_only_the_main_thermostat_while_it_heats(self):
        assert _col("750", action="idle") == _col("750", source="climate.extra") == {}
        assert _col("750", cfg={"climate_entity": MAIN}) == {}

    @pytest.mark.parametrize(
        ("last", "now", "expected"),
        [(750.0, 780.0, False), (750.0, 1340.0, True), (0.0, 750.0, True), (750.0, 0.0, True), (0.0, 0.0, False)]
        + [(None, None, False), (750.0, None, True), (None, 750.0, True), (40.0, 45.0, True), (4000.0, 4100.0, False)],
    )
    def test_a_new_row_needs_a_tenth_more_or_less(self, last, now, expected):
        assert ho.needs_row({"heat_w": last}, {"heat_w": now}) is expected

    def test_a_row_is_written_when_the_kind_of_reading_changes(self):
        assert ho.needs_row({"heat_out": 0.5}, {"heat_w": 750.0}) and ho.needs_row({"heat_w": 750.0}, {"heat_out": 0.5})

    def test_the_log_keeps_it_and_the_chart_does_not_send_it(self, tmp_path):
        log = ChartStateLog(tmp_path)
        base = {"hvac": "heating", "fan": False, "indoor": 70.0, "outdoor": 40.0}
        log.append(**base)
        assert "heat_w" not in log.last_entry()
        log.append(**base, heat_w=None)
        assert log.last_entry()["heat_w"] is None
        log.append(**base, heat_w=750.4)
        assert log.last_entry()["heat_w"] == 750.4
        assert "heat_w" in CHART_LOG_STATE_LOG_STRIPPED_KEYS


# ------------------------------------------------------------------------------------------ what the rows say
class TestLevels:
    @pytest.mark.parametrize("low,high", [(400.0, 800.0), (750.0, 1340.0), (2000.0, 3000.0), (3.0, 9.0)])
    def test_the_usual_and_the_highest_setting_of_any_size(self, low, high):
        assert hp.levels(_timed(_runs(low, low, high, low))) == hp.Levels(low, high)

    def test_a_spike_is_not_a_level(self):
        rows = _runs(750.0, 750.0, 750.0) + [_row(400, "heating", heat_w=750.0), _row(420, "heating", heat_w=9000.0)]
        rows += [_row(425, "heating", heat_w=750.0), _row(480, "idle")]
        assert hp.levels(_timed(rows)) == hp.Levels(750.0, 750.0)

    def test_too_little_heating_says_nothing(self):
        assert hp.levels(_timed(_runs(750.0, on=20))) is None
        assert hp.levels([]) is None

    def test_a_heater_that_is_off_does_not_pull_the_usual_power_down(self):
        assert hp.levels(_timed(_runs(1.0, 1.0, 1.0, 1.0, 750.0))) == hp.Levels(750.0, 750.0)

    def test_time_learning_was_masked_does_not_count(self):
        masked = [{**r, "learn_excl": ["paused"]} for r in _runs(1340.0, 1340.0, 1340.0)]
        assert hp.levels(_timed(masked + _runs(750.0, 750.0, start=400))) == hp.Levels(750.0, 750.0)

    def test_the_newest_kind_of_reading_decides(self):
        shares = [_row(600, "heating", heat_out=0.5), _row(660, "idle")]
        assert hp.levels(_timed(_runs(750.0) + shares)) is None
        assert hp.levels(_timed(shares + _runs(750.0, start=700))) == hp.Levels(750.0, 750.0)


class TestSamples:
    def test_heat_is_the_share_of_the_usual_power_and_may_be_more(self):
        s = _samples(_runs(750.0, 750.0, 1500.0))
        assert s[30].heat_duty == 1.0 and s[30].heat_on == 1.0
        assert s[285].heat_duty == 2.0 and s[285].heat_on == 1.0 and p4._heat_u(s[285]) == 2.0
        assert s[90].heat_duty == 0.0 and s[90].heat_on == 0.0

    def test_the_first_minutes_count_at_the_power_the_run_settles_at(self):
        rows = _runs(750.0, 750.0) + [_row(300, "heating", heat_w=0.0), _row(305, "heating", heat_w=750.0)]
        s = _samples([*rows, _row(330, "idle")])
        assert s[315].heat_duty == 1.0

    def test_a_run_too_short_to_read_counts_at_the_level_before_it(self):
        s = _samples([*_runs(750.0, 750.0), _row(301, "heating", heat_w=0.0), _row(305, "idle"), _row(330, "idle")])
        assert s[315].heat_duty == pytest.approx(4 / 15)

    def test_a_cut_out_heater_gives_no_heat_and_its_time_is_kept(self):
        rows = _runs(750.0, 750.0) + [_row(300, "heating", heat_w=750.0), _row(330, "heating", heat_w=0.4)]
        s = _samples([*rows, _row(390, "idle")])
        assert s[330].heat_duty == 1.0 and s[360].heat_duty == 0.0 and s[360].heat_on == 1.0

    def test_unread_time_is_left_out_never_full(self):
        rows = _runs(750.0, 750.0) + [_row(300, "heating", heat_w=750.0), _row(330, "heating", heat_w=None)]
        s = _samples([*rows, _row(390, "idle"), _row(420, "idle")])
        assert s[330].heat_duty == 1.0 and 345 not in s and 375 not in s and s[405].heat_duty == 0.0

    def test_percentages_and_watts_never_mix(self):
        share = [_row(300, "heating", heat_out=0.5), _row(360, "idle")]
        s = _samples(_runs(750.0) + share + _runs(750.0, start=420))
        assert s[30].heat_duty == 1.0 and 330 not in s and s[450].heat_duty == 1.0
        s = _samples([_row(0, "heating", heat_out=0.8), _row(60, "idle"), *_runs(750.0, start=120), *share])
        assert s[30].heat_duty == pytest.approx(0.8) and 150 not in s and s[330].heat_duty == pytest.approx(0.5)
        assert s[330].heat_on is None

    def test_run_lengths_belong_to_the_thermostat_not_to_the_power(self):
        rows = _runs(*[1500.0, 750.0, 750.0] * 4, on=60, off=60)
        samples = p4.samples_from_chart_log(rows, tz=UTC, heat_ref_w=1500.0)
        at = next(i for i, s in enumerate(samples) if s.ts == T0 + timedelta(minutes=165))
        assert p4.run_state_at(samples, at) == (1, 45.0)  # half power: still 45 minutes on

    def test_a_home_without_a_power_sensor_gets_the_very_same_samples(self):
        rng = random.Random(3)
        rows = [_row(7 * k, rng.choice(["heating", "idle", "cooling"])) for k in range(300)]
        shares = [{**r, "heat_out": rng.random()} if r["hvac"] == "heating" else r for r in rows]
        for case in (rows, shares):
            assert all(s.heat_on is None for s in p4.samples_from_chart_log(case, tz=UTC))


class TestCurrentLevel:
    def test_the_setting_in_use_counts_once_it_held(self):
        rows = [*_runs(750.0), _row(200, "heating", heat_w=750.0), _row(230, "heating", heat_w=1340.0)]

        def level(minute, rows=rows):
            return hp.current_level(_timed(rows), E0 + minute * 60, 750.0)

        assert level(231) == 750.0  # a step a minute old may be a spike
        assert level(237) == 1340.0
        assert level(2000, [*rows, _row(300, "idle")]) == 1340.0  # idle: the last run's
        assert level(20, [_row(0, "idle")]) is None

    def test_a_cut_out_or_an_unread_heater_keeps_the_last_level(self):
        for watts in (0.0, 0.6, None):
            rows = [*_runs(750.0), _row(200, "heating", heat_w=watts), _row(290, "idle")]
            assert hp.current_level(_timed(rows), E0 + 300 * 60, 750.0) == 750.0

    @pytest.mark.parametrize("cycle", [(1340.0, 0.0), (1340.0, 1190.0)])
    def test_a_heater_that_cycles_or_wobbles_every_few_minutes_still_has_a_level(self, cycle):
        rows = [*_runs(750.0)] + [_row(200 + 5 * k, "heating", heat_w=cycle[k % 2]) for k in range(9)]
        level = hp.current_level(_timed([*rows, _row(245, "idle")]), E0 + 300 * 60, 750.0)
        assert level in cycle and level > 1000

    def test_a_short_spike_never_becomes_the_level(self):
        rows = [*_runs(750.0)] + [_row(200 + 5 * k, "heating", heat_w=(4000.0 if k == 4 else 750.0)) for k in range(6)]
        for minute in (221, 224, 226, 400):
            assert hp.current_level(_timed(rows), E0 + minute * 60, 750.0) == 750.0

    def test_odd_rows_are_left_out(self):
        rows = [{"ts": "nonsense"}, {"ts": 5}, {"ts": "2026-01-05T00:00:00"}, {}, _row(0, "heating", heat_w=True)]
        assert len(_timed(rows)) == 1 and hp.levels(_timed(rows)) is None
        assert hp.shares(_timed([_row(0, "heating", heat_w=0.0), _row(2, "idle")]), 750.0)[0] is None
        assert hp.levels(_timed([_row(0, "heating", heat_w=None), _row(60, "idle")])) is None
        away = [_row(0, "heating", heat_w=750.0), _row(300, "heating", heat_w=750.0), _row(330, "idle")]
        assert hp.levels(_timed(away)) == hp.Levels(750.0, 750.0)  # hours without a row are not heating

    def test_a_percentage_since_then_means_no_known_power(self):
        rows = [*_runs(750.0), _row(200, "heating", heat_out=0.4), _row(290, "idle")]
        assert hp.current_level(_timed(rows), E0 + 300 * 60, 750.0) is None


# ------------------------------------------------------------------------------------------ the fitted model
def _model(**fit):
    model = p4.to_dict(
        p4._default_model(
            "_ca",
            ["_ca", "sensor.b"],
            "2026-01-05",
            p4.thermostat_default(),
            p4.V4ForecastCorrection((0.0,) * 24, 6.0),
            {},
        )
    )
    model["confidence"] = "ok"
    model["fit"] = {"modes": {}, **fit}
    return model


class TestRebased:
    def test_a_model_without_a_reference_is_the_very_same_object(self):
        model = _model()
        before = copy.deepcopy(model)
        assert hp.rebased(model, 1340.0, p4.HEAT_GAIN_BOUNDS) is model and model == before
        assert hp.rebased(None, 1340.0, p4.HEAT_GAIN_BOUNDS) is None

    @pytest.mark.parametrize("watts", [None, 0.0, 750.0, 750.0 * 21, 750.0 / 21])
    def test_unknown_the_same_or_impossible_power_changes_nothing(self, watts):
        model = _model(heat_ref_w=750.0)
        assert hp.rebased(model, watts, p4.HEAT_GAIN_BOUNDS) is model

    def test_only_the_heating_gains_follow_the_power(self):
        carried = {"heat": {"q": 8.0, "keep": 0.5}, "cool": {"q": 9.0}}
        model = _model(heat_ref_w=750.0, heat_top_w=1500.0, carried=carried, carry_source=_model(heat_ref_w=1500.0))
        high = hp.rebased(model, 1500.0, p4.HEAT_GAIN_BOUNDS)
        assert high["house"] == {**model["house"], "q_h": 16.0}
        assert high["nodes"]["sensor.b"] == {**model["nodes"]["sensor.b"], "q_b": 8.0}
        assert high["fit"]["heat_ref_w"] == high["fit"]["heat_top_w"] == 1500.0
        assert high["fit"]["carried"] == {"heat": {"q": 16.0, "keep": 0.5}, "cool": {"q": 9.0}}
        assert high["fit"]["carry_source"]["house"]["q_h"] == 8.0
        assert hp.rebased(high, 750.0, p4.HEAT_GAIN_BOUNDS)["house"] == model["house"]
        assert p4.from_dict(high) is not None

    def test_a_broken_stored_model_never_raises(self):
        broken = {"fit": {"heat_ref_w": 750.0}, "house": None, "nodes": None}
        assert hp.rebased(broken, 1500.0, p4.HEAT_GAIN_BOUNDS)["house"] is None
        assert hp.with_levels({"fit": None}, hp.Levels(750.0, 750.0)) == {"fit": None}

    def test_a_plug_that_only_shows_its_own_use_keeps_the_known_heater(self):
        standby = _timed(_runs(1.0, 1.0, 1.0))
        assert hp.fit_levels(standby, _model(heat_ref_w=750.0, heat_top_w=1340.0)) == hp.Levels(750.0, 1340.0)

    def test_a_gain_stays_loadable_at_the_edge_of_its_range(self):
        for watts in (750.0 * 15, 750.0 / 19):
            out = hp.rebased(_model(heat_ref_w=750.0), watts, p4.HEAT_GAIN_BOUNDS)
            assert p4.from_dict(out) is not None

    def test_the_watts_are_no_part_of_what_a_forecast_says(self):
        """The same evening said at 750 W and at 1,500 W: the same room, to the last digit that matters."""
        model = p4.from_dict(_model(heat_ref_w=750.0))
        high = p4.from_dict(hp.rebased(_model(heat_ref_w=750.0), 1500.0, p4.HEAT_GAIN_BOUNDS))
        line = {"h0": 66.0, "m0": 66.0, "b0": [66.0], "out": [40.0] * 8, "win": [0.0] * 8, "fan": [0.0] * 8}
        rooms = [
            p4.rollout(
                p4.house_vector(m.house),
                [[m.nodes["sensor.b"][k] for k in p4.NODE_KEYS]],
                heat_u=[u] * 8,
                cool_u=[0.0] * 8,
                hours=[0.0] * 8,
                **line,
            )
            for m, u in ((model, 2.0), (high, 1.0))
        ]
        assert rooms[0].primary == pytest.approx(rooms[1].primary)
        assert rooms[0].nodes[0] == pytest.approx(rooms[1].nodes[0])


# ---------------------------------------------------------------------------------- the live zone's one scaling place
class _Zone:
    """As much of a coordinator as the engine registry and the chart part read."""

    def __init__(self, tmp_path, rows, model, *, config=CFG):
        self.config = {**config, "primary_engine": "v4"}
        self.chart = object.__new__(ChartLive)
        self.chart.host = SimpleNamespace(config=self.config)
        self.chart._heater_level = None
        self.chart.log = ChartStateLog(tmp_path)
        self.chart.log._entries = list(rows)
        host = object.__new__(ForecastHost)
        host._c = self
        self.v4 = SimpleNamespace(store=SimpleNamespace(v4_model=model), host=host)


@pytest.fixture
def _now(monkeypatch):
    from custom_components.climate_advisor import chart_live

    now = SimpleNamespace(now=lambda: T0 + timedelta(minutes=600))
    monkeypatch.setattr(chart_live, "dt_util", now)


class TestLive:
    def test_rates_stepper_and_state_follow_the_setting_in_use(self, tmp_path, _now):
        model = _model(heat_ref_w=750.0, heat_top_w=1500.0)
        engine = prediction_engines.ENGINES["v4"]
        usual = _Zone(tmp_path, _runs(750.0), model)
        high = _Zone(tmp_path, _runs(750.0, 1500.0), model)
        assert engine.state_of(usual) is model
        assert engine.state_of(high)["house"]["q_h"] == 2 * model["house"]["q_h"]
        assert model["house"]["q_h"] == 8.0  # what the fit saved is never touched
        rates = [prediction_engines.control_model(z, z.config, {}) for z in (usual, high, usual)]
        assert rates[1]["k_active_heat"] == pytest.approx(2 * rates[0]["k_active_heat"]) and rates[2] == rates[0]
        assert rates[1]["k_active_cool"] == rates[0]["k_active_cool"]
        steppers = [prediction_engines.control_stepper(z, z.config) for z in (usual, high)]
        assert steppers[1].heat_gain == 2 * steppers[0].heat_gain and steppers[1].cool_gain == steppers[0].cool_gain

    def test_the_level_is_found_again_months_later_and_only_with_the_setting(self, tmp_path, _now):
        old = [{**r, "ts": (datetime.fromisoformat(r["ts"]) - timedelta(days=200)).isoformat()} for r in _runs(1500.0)]
        model = _model(heat_ref_w=750.0)
        assert _Zone(tmp_path, old, model).chart.heater_watts(750.0) == 1500.0
        assert _Zone(tmp_path, old, model, config={"climate_entity": MAIN}).chart.heater_watts(750.0) is None

    def test_a_model_without_watts_never_asks_for_the_power(self, tmp_path, _now, monkeypatch):
        zone = _Zone(tmp_path, _runs(1500.0), _model())
        monkeypatch.setattr(ChartLive, "heater_watts", lambda *_a: pytest.fail("asked"))
        assert prediction_engines.ENGINES["v4"].state_of(zone) is zone.v4.store.v4_model

    def test_the_heating_demand_is_a_share_of_the_highest_setting(self, tmp_path, _now):
        model = _model(heat_ref_w=750.0, heat_top_w=1500.0)
        for powers in ((750.0,), (750.0, 1500.0)):
            zone = _Zone(tmp_path, _runs(*powers), model)
            assert heating_demand_live._model(zone)[0]["house"]["q_h"] == 2 * model["house"]["q_h"]


# ----------------------------------------------------------------------------------------------- the nightly fit
def _fit(rows, previous=None):
    now = datetime.fromisoformat(rows[-1]["ts"])
    common = {"chart_entries": rows, "snapshots_fn": None, "tz": UTC, "now": now, "previous_model": previous}
    return v4_shadow.run_fit(**common, primary="_ca", sensors=["_ca"], served_modes=["heat"])[0]


def _error_pct(model, rows, watts, size):
    """How far the learned heating is off at ``watts``, in percent, over the first hour."""
    from tools.sim_harness import heater_power_sweep as sweep

    house = sweep.in_use(model, rows)["house"]
    said = sweep.model_heat(house, 1) - sweep.model_heat({**house, "q_h": 0.0}, 1)
    return 100 * said / (sweep.plant_heat(watts, size, 1) - sweep.plant_heat(0.0, size, 1)) - 100


@pytest.mark.parametrize(
    ("size", "setting"),
    [
        (1340.0, lambda d: 750.0),  # medium only
        (1340.0, lambda d: 1340.0 if d > 11.5 else 750.0),  # high since this afternoon: before any new fit
        (800.0, lambda d: 800.0 if d < 5 else 400.0),  # high, then medium for a week
        (3000.0, lambda d: 3000.0 if int(d) % 3 == 0 else 2000.0),  # now and then high
    ],
)
def test_the_fit_learns_any_heater_at_any_setting(size, setting):
    from tools.sim_harness import heater_power_sweep as sweep

    rows = sweep.simulate(setting, size, days=12)
    assert abs(_error_pct(_fit(rows), rows, setting(11.99), size)) < 12


@pytest.mark.parametrize("factor", [0.3, 3.0])
def test_a_replaced_heater_is_right_at_once_and_after_the_next_fits(factor):
    from tools.sim_harness import heater_power_sweep as sweep

    size, new = 1000.0, 1000.0 * factor
    rows = sweep.simulate(lambda d: new if d > 11 else size, size, days=12)
    before = _fit([r for r in rows if datetime.fromisoformat(r["ts"]) < T0 + timedelta(days=11)])
    assert before["fit"]["heat_ref_w"] == pytest.approx(size, rel=0.03)
    assert abs(_error_pct(before, rows, new, size)) < 12  # the old model, the new heater
    assert abs(_error_pct(_fit(rows, before), rows, new, size)) < 12


def test_a_sensor_offline_for_days_teaches_nothing_wrong():
    from tools.sim_harness import heater_power_sweep as sweep

    rows = sweep.simulate(lambda d: 1340.0 if 5 <= d < 8 else 750.0, 1340.0, days=12)
    away = [
        {**r, "heat_w": None} if "heat_w" in r and 5 <= (datetime.fromisoformat(r["ts"]) - T0).days < 8 else r
        for r in rows
    ]
    assert abs(_error_pct(_fit(away), away, 750.0, 1340.0)) < 12


def test_a_summer_keeps_the_gain_with_the_watts_it_belongs_to():
    from tools.sim_harness import heater_power_sweep as sweep

    winter = _fit(sweep.simulate(lambda d: 750.0, 1340.0, days=12))
    summer = [_row(30 * k, "idle", indoor=70 + (k % 48) / 24, outdoor=60 + (k % 48) / 4) for k in range(48 * 11)]
    summer = [{**r, "ts": (datetime.fromisoformat(r["ts"]) + timedelta(days=150)).isoformat()} for r in summer]
    kept = _fit(summer, winter)
    assert kept["fit"]["heat_ref_w"] == winter["fit"]["heat_ref_w"]
    assert kept["house"]["q_h"] == pytest.approx(winter["house"]["q_h"], rel=0.02)
    # the setting was removed and the heating is counted as before: the old watts say nothing about that
    timed = _timed([*summer, _row(300 * 1440, "heating")])
    assert hp.fit_levels(timed, winter) is None


def test_the_radiator_model_learns_the_watts_too():
    from tools.sim_harness import heater_power_sweep as sweep

    rows = sweep.simulate(lambda d: 1340.0 if int(d) % 3 == 0 else 750.0, 1340.0, days=8)
    model = emitter_shadow.run_fit(
        chart_entries=rows,
        snapshots_fn=None,
        tz=UTC,
        now=datetime.fromisoformat(rows[-1]["ts"]),
        heating_system="radiators",
    )[0]
    assert model["fit"]["heat_ref_w"] == pytest.approx(750, rel=0.03)
    assert model["fit"]["heat_top_w"] == pytest.approx(1340, rel=0.05)


def test_the_demand_check_is_counted_in_shares_of_the_highest_setting(monkeypatch):
    from custom_components.climate_advisor import heating_demand

    seen = {}
    monkeypatch.setattr(heating_demand, "energy_check", lambda s, h, **_k: seen.update(duty=s[0].heat_duty, q=h["q_h"]))
    sample = _samples(_runs(750.0, 750.0))[30]
    v4_shadow.add_heating_demand_check(_model(heat_ref_w=750.0, heat_top_w=1500.0), [sample], UTC)
    assert seen == {"duty": 0.5, "q": 16.0}


def test_no_wattage_is_written_down_anywhere():
    """Whatever the heater's size: rows multiplied by any number give the same model input."""
    rows = _runs(750.0, 1340.0, 750.0, 750.0, 0.5)
    for factor in (0.01, 3.7, 400.0):
        other = [{**r, "heat_w": r["heat_w"] * factor} if "heat_w" in r else r for r in rows]
        a, b = (p4.samples_from_chart_log(r, tz=UTC) for r in (rows, other))
        assert [s.heat_duty for s in a] == pytest.approx([s.heat_duty for s in b])


# --------------------------------------------------------------------------- what the Debug page shows (Issue #2184)
def test_what_was_seen_names_each_setting_and_what_was_left_out():
    rows = _runs(750.0, 760.0, 1340.0, None, 0.5)
    assert hp.seen(_timed(rows)) == {
        "hours": 3.0,
        "unread_hours": 1.0,
        "idle_hours": 1.0,
        "from": T0.isoformat(),
        "to": (T0 + timedelta(hours=9)).isoformat(),
        "settings": [[750.0, 2.0], [1340.0, 1.0]],
    }
    assert hp.seen(_timed([_row(0, "heating"), _row(60, "idle")])) is None
    masked = [{**r, "learn_excl": ["paused"]} for r in rows]
    assert hp.seen(_timed(masked)) is None


def test_a_heater_without_fixed_settings_lists_only_the_most_used():
    found = hp.seen(_timed(_runs(*(100.0 * 1.3**k for k in range(12)))))
    assert len(found["settings"]) == hp.MAX_SETTINGS and found["settings"] == sorted(found["settings"])


def test_the_fit_keeps_what_it_saw_and_drops_it_when_there_was_nothing():
    kept = hp.with_levels(_model(heat_seen={"old": 1}), hp.Levels(750.0, 750.0), _timed(_runs(750.0)))
    assert kept["fit"]["heat_seen"]["hours"] == 1.0
    assert "heat_seen" not in hp.with_levels(kept, hp.Levels(750.0, 750.0))["fit"]


def _zone(rows, model=None, *, now_w=None, **config):
    log = SimpleNamespace(rows_between=lambda _lo, _hi: rows)
    plug = SimpleNamespace(state="750", attributes={"unit_of_measurement": config.pop("unit", "W")})
    return SimpleNamespace(
        config={**CFG, "primary_engine": "v4", **config},
        hass=SimpleNamespace(states=SimpleNamespace(get=lambda _e: plug)),
        chart=SimpleNamespace(log=log, heater_watts=lambda _ref: now_w),
        v4=SimpleNamespace(store=SimpleNamespace(v4_model=model)),
    )


@pytest.fixture(name="speeds")
def _speeds(monkeypatch):
    """The learned speed is the model's gain itself, so each number below can be checked by hand."""
    engine = prediction_engines.ENGINES["v4"]
    monkeypatch.setattr(engine, "control_model", lambda state, _base: {"k_active_heat": state["house"]["q_h"]})


def test_the_debug_page_shows_each_setting_and_how_it_is_used(speeds):
    model = hp.with_levels(_model(), hp.Levels(750.0, 1500.0), _timed(_runs(750.0, 750.0, 1500.0)))
    usual = model["house"]["q_h"]
    shown = hpl.view(_zone([], model, now_w=1500.0))
    assert shown["state"] == "learned" and shown["in_use"] is True
    assert shown["settings"] == [
        {"watts": 750.0, "hours": 2.0, "per_hour": usual},
        {"watts": 1500.0, "hours": 1.0, "per_hour": 2 * usual},
    ]
    assert shown["counts_on"] == {"watts": 1500.0, "times_usual": 2.0, "per_hour": 2 * usual}
    assert (shown["usual_w"], shown["highest_w"]) == (750.0, 1500.0)
    assert shown["recorded"]["hours"] == 3.0 and "settings" not in shown["recorded"]
    celsius = hpl.view(_zone([], model, temp_unit="celsius"))
    assert celsius["settings"][0]["per_hour"] == pytest.approx(usual * 5 / 9, abs=0.01)
    assert celsius["counts_on"]["watts"] == 750.0  # never seen running: the usual power


def test_a_model_from_before_lists_its_two_known_settings(speeds):
    shown = hpl.view(_zone([], _model(heat_ref_w=750.0, heat_top_w=1500.0)))
    assert [(s["watts"], s["hours"]) for s in shown["settings"]] == [(750.0, None), (1500.0, None)]
    assert shown["recorded"] is None


def test_the_older_engine_says_it_does_not_read_the_power(speeds):
    model = _model(heat_ref_w=750.0, heat_top_w=750.0)
    compared = hpl.view(_zone([], model, primary_engine="v3", shadow_engine="v4"))
    assert compared["state"] == "learned" and compared["in_use"] is False
    assert hpl.view(_zone([], model, primary_engine="v3", shadow_engine="none"))["state"] == "not_running"


def test_before_anything_is_learned_it_shows_the_heating_recorded():
    shown = hpl.view(_zone(_runs(750.0, on=20)))
    assert shown["state"] == "learning" and shown["needs_hours"] == 0.5
    assert shown["recorded"]["hours"] == 0.3
    assert hpl.view(_zone([]))["recorded"] is None


def test_no_group_without_a_power_sensor():
    zone = _zone([], _model(heat_ref_w=750.0))
    zone.config.pop(ho.CONF_HEATING_OUTPUT_ENTITY)
    assert hpl.view(zone) is None
    assert hpl.view(_zone([], unit="%")) is None


def test_only_the_debug_page_reads_it():
    from pathlib import Path

    package = Path(hpl.__file__).parent
    assert [f.name for f in package.glob("*.py") if "heater_power_live" in f.read_text(encoding="utf-8")] == [
        "debug_live.py"
    ]


def test_a_real_fit_says_what_it_saw():
    from tools.sim_harness import heater_power_sweep as sweep

    found = _fit(sweep.simulate(lambda d: 1340.0 if int(d) % 3 == 0 else 750.0, 1340.0, days=8))["fit"]["heat_seen"]
    low, high = found["settings"]
    assert low[0] == pytest.approx(750, rel=0.05) and high[0] == pytest.approx(1340, rel=0.05)
    assert low[1] + high[1] == pytest.approx(found["hours"], rel=0.05) and found["hours"] > 5
