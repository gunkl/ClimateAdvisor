"""Issue #1986: a linked room zone learns its own heater apart from the warmth its main zone sends it.

Occupant view: a bedroom with its own heater beside a heated living room. The bedroom's learning used to credit its own
heater with warmth that came through the door and the ducts. Linked, it learns the two apart and forecasts with what
the main zone is expected to do. A zone without a link learns and predicts exactly as before.

The house is simulated here, not by the module.
"""

from __future__ import annotations

import dataclasses
import json
import math
import random
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.climate_advisor import linked_zones as lz
from custom_components.climate_advisor import predictor_v4 as p4
from custom_components.climate_advisor import source_learning, v4_shadow
from custom_components.climate_advisor.chart_log import ChartStateLog
from custom_components.climate_advisor.predictor_v4 import V4Input, V4Sample

ROOM = "sensor.bedroom"
T0 = datetime(2026, 1, 5, tzinfo=UTC)
A_O, C_HM, C_MH, Q_ROOM, C_N, Q_N = 0.12, 0.6, 0.2, 9.0, 0.30, 2.0


def _house(days: int = 16) -> list[V4Sample]:
    """A bedroom with its own heater (night target 64, day 68) and a main zone on its own schedule."""
    rnd = random.Random(4)
    room = mass = 66.0
    main, heating, main_on = 68.0, False, False
    out: list[V4Sample] = []
    for k in range(days * 96):
        ts = T0 + timedelta(minutes=15 * (k + 1))
        hour = ts.hour + ts.minute / 60
        outdoor = 34 + 7 * math.sin((hour - 9) / 24 * 2 * math.pi) + 6 * math.sin(k / 170)
        goal = 68.0 if 7 <= hour < 22 else 64.0
        main_goal = 70.0 if 6 <= hour < 9 or 16 <= hour < 23 else 62.0
        heating = room < goal + (0.5 if heating else -0.5)
        main_on = main < main_goal + (0.5 if main_on else -0.5)
        u, um = float(heating), float(main_on)
        main += 0.25 * (0.08 * (outdoor - main) + 6.0 * um)
        near = (main, um)
        change = A_O * (outdoor - room) + C_HM * (mass - room) + Q_ROOM * u + C_N * (main - room) + Q_N * um
        room, mass = room + 0.25 * change, mass + 0.25 * C_MH * (room - mass)
        out.append(
            V4Sample(
                ts=ts,
                outdoor_f=outdoor,
                forecast_outdoor_f=outdoor,
                hvac_action="heating" if heating else "idle",
                fan_running=False,
                windows_open=False,
                heat_sp_f=goal,
                cool_sp_f=None,
                readings={ROOM: round(room + rnd.gauss(0, 0.05), 2)},
                heat_duty=u,
                cool_duty=0.0,
                near=near,
            )
        )
    return out


def _fit(samples: list[V4Sample], **kw) -> p4.V4Model:
    return p4.fit(samples, primary=ROOM, sensors=[ROOM], tz=UTC, now=samples[-1].ts, **kw)


@pytest.fixture(scope="module")
def fits():
    samples = _house()
    return samples, _fit(samples), _fit([dataclasses.replace(s, near=None) for s in samples])


class TestLearning:
    def test_the_rooms_own_heater_is_learned_apart_from_the_main_zone(self, fits):
        _s, linked, alone = fits
        assert linked.house["q_h"] == pytest.approx(Q_ROOM, rel=0.15)
        assert linked.house["c_n"] == pytest.approx(C_N, rel=0.35)
        assert linked.house["q_n"] == pytest.approx(Q_N, rel=0.35)
        assert linked.house["a_o"] == pytest.approx(A_O, rel=0.35)
        assert linked.fit["mae_by_lead"]["4h"] < 0.7 * alone.fit["mae_by_lead"]["4h"]

    def test_a_zone_without_a_link_has_no_neighbour_terms_anywhere(self, fits):
        _s, _linked, alone = fits
        assert set(alone.house) == {*p4.HOUSE_KEYS, *p4.VENT_HOUSE_KEYS}
        stored = p4.to_dict(alone)
        assert not set(p4.NEAR_HOUSE_KEYS) & set(stored["house"])
        assert not any("c_n" in x or "q_n" in x for x in stored["fit"]["frozen"])

    def test_what_was_learned_survives_storage_and_a_stretch_without_the_main_zone(self, fits):
        samples, linked, _alone = fits
        back = p4.from_dict(json.loads(json.dumps(p4.to_dict(linked))))
        assert back is not None and back.house == pytest.approx(linked.house)
        later = _fit([dataclasses.replace(s, near=None) for s in samples], carry_from=linked)
        assert later.house["c_n"] == pytest.approx(linked.house["c_n"])

    def test_the_decision_rates_come_from_the_rooms_own_values(self, fits):
        _s, linked, _alone = fits
        direct = p4.control_rates(linked)
        stored = source_learning.model_rates(p4.to_dict(linked))
        assert stored == direct
        assert direct["k_passive"] == pytest.approx(-linked.house["a_o"])


def _predict(model: p4.V4Model, near: lz.Near | None) -> float:
    now = T0 + timedelta(days=2)
    inputs = [
        V4Input(ts=now + timedelta(minutes=15 * k), outdoor_f=35.0, heat_sp_f=None, cool_sp_f=None, near=near)
        for k in range(1, 13)
    ]
    pred = p4.predict(model, now=now, readings={ROOM: 64.0}, mass_f=64.0, inputs=inputs, tz=UTC)
    assert pred is not None
    return pred[ROOM][-1][1]


class TestForecast:
    def test_a_warm_main_zone_keeps_the_room_warmer(self, fits):
        _s, linked, _alone = fits
        assert _predict(linked, (70.0, 0.5)) > _predict(linked, (62.0, 0.0)) + 1.0
        assert _predict(linked, (None, 0.0)) == _predict(linked, None)

    def test_an_unlinked_model_ignores_the_neighbour(self, fits):
        _s, _linked, alone = fits
        assert _predict(alone, (75.0, 1.0)) == _predict(alone, None)

    def test_planned_inputs_carry_the_main_zone_only_when_there_is_one(self):
        now = T0 + timedelta(hours=8)
        hourly = [(now + timedelta(hours=h), 40.0) for h in range(6)]
        plain = v4_shadow.build_inputs(now=now, hourly=hourly, band=[(now, 68.0, 75.0)])
        assert all(i.near is None for i in plain)
        beside = lz.NeighbourForecast(path=((now.timestamp(), 70.0),), usual=(0.25,) * 24, now=now)
        linked = v4_shadow.build_inputs(now=now, hourly=hourly, band=[(now, 68.0, 75.0)], neighbour=beside)
        assert {i.near for i in linked} == {(70.0, 0.25)}
        assert [dataclasses.replace(i, near=None) for i in linked] == plain


class TestRows:
    def test_columns(self):
        assert lz.row_columns(70.123, "heating") == {"near_f": 70.12, "near_u": 1.0}
        assert lz.row_columns(70.0, "heating", 0.4)["near_u"] == 0.4
        assert lz.row_columns(70.0, "cooling")["near_u"] == -1.0
        assert lz.row_columns(None, "idle") == {"near_f": None, "near_u": 0.0}

    @pytest.mark.parametrize(
        ("last", "now", "wanted"),
        [
            ({"near_f": 70.0, "near_u": 0.0}, {}, False),
            (None, {"near_f": 70.0, "near_u": 0.0}, True),
            ({"hvac": "idle"}, {"near_f": 70.0, "near_u": 0.0}, True),
            ({"near_f": 70.0, "near_u": 0.0}, {"near_f": 70.4, "near_u": 0.0}, False),
            ({"near_f": 70.0, "near_u": 0.0}, {"near_f": 70.5, "near_u": 0.0}, True),
            ({"near_f": 70.0, "near_u": 0.0}, {"near_f": 70.0, "near_u": 1.0}, True),
            ({"near_f": None, "near_u": 0.0}, {"near_f": 70.0, "near_u": 0.0}, True),
            ({"near_f": None, "near_u": 0.0}, {"near_f": None, "near_u": 0.0}, False),
        ],
    )
    def test_a_row_is_written_when_the_main_zone_moved(self, last, now, wanted):
        assert lz.needs_row(last, now) is wanted

    def test_the_chart_log_stores_them_only_when_given(self, tmp_path):
        log = ChartStateLog(tmp_path)
        log.append(hvac="idle", fan=False, indoor=66.0, outdoor=40.0)
        log.append(hvac="idle", fan=False, indoor=66.0, outdoor=40.0, near_f=None, near_u=0.0)
        first, second = log.raw_entries()
        assert "near_u" not in first and "near_f" not in first
        assert second["near_f"] is None and second["near_u"] == 0.0

    def test_samples_read_the_step_average_and_older_rows_carry_none(self):
        def row(minute: int, **extra) -> dict:
            ts = (T0 + timedelta(minutes=minute)).isoformat()
            return {"ts": ts, "hvac": "idle", "fan": False, "indoor": 66.0, "outdoor": 40.0, **extra}

        rows = [row(m) for m in range(0, 60, 5)]
        assert all(s.near is None for s in p4.samples_from_chart_log(rows, tz=UTC))
        on = [row(m, near_f=70.0, near_u=1.0 if m >= 35 else 0.0) for m in range(0, 61, 5)]
        by_minute = {s.ts.minute: s.near for s in p4.samples_from_chart_log(on, tz=UTC) if s.ts.hour == 0}
        assert by_minute[30] == (70.0, 0.0)
        assert by_minute[45] == pytest.approx((70.0, 10 / 15))
        gone = [row(m, near_f=None, near_u=0.0) for m in range(0, 61, 5)]
        assert all(s.near is None for s in p4.samples_from_chart_log(gone, tz=UTC))


class TestExpectedMainZone:
    NOW = T0 + timedelta(days=9, hours=10, minutes=30)

    def _rows(self) -> list[dict]:
        rows = []
        for k in range(9 * 48):
            ts = T0 + timedelta(minutes=30 * k)
            rows.append({"ts": ts.isoformat(), "near_f": 70.0, "near_u": 1.0 if ts.hour == 6 else 0.0})
        return rows

    def test_usual_running_by_hour_of_day(self):
        usual = lz.usual_duty_by_hour([{"ts": "broken"}, {}, *self._rows()], self.NOW)
        assert usual[6] == pytest.approx(1.0)
        assert usual[7] == 0.0
        assert lz.usual_duty_by_hour([], self.NOW) == (0.0,) * 24

    def test_the_forecast_path_then_the_reading(self):
        path = [{"ts": (self.NOW + timedelta(hours=h)).isoformat(), "temp": 70.0 - h} for h in range(1, 4)]
        got = lz.forecast(now=self.NOW, reading_f=70.0, path=[*path, {"ts": "x", "temp": 1}], rows=self._rows())
        assert got is not None
        at = self.NOW.timestamp()
        assert got.temp_at(at + 1800) == pytest.approx(69.5)
        assert got.temp_at(at - 60) == 70.0 and got.temp_at(at + 9e5) == 67.0
        assert got.at_hour(12.5) == pytest.approx((68.0, 0.0))
        assert got.at_hour(6.0)[1] == pytest.approx(1.0)
        held = lz.forecast(now=self.NOW, reading_f=70.0, path=None, rows=[])
        assert held is not None and held.at(at + 7200) == (70.0, 0.0)
        assert lz.forecast(now=self.NOW, reading_f=None, path=None, rows=[]) is None

    def test_no_link_no_main_zone(self):
        assert (
            lz.main_zone_id({}) is None
            and lz.main_zone_id(None) is None
            and lz.main_zone_id({lz.LINK_MAIN: ""}) is None
        )
        assert lz.main_zone_id({lz.LINK_MAIN: "abc"}) == "abc"


def test_a_forecast_skips_points_it_cannot_use_and_reads_nothing_without_a_path() -> None:
    now = T0 + timedelta(hours=12)
    later = now + timedelta(hours=1)
    path = [
        {"ts": later.isoformat(), "temp": 70.0},
        {"ts": later.isoformat(), "temp": None},  # no temperature
        {"ts": (now - timedelta(hours=1)).isoformat(), "temp": 50.0},  # already past
        {"ts": later.replace(tzinfo=None).isoformat(), "temp": 90.0},  # no time zone
        {"ts": "not a time", "temp": 90.0},
    ]
    near = lz.forecast(now=now, reading_f=68.0, path=path, rows=[])
    assert near is not None
    assert list(near.path) == [(now.timestamp(), 68.0), (later.timestamp(), 70.0)]
    assert lz.forecast(now=now, reading_f=None, path=path[1:], rows=[]) is None
    assert lz.NeighbourForecast(now=now).temp_at(now.timestamp()) is None


class TestTheUsualRunningOnlyWhereItCanBeExpected:
    """A main zone that is Off, on Away temperatures or held back does not run as on a usual day (Issue #1986)."""

    NOW = T0 + timedelta(hours=12)

    def _near(self, *, temp: float, lower: float = 68.0, upper: float = 76.0, share: float = 0.5, can=None):
        return lz.NeighbourForecast(
            path=((self.NOW.timestamp(), temp),),
            usual=(share,) * 24,
            band=((self.NOW.timestamp(), lower, upper),),
            can=frozenset({"heat", "cool"}) if can is None else can,
            now=self.NOW,
        )

    def test_at_its_set_temperature_it_runs_as_usual(self):
        near = self._near(temp=68.3)
        assert near.at(self.NOW.timestamp() + 3600)[1] == 0.5
        assert near.at_hour(15.0)[1] == 0.5

    @pytest.mark.parametrize("lower", [60.0, 45.0], ids=["away temperatures", "off, at the lowest safe temperature"])
    def test_far_above_what_it_heats_to_it_does_not_run(self, lower):
        near = self._near(temp=68.0, lower=lower)
        assert near.at(self.NOW.timestamp() + 3600) == (68.0, 0.0)
        assert near.at_hour(15.0) == (68.0, 0.0)

    def test_a_main_zone_that_cannot_heat_now_does_not_run(self):
        assert self._near(temp=60.0, can=frozenset()).at(self.NOW.timestamp())[1] == 0.0
        assert self._near(temp=60.0, can=frozenset({"cool"})).at(self.NOW.timestamp())[1] == 0.0

    def test_cooling_is_judged_by_its_own_side(self):
        assert self._near(temp=75.5, share=-0.5).at(self.NOW.timestamp())[1] == -0.5
        assert self._near(temp=70.0, share=-0.5).at(self.NOW.timestamp())[1] == 0.0
        assert self._near(temp=75.5, share=-0.5, can=frozenset({"heat"})).at(self.NOW.timestamp())[1] == 0.0

    def test_the_temperatures_change_with_the_hour(self):
        later = self.NOW + timedelta(hours=4)
        band = [
            {"ts": self.NOW.isoformat(), "lower": 60.0, "upper": 80.0},
            {"ts": later.isoformat(), "lower": 68.0, "upper": 76.0},
            {"ts": "x", "lower": 90.0, "upper": 91.0},
            {"ts": later.isoformat(), "lower": None, "upper": 76.0},
        ]
        rows = [
            {"ts": (self.NOW - timedelta(minutes=10 * i)).isoformat(), "near_f": 68.0, "near_u": 0.5}
            for i in range(300, 0, -1)
        ]
        near = lz.forecast(now=self.NOW, reading_f=68.0, path=None, rows=rows, band=band)
        assert near is not None
        assert near.at(self.NOW.timestamp() + 3600)[1] == 0.0
        assert near.at(later.timestamp() + 3600)[1] == pytest.approx(0.5)
