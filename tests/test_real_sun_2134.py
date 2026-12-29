"""The real sun in the house models (Issue #2134): right for the place and date, and never paired with old learning."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor import predictor_emitter as em
from custom_components.climate_advisor import predictor_v4 as p4
from custom_components.climate_advisor import real_sun, v4_shadow

DENVER = (39.74, -104.98)
SODANKYLA = (67.4, 26.6)
QUITO = (-0.18, -78.47)
TZ = ZoneInfo("America/Denver")
ROOM = "sensor.room"
HOUSE = {"a_o": 0.05, "a_w": 0.1, "a_f": 0.3, "c_hm": 0.2, "c_mh": 0.08, "s": 2.5, "phase": 1.5, "q_h": 6.0, "q_c": 6.0}


@pytest.fixture(autouse=True)
def _no_location():
    real_sun.set_home(None, None)
    yield
    real_sun.set_home(None, None)


def _noon(place, month, day=21):
    """The highest sun of the day at ``place``."""
    start = datetime(2026, month, day, tzinfo=UTC).timestamp()
    return max(real_sun.elevation(start + 300 * k, *place) for k in range(288))


# ------------------------------------------------------------------------------------------------------- the sun
@pytest.mark.parametrize("place", [DENVER, SODANKYLA, QUITO, (-43.5, 172.6)])
@pytest.mark.parametrize(("month", "tilt"), [(6, 23.44), (12, -23.44), (3, 0.0)])
def test_noon_height_is_ninety_minus_the_distance_to_the_overhead_latitude(place, month, tilt):
    assert _noon(place, month) == pytest.approx(90.0 - abs(place[0] - tilt), abs=0.7)


def test_day_length_follows_the_season():
    def daylight(place, month):
        start = datetime(2026, month, 21, tzinfo=UTC).timestamp()
        return sum(real_sun.elevation(start + 300 * k, *place) > 0 for k in range(288)) / 12.0

    assert daylight(DENVER, 6) == pytest.approx(14.9, abs=0.3)
    assert daylight(DENVER, 12) == pytest.approx(9.3, abs=0.3)
    assert daylight(QUITO, 6) == pytest.approx(12.0, abs=0.2)
    assert daylight(SODANKYLA, 12) == 0.0  # polar night
    assert daylight(SODANKYLA, 6) == 24.0  # midnight sun


def test_a_low_sun_is_weak_and_a_sun_below_the_horizon_gives_nothing():
    assert real_sun.clear_sky(-1.0) == 0.0 and real_sun.clear_sky(0.0) == 0.0
    values = [real_sun.clear_sky(h) for h in range(1, 91)]
    assert values == sorted(values)
    assert values[0] < 0.05 and values[-1] == pytest.approx(1.0, abs=0.02)


# -------------------------------------------------------------------------------------------------- the location
@pytest.mark.parametrize("bad", [(None, None), (0, 0), (91, 0), (10, 181), ("40", "10"), (float("nan"), 5), (True, 5)])
def test_a_location_that_is_not_one_keeps_the_fixed_curve(bad):
    real_sun.set_home(*DENVER)
    assert real_sun.set_home(*bad) is True
    assert not real_sun.home_known() and real_sun.encode_home() is None
    ts = datetime(2026, 6, 1, 13, tzinfo=TZ)
    assert type(real_sun.with_sun(13.0, ts)) is float
    assert real_sun.sun_term(13.0, 0.0) == pytest.approx(1.0)
    assert real_sun.sun_term(7.9, 0.0) == real_sun.sun_term(18.0, 0.0) == 0.0


def test_a_worker_gets_the_location_with_its_job():
    real_sun.set_home(*DENVER)
    raw = real_sun.encode_home()
    real_sun.set_home(None, None)
    payload = {"now": "2026-06-01T12:00:00+00:00", "home": raw}
    v4_shadow.job_clock_and_archive(payload)
    assert real_sun.encode_home() == {"at": list(DENVER), "sunlight": []}
    v4_shadow.job_clock_and_archive({"now": payload["now"]})  # no location: not the previous job's one
    assert not real_sun.home_known()


# ------------------------------------------------------------------------------------------------ the step's hour
def test_the_hour_is_still_the_clock_hour_and_the_lag_reads_earlier_sunlight():
    real_sun.set_home(*DENVER)
    ts = datetime(2026, 6, 1, 16, 0, tzinfo=TZ)
    hour = real_sun.with_sun(16.0, ts)
    assert hour == 16.0 and type(float(hour)) is float
    for lag in (0.0, 1.25, 3.0, 5.0):
        then = (ts - timedelta(hours=lag)).timestamp()
        assert real_sun.sun_term(hour, lag) == pytest.approx(real_sun.clear_sky(real_sun.elevation(then, *DENVER)))
    # between two stored points: in between, and never beyond the ends
    assert min(hour.light[4:6]) <= real_sun.sun_term(hour, 1.1) <= max(hour.light[4:6])
    assert real_sun.sun_term(hour, 9.0) == real_sun.sun_term(hour, 5.0)


def test_later_moves_the_sunlight_with_the_clock():
    real_sun.set_home(*DENVER)
    ts = datetime(2026, 6, 1, 23, 30, tzinfo=TZ)
    moved = real_sun.later(real_sun.with_sun(23.5, ts), 8.0)
    assert moved == pytest.approx(7.5)
    assert moved.light == real_sun.with_sun(7.5, ts + timedelta(hours=8)).light
    assert real_sun.later(23.5, 1.0) == pytest.approx(0.5)


# ---------------------------------------------------------------------------------------------- the house models
def _samples(days, place=DENVER, tz=TZ, start=datetime(2026, 5, 1, tzinfo=UTC), house=HOUSE, fit=None):
    """A house that lives under the real sun of ``place``; the thermostat never runs."""
    real_sun.set_home(*place)
    hp = [house[k] for k in p4.HOUSE_KEYS]
    h, m, out = 70.0, 70.0, []
    for k in range(days * 96):
        ts = start + timedelta(minutes=15 * k)
        lt = ts.astimezone(tz)
        o = 60.0 + 12.0 * math.sin((lt.hour + lt.minute / 60 - 9) * math.pi / 12) + 5 * math.sin(k / 211.0)
        hour = real_sun.for_model(real_sun.with_sun(lt.hour + lt.minute / 60.0, ts), fit or {"sun": "real"})
        h, m = p4.free_step(hp, h, m, out=o, win=0.0, fan=0.0, hour=hour)
        out.append(
            p4.V4Sample(
                ts=ts,
                readings={ROOM: h},
                outdoor_f=o,
                forecast_outdoor_f=o,
                hvac_action="idle",
                fan_running=False,
                windows_open=False,
                heat_sp_f=None,
                cool_sp_f=None,
            )
        )
    return out


def _fit(samples, tz=TZ, **kw):
    return p4.fit(samples, primary=ROOM, sensors=[ROOM], tz=tz, now=samples[-1].ts, **kw)


def test_the_fit_finds_the_real_sun_and_says_which_sun_it_learned():
    samples = _samples(12)
    model = _fit(samples)
    assert model.fit["sun"] == "real"
    assert model.house["s"] == pytest.approx(HOUSE["s"], rel=0.12)
    assert model.house["phase"] == pytest.approx(HOUSE["phase"], abs=0.35)
    real_sun.set_home(None, None)
    old = _fit(samples)
    assert "sun" not in old.fit
    assert model.fit["cost"] < 0.2 * old.fit["cost"]  # the fixed curve cannot describe this house


def _forecast(model, start, hours=24):
    inputs = [
        p4.V4Input(
            ts=start + timedelta(minutes=15 * (k + 1)),
            outdoor_f=60.0,
            windows_open=False,
            fan_running=False,
            heat_sp_f=None,
            cool_sp_f=None,
        )
        for k in range(hours * 4)
    ]
    got = p4.predict(model, now=start, readings={ROOM: 70.0}, mass_f=70.0, inputs=inputs, tz=TZ, openness_prior=False)
    return [v for _t, v in got[ROOM]]


def test_a_stored_model_keeps_the_sun_it_was_learned_with():
    samples = _samples(12)
    start = datetime(2026, 12, 21, 6, tzinfo=TZ)
    real_sun.set_home(None, None)
    old = _fit(samples)
    before = _forecast(old, start)
    real_sun.set_home(*DENVER)
    assert _forecast(old, start) == before  # an update alone changes nothing
    new = _fit(samples)
    summer = _forecast(new, datetime(2026, 6, 21, 6, tzinfo=TZ))
    assert max(summer) > max(_forecast(new, start)) + 1.0  # and a winter day warms the room less


def test_the_first_fit_with_the_real_sun_drops_only_the_old_suns_strength_and_lag():
    samples = _samples(12)
    real_sun.set_home(None, None)
    old = _fit(samples)
    real_sun.set_home(*DENVER)
    cold, warm = _fit(samples), _fit(samples, warm_start=old)
    assert warm.house["s"] == pytest.approx(cold.house["s"], rel=0.05)
    assert warm.fit["cost"] <= cold.fit["cost"] * 1.05


_EMPTY = p4.V4Model(
    schema_version=p4.V4_SCHEMA_VERSION,
    fitted_at="",
    primary=ROOM,
    sensors=(ROOM,),
    house=HOUSE,
    nodes={},
    thermostat=p4.V4Thermostat(on_below_f=1.0, on_above_f=1.0, burst_minutes=10.0, reading_step_f=1.0),
    forecast=p4.V4ForecastCorrection(hourly_bias_f=(0.0,) * 24, nowcast_tau_h=4.0),
    fit={},
    confidence="ok",
)


def _best(costs, previous, confidence="ok", month=6):
    times = [datetime(2026, month, 20, tzinfo=UTC) + timedelta(minutes=15 * k) for k in range(96 * 4)]
    calls = []

    def fit_with(sun, _start):
        name = sun.get("sun", "fixed")
        calls.append(name)
        return p4.dataclasses.replace(
            _EMPTY, confidence=confidence, fit={**sun, **({} if costs[name] is None else {"cost": costs[name]})}
        )

    best = real_sun.fit_best(fit_with, previous, times)
    return real_sun.sun_of(best.fit), calls, best


@pytest.mark.parametrize(
    ("previous", "real", "fixed", "chosen"),
    [
        (None, 90.0, 100.0, "real"),
        (None, 99.0, 100.0, "fixed"),  # not enough better to switch
        (None, 110.0, 100.0, "fixed"),
        ({"sun": "real"}, 101.0, 100.0, "real"),  # and not enough worse to switch back
        ({"sun": "real"}, 110.0, 100.0, "fixed"),
    ],
)
def test_each_home_keeps_the_sun_that_describes_it_better(previous, real, fixed, chosen):
    real_sun.set_home(*DENVER)
    got, _calls, best = _best({"real": real, "fixed": fixed}, previous)
    assert got == chosen
    assert best.fit["sun_costs"] == {"real": real, "fixed": fixed}
    assert f"sun={chosen}" in real_sun.describe(best.fit)


def test_one_fit_is_enough_without_a_location_or_without_enough_history():
    assert _best({"real": 1.0, "fixed": 100.0}, {"sun": "real"})[:2] == ("fixed", ["fixed"])
    real_sun.set_home(*DENVER)
    assert _best({"real": None, "fixed": None}, None)[1] == ["fixed"]


def test_nothing_is_compared_in_the_dark():
    real_sun.set_home(*SODANKYLA)
    assert _best({"real": 100.0, "fixed": 1.0}, {"sun": "real"}, month=12)[:2] == ("real", ["real"])
    assert _best({"real": 1.0, "fixed": 100.0}, None, month=12)[:2] == ("fixed", ["fixed"])


def test_a_polar_winter_keeps_what_the_summer_taught():
    tz = ZoneInfo("Europe/Helsinki")
    summer = _fit(_samples(12, SODANKYLA, tz, datetime(2026, 8, 1, tzinfo=UTC)), tz)
    dark = _samples(12, SODANKYLA, tz, datetime(2026, 12, 12, tzinfo=UTC))
    winter = _fit(dark, tz, warm_start=summer)
    assert winter.house["s"] == pytest.approx(summer.house["s"])
    assert winter.house["phase"] == pytest.approx(summer.house["phase"])
    assert winter.fit["sun"] == "real"  # neither sun explains a dark month better: nothing switches


def test_the_radiator_model_steps_and_fits_with_the_same_sun():
    samples = _samples(12)
    model = em.fit(samples, primary=ROOM, tz=TZ, now=samples[-1].ts)
    assert model.fit["sun"] == "real"
    hp = [HOUSE[k] for k in p4.HOUSE_KEYS]
    ts = datetime(2026, 6, 1, 14, tzinfo=TZ)
    hour = real_sun.with_sun(14.0, ts)
    v4 = p4.free_step(hp, 70.0, 70.0, out=50.0, win=0.0, fan=0.0, hour=hour)
    heat = em.step_heat(hp, 1.0, 70.0, 70.0, 0.0, 0.0, out=50.0, win=0.0, fan=0.0, hour=hour)
    assert heat[0] == pytest.approx(v4[0], abs=1e-12)
    roll = em.rollout(
        hp, 1.0, h0=70.0, m0=70.0, e0=0.0, out=[50.0], win=[0.0], fan=[0.0], hours=[hour], heat_u=[0.0], cool_u=[0.0]
    )
    assert roll.primary[0] == pytest.approx(v4[0], abs=1e-12)
