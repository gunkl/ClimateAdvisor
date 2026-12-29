"""The optional sunlight forecast (Issue #2134): the sensor's list, the third sun, and the zone's part."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor import predictor_v4 as p4
from custom_components.climate_advisor import real_sun
from custom_components.climate_advisor import sunlight_forecast_live as live
from custom_components.climate_advisor.sunlight_forecast import hours_from_attributes
from tests.test_real_sun_2134 import DENVER, ROOM, SODANKYLA, _samples

TZ = ZoneInfo("America/Denver")
T0 = datetime(2026, 6, 1, 18, tzinfo=UTC)  # noon in Denver, on the hour
H0 = int(T0.timestamp() // 3600)
ENTITY = "sensor.sunlight"


@pytest.fixture(autouse=True)
def _clean():
    real_sun.set_home(*DENVER)
    yield
    for owner in list(real_sun._by_owner):
        real_sun.drop_sunlight(owner)
    real_sun.set_home(None, None)


# ---- the sensor's list


def test_both_ways_to_list_it_give_the_same_hours():
    starts = [T0 + timedelta(hours=k) for k in range(3)]
    own = {"forecast": [{"start": t.isoformat(), "value": 100.0 * k} for k, t in enumerate(starts)]}
    # Open-Meteo: each value is the hour BEFORE its time
    meteo = {
        "time": [int((t + timedelta(hours=1)).timestamp()) for t in starts],
        "shortwave_radiation": [0.0, 100.0, 200.0],
    }
    assert hours_from_attributes(own, TZ) == {H0: 0.0, H0 + 1: 100.0, H0 + 2: 200.0}
    assert hours_from_attributes(meteo, TZ) == hours_from_attributes(own, TZ)


def test_a_time_without_a_zone_is_the_households_and_parts_of_an_hour_are_averaged():
    raw = [{"start": "2026-06-01T12:00", "value": 400}, {"start": "2026-06-01T12:30", "value": 600}]
    assert hours_from_attributes({"forecast": raw}, TZ) == {H0: 500.0}


def test_an_hour_without_a_value_is_left_out():
    raw = [{"start": T0.isoformat(), "value": None}, {"start": (T0 + timedelta(hours=1)).isoformat(), "value": 5}]
    assert hours_from_attributes({"forecast": raw}, TZ) == {H0 + 1: 5.0}


@pytest.mark.parametrize(
    "attributes",
    [
        {},
        {"forecast": []},
        {"forecast": "sunny"},
        {"forecast": ["sunny"]},
        {"forecast": [{"start": "soon", "value": 1}]},
        {"forecast": [{"start": float("nan"), "value": 1}]},
        {"forecast": [{"start": T0.isoformat(), "value": -1}]},
        {"forecast": [{"start": T0.isoformat(), "value": 5000}]},  # Wh of a whole roof, not W/m2
        {"forecast": [{"start": T0.isoformat(), "value": True}]},
        {"time": [1], "shortwave_radiation": [1, 2]},
        {"time": [1]},
    ],
)
def test_a_list_that_cannot_be_read_is_no_list(attributes):
    assert hours_from_attributes(attributes, TZ) is None


# ---- the third sun


def _cloudy(days: int, first: datetime = datetime(2026, 5, 20, tzinfo=UTC)) -> dict[int, float]:
    """Every other day overcast (a fifth of the sun), as W/m2 per hour."""
    out = {}
    for k in range(24 * days):
        hour = int(first.timestamp() // 3600) + k
        clear = sum(real_sun._clear_sky_at(hour * 3600.0 + 450 + 900 * j, DENVER) for j in range(4)) / 4
        out[hour] = 1000.0 * clear * (0.2 if (k // 24) % 2 else 1.0)
    return out


def test_the_share_of_a_clear_sky():
    real_sun.set_sunlight("zone", _cloudy(20))
    day = datetime(2026, 5, 20, tzinfo=UTC).timestamp()
    assert real_sun.sky_share(day + 14 * 3600, day + 23 * 3600) == pytest.approx(1.0)
    assert real_sun.sky_share(day + 38 * 3600, day + 47 * 3600) == pytest.approx(0.2)
    real_sun.drop_sunlight("zone")
    assert real_sun.sky_share(day, day + 86400) is None


def test_a_model_reads_only_the_sun_it_was_learned_with():
    ts = datetime(2026, 5, 21, 19, tzinfo=UTC)  # an overcast noon
    real_sun.set_sunlight("zone", _cloudy(20))
    hour = real_sun.with_sun(13.0, ts)
    clear = real_sun.sun_term(real_sun.for_model(hour, {"sun": "real"}), 0.0)
    cloud = real_sun.sun_term(real_sun.for_model(hour, {"sun": "forecast", "sun_share": 0.6}), 0.0)
    assert cloud == pytest.approx(0.2 * clear, rel=0.02)
    assert type(real_sun.for_model(hour, {})) is float
    # the source is gone: the home's usual share, not a clear sky
    real_sun.drop_sunlight("zone")
    hour = real_sun.with_sun(13.0, ts)
    usual = real_sun.sun_term(real_sun.for_model(hour, {"sun": "forecast", "sun_share": 0.6}), 0.0)
    assert usual == pytest.approx(0.6 * clear, rel=0.02)


def _house_under(sun: dict, days: int = 14):
    """The history of a house that feels ``sun`` (a fit record), from the same model the fit uses."""
    samples = _samples(days, start=datetime(2026, 5, 21, tzinfo=UTC), fit=sun)
    return samples


def test_the_nightly_fit_uses_the_forecast_where_it_describes_the_home_better():
    real_sun.set_sunlight("job", _cloudy(20))
    samples = _house_under({"sun": "forecast", "sun_share": 0.6})
    model = p4.fit(samples, primary=ROOM, sensors=[ROOM], tz=TZ, now=samples[-1].ts)
    assert model.fit["sun"] == "forecast"
    assert set(model.fit["sun_costs"]) == {"fixed", "real", "forecast"}
    assert real_sun.gains(model.fit)["forecast"] > real_sun.gains(model.fit)["real"]
    assert "sun=forecast" in real_sun.describe(model.fit)


def test_a_wrong_forecast_is_not_used():
    samples = _house_under({"sun": "real"})
    real_sun.set_sunlight("job", _cloudy(20))
    model = p4.fit(samples, primary=ROOM, sensors=[ROOM], tz=TZ, now=samples[-1].ts)
    assert model.fit["sun"] == "real" and "forecast" in model.fit["sun_costs"]


def test_a_few_days_of_sunlight_are_not_enough_and_a_lost_source_ends_its_use():
    times = [datetime(2026, 5, 20, tzinfo=UTC) + timedelta(minutes=15 * k) for k in range(96 * 14)]
    real_sun.set_sunlight("job", _cloudy(2))
    assert set(real_sun._candidates(times)) == {"fixed", "real"}
    seen = []

    def fit_with(sun, _start):
        seen.append(sun.get("sun", "fixed"))
        return dataclasses.replace(_MODEL, fit={**sun, "cost": 1.0})

    assert real_sun.sun_of(real_sun.fit_best(fit_with, {"sun": "forecast", "sun_share": 0.5}, times).fit) == "real"
    assert seen == ["real", "fixed"]


def test_a_polar_winter_keeps_the_forecast_sun():
    real_sun.set_home(*SODANKYLA)
    dark = [datetime(2026, 12, 10, tzinfo=UTC) + timedelta(minutes=15 * k) for k in range(96 * 10)]
    kept = {"sun": "forecast", "sun_share": 0.5}
    best = real_sun.fit_best(lambda sun, _s: dataclasses.replace(_MODEL, fit={**sun, "cost": 1.0}), kept, dark)
    assert {k: best.fit[k] for k in kept} == kept


_MODEL = p4.V4Model(
    schema_version=p4.V4_SCHEMA_VERSION,
    fitted_at="",
    primary=ROOM,
    sensors=(ROOM,),
    house={},
    nodes={},
    thermostat=p4.V4Thermostat(on_below_f=1.0, on_above_f=1.0, burst_minutes=10.0, reading_step_f=1.0),
    forecast=p4.V4ForecastCorrection(hourly_bias_f=(0.0,) * 24, nowcast_tau_h=4.0),
    fit={},
    confidence="ok",
)


# ---- the worker's payload


def _rows(hours: int, *, sunlight: int):
    return [
        {"ts": (T0 + timedelta(hours=k)).isoformat(), **({"sunlight": 500.0} if k < sunlight else {})}
        for k in range(hours)
    ]


def test_the_recorded_hours_travel_with_the_job_while_the_source_is_there():
    raw = json.loads(json.dumps(real_sun.encode_home(_rows(10, sunlight=10))))
    assert len(raw["sunlight"]) == 10
    # no value for two days: the source was removed or is dead
    assert real_sun.encode_home(_rows(80, sunlight=10))["sunlight"] == []
    assert real_sun.encode_home([{"ts": "never", "sunlight": 1}, None, {}])["sunlight"] == []


def test_a_job_inside_home_assistant_leaves_the_zones_own_sunlight():
    real_sun.set_sunlight("zone", {H0: 100.0})
    raw = real_sun.encode_home(_rows(3, sunlight=3))
    real_sun.take_home(raw)
    own = real_sun._by_owner["zone"][H0]
    assert real_sun._shares[H0] == own and H0 + 1 in real_sun._shares
    real_sun.take_home(real_sun.encode_home())  # a job without sunlight drops only the job's
    assert set(real_sun._by_owner) == {"zone"}


# ---- sunrise and sunset


def test_day_length():
    noon = datetime(2026, 6, 21, 12, tzinfo=TZ)
    rise, fall = real_sun.day_length(noon)
    assert abs((rise - noon.replace(hour=5, minute=32)).total_seconds()) < 240  # published: 05:32 and 20:31
    assert abs((fall - noon.replace(hour=20, minute=31)).total_seconds()) < 240
    real_sun.set_home(*SODANKYLA)
    helsinki = ZoneInfo("Europe/Helsinki")
    assert real_sun.day_length(datetime(2026, 6, 21, 12, tzinfo=helsinki)) is None
    assert real_sun.day_length(datetime(2026, 12, 21, 12, tzinfo=helsinki)) is None
    real_sun.set_home(None, None)
    assert real_sun.day_length(noon) is None and real_sun.sky_share(0, 1) is None


# ---- the zone's part


def _part(monkeypatch, *, entity=ENTITY, attributes=None, rows=(), model=None):
    state = None if attributes is None else SimpleNamespace(state="500", attributes=attributes)
    part = live.SunlightForecastLive.__new__(live.SunlightForecastLive)
    live.SunlightForecastLive.__init__(part, SimpleNamespace())
    box = {"state": state, "unsub": 0, "watched": None}
    part.host = SimpleNamespace(
        config={"sunlight_forecast_entity": entity} if entity else {},
        hass=SimpleNamespace(states=SimpleNamespace(get=lambda _e: box["state"])),
        entry_id="zone",
        scoped_sync=lambda cb: cb,
        chart_rows=lambda: list(rows),
        forecast_model=lambda: model,
    )

    def track(_hass, ids, cb):
        box["watched"], box["cb"] = ids, cb
        return lambda: box.__setitem__("unsub", box["unsub"] + 1)

    monkeypatch.setattr(live, "async_track_state_change_event", track)
    monkeypatch.setattr(live.dt_util, "now", lambda: T0.astimezone(TZ))
    monkeypatch.setattr(live.dt_util, "parse_datetime", datetime.fromisoformat, raising=False)
    return part, box


def _listing(first: float = 500.0):
    return {"forecast": [{"start": (T0 + timedelta(hours=k)).isoformat(), "value": first} for k in range(8)]}


def test_the_part_reads_the_sensor_and_records_the_current_hour(monkeypatch):
    before = [{"ts": (T0 - timedelta(hours=2)).isoformat(), "sunlight": 300.0}]
    part, box = _part(monkeypatch, attributes=_listing(), rows=before)
    asyncio.run(part.async_start())
    assert box["watched"] == [ENTITY]
    assert part.chart_column(T0) == {"sunlight": 500.0}
    assert {H0 - 2, H0, H0 + 1} <= set(real_sun._by_owner["zone"])  # the hours before a restart too
    box["state"] = SimpleNamespace(state="500", attributes=_listing(200.0))
    box["cb"](None)
    assert part.chart_column(T0) == {"sunlight": 200.0}
    part.stop()
    part.stop()
    assert box["unsub"] == 1 and "zone" not in real_sun._by_owner


def test_an_unreadable_sensor_keeps_the_hours_it_listed_and_says_so_once(monkeypatch, caplog):
    part, box = _part(monkeypatch, attributes=_listing())
    asyncio.run(part.async_start())
    for gone in (None, SimpleNamespace(state="unavailable", attributes={})):  # its service is down: no complaint
        box["state"] = gone
        part.update()
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    box["state"] = SimpleNamespace(state="500", attributes={"power": 3})
    part.update()
    part.update()
    assert part.chart_column(T0) == {"sunlight": 500.0}
    assert sum("no sunlight that can be read" in r.getMessage() for r in caplog.records) == 1


def test_without_a_sensor_nothing_is_watched_or_recorded(monkeypatch):
    part, box = _part(monkeypatch, entity=None)
    asyncio.run(part.async_start())
    part.update()
    part._read()
    assert box["watched"] is None and part.chart_column(T0) == {} and not real_sun._by_owner


def test_what_your_house_says_about_the_sun(monkeypatch):
    fit = {"sun": "forecast", "sun_costs": {"fixed": 100.0, "real": 90.0, "forecast": 64.0}}
    part, _box = _part(monkeypatch, attributes=_listing(), model={"fit": fit})
    asyncio.run(part.async_start())
    view = part.view()
    assert view["uses"] == "forecast" and view["closer_pct"] == 20.0 and view["compared"]
    assert view["sunrise"] < view["sunset"] and 0.3 < view["expected_share"] < 1.0
    part, _box = _part(monkeypatch, entity=None)
    view = part.view()
    assert view["uses"] is None and view["closer_pct"] is None and view["expected_share"] is None
    real_sun.set_home(None, None)
    assert part.view() is None
