"""Issue #1987 (alpha): the optional Heating Output setting, for a boiler or heat pump that adjusts its power.

Occupant view: with an entity naming how hard the heating works (0-100), Climate Advisor learns the house from the
real output instead of counting every heating minute as full power; time it cannot read is left out; a home without
the setting learns exactly as before.
"""

from __future__ import annotations

import asyncio
import importlib
import math
import random
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import emitter_shadow, v4_shadow  # noqa: E402
from custom_components.climate_advisor import heating_demand as hd  # noqa: E402
from custom_components.climate_advisor import heating_output as ho  # noqa: E402
from custom_components.climate_advisor import predictor_v4 as p4  # noqa: E402
from custom_components.climate_advisor.chart_log import ChartStateLog  # noqa: E402
from custom_components.climate_advisor.const import CONFIG_METADATA  # noqa: E402
from tests.test_config_flow import FULL_CONFIG, _make_options_flow  # noqa: E402

OUT = "sensor.boiler_modulation"
MAIN = "climate.main"
CFG = {"climate_entity": MAIN, ho.CONF_HEATING_OUTPUT_ENTITY: OUT}
T0 = datetime(2026, 1, 5, tzinfo=UTC)


def _getter(value):
    return lambda entity_id: SimpleNamespace(state=value) if entity_id == OUT and value is not None else None


def _col(value, *, cfg=CFG, action="heating", source=MAIN):
    return ho.row_column(_getter(value), cfg, action=action, source=source)


class TestColumn:
    @pytest.mark.parametrize(
        ("value", "share"),
        [("40", 0.4), ("0", 0.0), ("250", 1.0), ("-5", 0.0), ("unavailable", None), ("nan", None), (None, None)],
    )
    def test_reading(self, value, share):
        assert _col(value) == {"heat_out": share}

    def test_no_column_without_the_setting_idle_or_on_the_extra_thermostat(self):
        assert _col("40", cfg={"climate_entity": MAIN}) == {}
        assert _col("40", cfg=None) == {}
        assert _col("40", action="idle") == {}
        assert _col("40", action="cooling") == {}
        assert _col("40", source="climate.extra") == {}

    @pytest.mark.parametrize(
        ("last", "column", "expected"),
        [
            ({"heat_out": 0.4}, {}, False),
            (None, {"heat_out": 0.4}, True),
            ({"hvac": "idle"}, {"heat_out": 0.4}, True),
            ({"heat_out": 0.4}, {"heat_out": 0.45}, False),
            ({"heat_out": 0.4}, {"heat_out": 0.5}, True),
            ({"heat_out": 0.4}, {"heat_out": None}, True),
            ({"heat_out": None}, {"heat_out": None}, False),
            ({"heat_out": None}, {"heat_out": 0.4}, True),
        ],
    )
    def test_a_row_is_written_only_on_a_real_change(self, last, column, expected):
        assert ho.needs_row(last, column) is expected

    def test_chart_log_keeps_unreadable_apart_from_not_used(self, tmp_path):
        log = ChartStateLog(tmp_path)
        assert log.last_entry() is None
        base = {"hvac": "heating", "fan": False, "indoor": 70.0, "outdoor": 40.0}
        log.append(**base)
        assert "heat_out" not in log.last_entry()
        log.append(**base, heat_out=None)
        assert log.last_entry()["heat_out"] is None
        log.append(**base, heat_out=0.35)
        assert log.last_entry()["heat_out"] == 0.35


class TestCoordinator:
    def _coord(self, monkeypatch, value, *, cfg=CFG, action="heating"):
        mod = importlib.import_module("custom_components.climate_advisor.coordinator")
        c = object.__new__(mod.ClimateAdvisorCoordinator)
        c.config = dict(cfg)
        states = {OUT: SimpleNamespace(state=value), MAIN: SimpleNamespace(attributes={"hvac_action": action})}
        c.hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
        c.sources.chart_entity = lambda: MAIN
        c.chart.log = SimpleNamespace(last_entry=lambda: {"heat_out": 0.4})
        rows: list[tuple] = []

        async def _row(new_action, *, event):
            rows.append((new_action, event))

        monkeypatch.setattr(c.chart, "add_thermostat_row", _row)
        c._spawn = asyncio.run
        return c, rows

    def test_tick_writes_on_change_only(self, monkeypatch):
        c, rows = self._coord(monkeypatch, "42")
        c.chart.tick_heating_output()
        assert rows == []
        c, rows = self._coord(monkeypatch, "70")
        c.chart.tick_heating_output()
        assert rows == [("heating", "heating_output_change")]

    def test_nothing_without_the_setting_or_while_idle_and_never_raises(self, monkeypatch):
        c, rows = self._coord(monkeypatch, "70", cfg={"climate_entity": MAIN})
        assert c.chart.heating_output_column() == {}
        c.chart.tick_heating_output()
        c, rows2 = self._coord(monkeypatch, "70", action="idle")
        c.chart.tick_heating_output()
        assert rows == rows2 == []
        c, rows = self._coord(monkeypatch, "70")
        c.chart.log = None
        c.chart.tick_heating_output()
        assert rows == []


# ---------------------------------------------------------------------------
# Chart rows -> samples
# ---------------------------------------------------------------------------


def _row(minute, hvac, **kw):
    return {
        "ts": (T0 + timedelta(minutes=minute)).isoformat(),
        "hvac": hvac,
        "fan": False,
        "indoor": 70.0,
        "outdoor": 40.0,
        "windows_open": False,
        "lower": 70.0,
        "upper": 76.0,
        **kw,
    }


def _samples(rows):
    return {round((s.ts - T0).total_seconds() / 60): s for s in p4.samples_from_chart_log(rows, tz=UTC)}


class TestSamples:
    def test_time_weighted_within_the_quarter_hour(self):
        rows = [_row(0, "idle"), _row(20, "heating", heat_out=0.6), _row(25, "heating", heat_out=0.3), _row(60, "idle")]
        s = _samples(rows)
        assert s[15].heat_duty == 0.0
        assert s[30].heat_duty == pytest.approx((5 * 0.6 + 5 * 0.3) / 15)
        assert s[45].heat_duty == pytest.approx(0.3)

    def test_unreadable_heating_is_left_out_but_idle_time_is_kept(self):
        rows = [
            _row(0, "heating", heat_out=0.5),
            _row(30, "heating", heat_out=None),
            _row(50, "heating", heat_out=0.5),
            _row(75, "idle"),
            _row(105, "idle"),
        ]
        s = _samples(rows)
        assert 45 not in s and 60 not in s  # heating at an output nobody read
        assert s[30].heat_duty == pytest.approx(0.5)
        assert s[75].heat_duty == pytest.approx(0.5)
        assert s[90].heat_duty == 0.0

    def test_heating_before_the_setting_is_left_out_not_counted_as_full(self):
        rows = [_row(0, "idle"), _row(30, "heating"), _row(60, "idle"), _row(120, "heating", heat_out=0.4)]
        rows.append(_row(150, "idle"))
        s = _samples(rows)
        assert 45 not in s and 60 not in s
        assert s[30].heat_duty == 0.0 and s[135].heat_duty == pytest.approx(0.4)

    def test_the_extra_thermostats_rows_count_as_full(self):
        rows = [_row(0, "heating", heat_out=0.4), _row(30, "heating"), _row(60, "idle")]
        assert _samples(rows)[45].heat_duty == 1.0

    def test_cooling_is_never_scaled(self):
        rows = [_row(0, "heating", heat_out=0.4), _row(30, "cooling"), _row(60, "idle")]
        assert _samples(rows)[45].cool_duty == 1.0

    def test_a_home_without_the_setting_gets_the_same_samples(self):
        rng = random.Random(3)
        rows = [_row(7 * k, rng.choice(["heating", "idle", "cooling", "off"])) for k in range(300)]
        tl = [((T0 + timedelta(minutes=7 * k)).timestamp(), r["hvac"]) for k, r in enumerate(rows)]
        samples = p4.samples_from_chart_log(rows, tz=UTC)
        assert len(samples) > 100
        for s in samples:  # the duty is the plain share of the quarter hour, on every step
            g = s.ts.timestamp()
            heat = cool = 0.0
            for k, (t, hv) in enumerate(tl):
                end = tl[k + 1][0] if k + 1 < len(tl) else g
                seg = max(0.0, min(end, g) - max(t, g - 900))
                heat += seg if hv == "heating" else 0.0
                cool += seg if hv == "cooling" else 0.0
            if s.heat_duty is not None:
                assert (s.heat_duty, s.cool_duty) == (heat / 900, cool / 900)
        full = [{**r, "heat_out": 1.0} if r["hvac"] == "heating" else r for r in rows]
        assert p4.samples_from_chart_log(full, tz=UTC)[10:] == samples[10:]  # a constant 100 is the same as no setting


# ---------------------------------------------------------------------------
# The real nightly fit on a modulating home
# ---------------------------------------------------------------------------

A_O, Q_H = 0.045, 3.2  # the simulated house: leak rate per hour, heating at full output (F/h)


def modulating_rows(days=7, *, setback=6.0, tau=0.03, seen_from_day=0, a_o=A_O, q_h=Q_H, unread=None):
    """Chart rows of a one-minute plant whose heating modulates, as the coordinator writes them: every 30 minutes, on
    each start / stop, and on the 5-minute tick when the output moved by ``ROW_MIN_CHANGE``."""
    rng = random.Random(1)
    house = mass = slow = 70.0
    stored, duty, f = 0.0, 0.0, 1 / 60
    keep = math.exp(-f / tau)
    rows: list[dict] = []
    for m in range(days * 1440):
        day, minute = divmod(m, 1440)
        h = minute / 60
        base = [36 + 10 * math.sin(d / 2.5 + 1) + random.Random(1000 + d).uniform(-5, 5) for d in (day, day + 1)]
        out = base[0] * (1 - h / 24) + base[1] * h / 24 + 6 * math.sin((h - 9) / 24 * 2 * math.pi)
        target = 70 - setback if (h >= 22 or h < 6) else 70.0
        was = duty > 0
        duty = min(1.0, max(0.0, a_o * (target - out) / q_h * 1.15 + 0.25 * (target - house)))
        duty = 0.0 if duty < 0.05 else duty
        share = None if unread is not None and unread(m) else round(duty, 3)
        column = {"heat_out": share} if duty > 0 and day >= seen_from_day else {}
        if m % 30 == 0 or was != (duty > 0) or (m % 5 == 0 and ho.needs_row(rows[-1], column)):
            rows.append(
                _row(
                    m,
                    "heating" if duty > 0 else "idle",
                    indoor=round(house + rng.gauss(0, 0.04), 1),
                    outdoor=out,
                    pred_outdoor=out,
                    lower=target,
                    setpoint=target,
                    **column,
                )
            )
        stored = keep * stored + (1 - keep) * q_h * duty
        cloud = random.Random(77 + day).uniform(0.1, 1.3)
        sun = cloud * math.sin((h - 10) * math.pi / 10) if 10 <= h < 20 else 0.0
        gain = 0.5 if 17 <= h < 21 else 0.1
        d_house = a_o * (out - house) + 0.4 * (mass - house) + 0.7 * sun + gain + 0.15 * (slow - house) + stored
        slow += 0.012 * (house - slow) * f
        mass += 0.08 * (house - mass) * f
        house += d_house * f
    return rows


def output_error(house, *, setback=6.0, a_o=A_O, q_h=Q_H):
    """Mean error, in points of output, of the steady heating the learned house needs at 20-55 F outside."""
    errs = [
        min(1.0, max(0.0, house["a_o"] * (t - o) / house["q_h"])) - min(1.0, max(0.0, (a_o * (t - o) - 0.1) / q_h))
        for t in (70, 70 - setback)
        for o in range(20, 56, 5)
    ]
    return 100 * sum(errs) / len(errs)


def nightly_fit(rows, tau):
    """``(house, why the Heating demand sensor is empty or None)`` from the zone's real nightly fit."""
    common = {"chart_entries": rows, "snapshots_fn": None, "tz": UTC, "now": datetime.fromisoformat(rows[-1]["ts"])}
    if tau < 0.1:
        model = v4_shadow.run_fit(**common, primary="_ca", sensors=["_ca"])[0]
    else:
        model = emitter_shadow.run_fit(**common, heating_system="radiators")[0]
    return model["house"], hd.not_learned_reason(model["house"], model.get(hd.CHECK_KEY))


@pytest.mark.parametrize("tau", [0.03, 1.0])  # forced air (standard model), radiators
def test_a_modulating_home_gets_a_heating_demand_only_when_the_output_is_seen(tau):
    """The real nightly fits: with the setting the Heating demand sensor gets a right number; without it the learned
    share is far too high and the sensor stays empty."""
    rows = modulating_rows(tau=tau)
    blind = [{k: v for k, v in r.items() if k != "heat_out"} for r in rows]
    seen_house, seen_why = nightly_fit(rows, tau)
    blind_house, blind_why = nightly_fit(blind, tau)
    assert abs(output_error(seen_house)) < 5
    assert seen_why is None
    assert output_error(blind_house) > 20
    assert blind_why == hd.REASON_NO_OUTPUT


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------


def test_the_setting_is_offered_stored_and_cleared():
    key = ho.CONF_HEATING_OUTPUT_ENTITY
    assert CONFIG_METADATA[key]["category"] == "core" and CONFIG_METADATA[key]["no_default"] is True
    flow, _ = _make_options_flow({**FULL_CONFIG})
    assert key in {str(k) for k in asyncio.run(flow.async_step_core(None))["data_schema"].schema}
    core = {k: FULL_CONFIG[k] for k in ("weather_entity", "climate_entity", "notify_service") if k in FULL_CONFIG}
    flow, captured = _make_options_flow({**FULL_CONFIG})
    asyncio.run(flow.async_step_core({**core, key: OUT}))
    assert captured["data"][key] == OUT
    flow, captured = _make_options_flow({**FULL_CONFIG, key: OUT})
    asyncio.run(flow.async_step_core(dict(core)))
    assert key not in captured["data"]
