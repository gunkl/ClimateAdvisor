"""Issue #1987: the Heating demand sensor, 0-100 % of the heating's full output.

Occupant view: the number an automation may follow is right (it holds the room at its target), it learns by itself, and
the sensor is empty, with the reason, whenever the number would be wrong: a house not learned yet, too few heating days,
a device whose real output Climate Advisor cannot see.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor import heating_demand as hd
from custom_components.climate_advisor import heating_demand_live as live
from custom_components.climate_advisor import v4_shadow
from custom_components.climate_advisor import zone_capability as zc
from custom_components.climate_advisor.predictor_v4 import V4Sample
from custom_components.climate_advisor.sensor import ClimateAdvisorHeatingDemandSensor
from tools.sim_harness import heating_demand_sweep as sweep

HOUSE = {"a_o": 0.05, "a_w": 0.1, "a_f": 0.3, "c_hm": 0.4, "c_mh": 0.1, "s": 0.5, "phase": 3.0, "q_h": 4.0, "q_c": 4.0}
NIGHT = datetime(2026, 1, 15, 3, 0, tzinfo=UTC)


# ── the number ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _pct(**kw):
    args = {"target": 70.0, "indoor": 70.0, "outdoor": 30.0, "hour": 3.0, **kw}
    return hd.demand_percent(HOUSE, **args)


def test_on_target_the_number_is_the_house_loss_as_a_share_of_the_output():
    assert _pct() == pytest.approx(50.0)  # 0.05 * 40 / 4
    assert _pct(outdoor=50.0) == pytest.approx(25.0)


def test_a_cold_room_asks_for_more_and_a_warm_one_for_less():
    assert _pct(indoor=69.0) == pytest.approx(50.0 + hd.ROOM_GAIN_PCT_PER_F)
    assert _pct(indoor=71.0) == pytest.approx(50.0 - hd.ROOM_GAIN_PCT_PER_F)


def test_sun_lowers_it_and_it_stays_between_0_and_100():
    assert _pct(hour=16.0) < _pct()
    assert _pct(target=60.0) == 0.0  # bedtime: the room is far above the new target
    assert _pct(indoor=60.0) == 100.0
    assert _pct(outdoor=80.0) == 0.0


# ── the nightly check ──────────────────────────────────────────────────────────────────────────────────────────────


def _days(n, *, duty=0.5, room=70.0, start=datetime(2026, 1, 5, tzinfo=UTC), **kw):
    """Constant weather at which HOUSE (no sun) needs exactly 50 %."""
    base = V4Sample(
        ts=start,
        outdoor_f=30.0,
        forecast_outdoor_f=30.0,
        hvac_action="heating",
        fan_running=False,
        windows_open=False,
        heat_sp_f=70.0,
        cool_sp_f=None,
        readings={"sensor.room": room},
        heat_duty=duty,
        cool_duty=0.0,
    )
    return [replace(base, ts=start + timedelta(minutes=15 * i), **kw) for i in range(n * 96)]


NO_SUN = {**HOUSE, "s": 0.0}


def _check(samples, house=NO_SUN):
    return hd.energy_check(samples, house, primary="sensor.room", tz=UTC)


def test_a_right_model_has_no_error_and_a_wrong_one_shows_it():
    assert _check(_days(7)) == {"days": 7, "error_pts": 0.0, "flat_out_share": 0.0}
    assert _check(_days(7), {**NO_SUN, "q_h": 8.0})["error_pts"] == pytest.approx(25.0)


def test_errors_of_opposite_days_do_not_cancel_out():
    mixed = _days(3, duty=0.4) + _days(3, duty=0.6, start=datetime(2026, 1, 8, tzinfo=UTC))
    assert _check(mixed)["error_pts"] == pytest.approx(10.0)


def test_too_few_or_unusable_days_give_no_error_number():
    assert _check(_days(2))["error_pts"] is None
    assert _check(_days(7, windows_open=True))["days"] == 0
    assert _check(_days(7, duty=0.0))["days"] == 0  # summer: no heating to compare
    assert _check(_days(7, outdoor_f=None))["days"] == 0
    assert _check(_days(7), {**NO_SUN, "q_h": 0.5})["days"] == 0


def test_the_climate_advisor_reading_stands_in_for_a_missing_room_sensor():
    assert _check(_days(4, readings={"_ca": 70.0}))["days"] == 4


def test_heating_that_never_turns_down_in_a_steady_room_is_flat_out():
    assert _check(_days(7, duty=1.0))["flat_out_share"] > 0.9
    warming = [replace(s, readings={"sensor.room": 60 + i / 10}) for i, s in enumerate(_days(1, duty=1.0))]
    assert hd.flat_out_share(warming, "sensor.room") == 0.0  # a long recovery is real full output
    assert hd.flat_out_share([], "sensor.room") == 0.0


@pytest.mark.parametrize(
    ("house", "check", "reason"),
    [
        (HOUSE, {"error_pts": 2.0, "flat_out_share": 0.0}, None),
        (HOUSE, {"error_pts": hd.ERROR_LIMIT_PTS + 0.1, "flat_out_share": 0.0}, hd.REASON_ERROR),
        (HOUSE, {"error_pts": 2.0, "flat_out_share": 0.5}, hd.REASON_NO_OUTPUT),
        ({**HOUSE, "q_h": 0.5}, {"error_pts": 1.0}, hd.REASON_NO_OUTPUT),
        (HOUSE, {"error_pts": None}, hd.REASON_FEW_DAYS),
        (HOUSE, None, hd.REASON_FEW_DAYS),  # a model fitted before this version: until the next nightly fit
    ],
)
def test_why_it_is_not_published(house, check, reason):
    assert hd.not_learned_reason(house, check) == reason


def test_a_failing_check_never_fails_the_fit(caplog):
    model: dict = {"primary": "sensor.room"}  # no house
    v4_shadow.add_heating_demand_check(model, _days(3), UTC)
    assert hd.CHECK_KEY not in model
    assert "heating demand check failed" in caplog.text


# ── the real nightly fits on a messier plant (tools/sim_harness/heating_demand_sweep.py) ───────────────────────────


@pytest.mark.parametrize(
    "case",
    [
        sweep.FitCase("onoff", "mid", 0.03, 6.0, 7),
        sweep.FitCase("onoff", "leaky", 1.0, 0.0, 7),
        sweep.FitCase("mod", "mid", 4.0, 6.0, 7),
    ],
    ids=lambda c: f"{c.kind}-{c.house}-{c.tau_h}",
)
def test_after_a_week_the_number_is_right(case):
    result = sweep.run_fit_case(case)
    assert result.why_empty is None, result
    assert result.mean_error < 6.0, result


@pytest.mark.parametrize(
    "case",
    [
        sweep.FitCase("mod", "mid", 0.03, 0.0, 14),  # never switches off: 20 points wrong
        sweep.FitCase("blind", "leaky", 0.03, 6.0, 7, 3),  # turns down unseen: 30 points wrong
    ],
    ids=["never-switches-off", "output-not-seen"],
)
def test_a_wrong_number_is_never_published(case):
    result = sweep.run_fit_case(case)
    assert result.mean_error > 15.0, result
    assert result.why_empty == hd.REASON_NO_OUTPUT, result


@pytest.mark.parametrize("tau_h", [0.03, 4.0])
def test_a_device_that_follows_it_keeps_the_room_at_target(tau_h):
    """Also with a house model that puts the heat loss 25 % too high; without the room correction it drifts 3 °F."""
    followed = sweep.run_follow_case(sweep.FollowCase(hd.ROOM_GAIN_PCT_PER_F, tau_h, loss_error=1.25), days=6)
    without = sweep.run_follow_case(sweep.FollowCase(0.0, tau_h, loss_error=1.25), days=6)
    assert followed.mean_off_f < 0.9, followed
    assert without.mean_off_f > 2.0, without


# ── the zone's answer ──────────────────────────────────────────────────────────────────────────────────────────────


def _coordinator(modes_unknown=False, **kw):
    model = {
        "confidence": "low",
        "house": dict(HOUSE),
        hd.CHECK_KEY: {"days": 7, "error_pts": 2.1, "flat_out_share": 0.0},
    }
    c = SimpleNamespace(
        emitter=SimpleNamespace(store=SimpleNamespace(model=None)),
        config={"comfort_heat": 70.0, "comfort_cool": 76.0, "sleep_heat": 70.0, "sleep_cool": 76.0},
        current_classification=None,  # active_thresholds_for() then reads the configured edges
        v4=SimpleNamespace(store=SimpleNamespace(v4_model=model), thermostat_modes_unknown=lambda: modes_unknown),
        _last_outdoor_temp=30.0,
        readings=SimpleNamespace(indoor_temp=lambda: 70.0),
        openings=SimpleNamespace(any_settled_open=lambda: False),
        fireplace=SimpleNamespace(burning=False),
        equipment=SimpleNamespace(service=lambda: zc.FULL_SERVICE),
    )
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _now(c, last=None):
    return live.heating_demand_now(c, last, NIGHT)


def test_a_learned_zone_answers_with_its_number_and_recent_error():
    answer = _now(_coordinator())
    assert answer == hd.HeatingDemand(50, hd.REASON_OK, 2.1)
    assert answer.attributes() == {"learning": False, "reason": "learned", "recent_error": 2.1}


def test_radiators_read_their_own_model_whatever_plans_the_zone():
    c = _coordinator()
    c.config["heating_system"] = "radiators"
    assert _now(c).reason == hd.REASON_NO_MODEL
    c.emitter.store.model = {**c.v4.store.v4_model, "house": {**HOUSE, "q_h": 8.0}}
    assert _now(c).percent == 25


def test_the_standard_model_switched_off_says_so():
    c = _coordinator()
    c.config.update(primary_engine="v3", shadow_engine="none")
    answer = _now(c)
    assert (answer.percent, answer.reason) == (None, hd.REASON_MODEL_OFF)
    assert answer.attributes()["learning"] is True


def test_an_unlearned_fit_is_empty_with_the_reason():
    c = _coordinator()
    c.v4.store.v4_model[hd.CHECK_KEY]["error_pts"] = 9.0
    assert _now(c) == hd.HeatingDemand(None, hd.REASON_ERROR, 9.0)


def test_a_window_or_a_fire_keeps_the_last_number():
    c = _coordinator(
        openings=SimpleNamespace(any_settled_open=lambda: True), readings=SimpleNamespace(indoor_temp=lambda: 62.0)
    )
    assert _now(c, last=47) == hd.HeatingDemand(47, hd.REASON_HELD_WINDOW, 2.1)
    c = _coordinator(fireplace=SimpleNamespace(burning=True))
    assert _now(c, last=47) == hd.HeatingDemand(47, hd.REASON_HELD_FIRE, 2.1)


def test_heating_locked_out_reads_zero_unless_the_safety_release_runs_it():
    off = zc.ZoneService(heat=False, heat_reason=zc.REASON_SEASON, defended_heat=False)
    assert _now(_coordinator(equipment=SimpleNamespace(service=lambda: off))) == hd.HeatingDemand(
        0, hd.REASON_HEATING_OFF
    )
    released = replace(off, defended_heat=True)
    assert _now(_coordinator(equipment=SimpleNamespace(service=lambda: released))).percent == 50


def test_no_reading_or_a_fault_is_empty():
    assert _now(_coordinator(readings=SimpleNamespace(indoor_temp=lambda: None))).reason == hd.REASON_NO_READING
    assert _now(_coordinator(readings=SimpleNamespace(indoor_temp=MagicMock(side_effect=RuntimeError)))).percent is None


def test_only_a_zone_that_can_heat_gets_the_sensor():
    cool_only = zc.ZoneService(heat=False, heat_reason=zc.REASON_EQUIPMENT)
    season = zc.ZoneService(heat=False, heat_reason=zc.REASON_SEASON)
    assert live.zone_can_heat(_coordinator()) is True
    assert live.zone_can_heat(_coordinator(equipment=SimpleNamespace(service=lambda: season))) is True
    assert live.zone_can_heat(_coordinator(equipment=SimpleNamespace(service=lambda: cool_only))) is False
    silent = _coordinator(equipment=SimpleNamespace(service=lambda: cool_only), modes_unknown=True)
    assert live.zone_can_heat(silent) is True  # an unavailable thermostat at startup


# ── the entity ─────────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_sensor_keeps_its_last_number_and_writes_only_changes(monkeypatch):
    answers = [
        hd.HeatingDemand(50, hd.REASON_OK, 2.0),
        hd.HeatingDemand(50, hd.REASON_OK, 2.0),
        hd.HeatingDemand(60, hd.REASON_OK, 2.0),
    ]
    seen: list = []

    def fake(_coordinator, last):
        seen.append(last)
        return answers[len(seen) - 1] if len(seen) <= len(answers) else hd.HeatingDemand(last, hd.REASON_HELD_WINDOW)

    monkeypatch.setattr("custom_components.climate_advisor.sensor.heating_demand_now", fake)
    entry = MagicMock(entry_id="zone1", title="Living Room")
    sensor = ClimateAdvisorHeatingDemandSensor(MagicMock(), entry)
    sensor.async_write_ha_state = MagicMock()
    assert sensor.native_value == 50
    assert sensor.extra_state_attributes["reason"] == "learned"
    sensor._refresh()
    sensor.async_write_ha_state.assert_not_called()
    sensor._refresh()
    sensor.async_write_ha_state.assert_called_once()
    sensor._refresh()  # a window opens
    sensor._refresh()
    assert seen == [None, 50, 50, 60, 60]
    assert sensor.native_value == 60


def test_every_reason_is_translated():
    import json
    import pathlib

    pkg = pathlib.Path(hd.__file__).parent
    for path in [pkg / "strings.json", *(pkg / "translations").glob("*.json")]:
        spec = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"]["heating_demand"]["state_attributes"]
        assert set(spec["reason"]["state"]) == set(hd.REASONS), path.name
