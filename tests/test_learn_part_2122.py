"""Issue #2122: the live observations tell when a stretch ended, and why a stretch taught nothing.

Occupant story: the house drifts with everything off, or warms up in the sun. Then somebody opens a window, the fan or
the ventilator starts, a sensor drops out, or the learning engine refuses the numbers. The stretch must end for the
right reason, the drift must be fitted once, and nothing may stop the zone.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor.const import (
    OBS_TYPE_HVAC_COOL,
    OBS_TYPE_HVAC_HEAT,
    OBS_TYPE_PASSIVE_DECAY,
    OBS_TYPE_SOLAR_GAIN,
    OBS_TYPE_VENT_MECH_DECAY,
    REJECT_FAN_ACTIVATED,
    REJECT_HVAC_UNREPORTED,
    REJECT_OLS_BAD_FIT,
    REJECT_STRETCH_ENDED,
    THERMAL_MAX_OBS_SAMPLES,
    THERMAL_ROLLING_MAX_WINDOW_MINUTES,
)
from custom_components.climate_advisor.history_fits_live import HistoryFitsLive
from custom_components.climate_advisor.observations_live import REJECTION_LOG_CAP, ObservationsLive
from tests.helpers.multi_patch import patch_zone_clock
from tests.test_thermal_event import _make_dt_mock
from tools.sim_harness._loop import run_coro

NOON = datetime(2026, 4, 28, 12, 0, tzinfo=UTC)


class _House:
    """What the part asks of its zone. Everything off, 70 F inside, 55 F outside, at noon."""

    def __init__(self) -> None:
        self.climate = SimpleNamespace(state="off", attributes={"hvac_action": "idle"})
        self.hass = SimpleNamespace(states=SimpleNamespace(get=lambda _eid: self.climate))
        self.config = {"climate_entity": "climate.test"}
        self.engine = SimpleNamespace(
            fan_owner=SimpleNamespace(active=False),
            natural_vent=SimpleNamespace(active=False),
            _paused_by_door=False,
            is_paused_by_door=False,
        )
        self.learning = MagicMock()
        self.learning._state.rejection_log = {}
        self.learning._commit_event_from_dict.return_value = ({"hvac_mode": "solar"}, None, 0.9)
        self.history_fits = MagicMock()
        self.log_id = "zone"
        self.indoor: float | None = 70.0
        self.outdoor_temp: float | None = 55.0
        self.windows_open = self.fan = self.blocked = False
        self.ventilator = (0.0, 0.0)
        self.started: list = []
        self.sessions = 0

    def learning_exclusion(self):
        return None

    def learning_fits_blocked(self):
        return self.blocked

    def learning_indoor_f(self):
        return self.indoor

    def learning_outdoor_f(self):
        return self.outdoor_temp

    def any_sensor_open(self):
        return self.windows_open

    def fan_running(self):
        return self.fan

    def ventilation_fractions(self, _now):
        return self.ventilator

    def sun_strength(self, _hour):
        return 0.5

    def count_thermal_session(self):
        self.sessions += 1

    async def _done(self, value):
        return value

    def executor_job(self, fn, *args):
        job = self._done(fn(*args))
        self.started.append(job)
        return job

    def spawn(self, coro):
        self.started.append(coro)


@pytest.fixture
def house():
    h = _House()
    yield h
    for coro in h.started:
        coro.close()


@pytest.fixture
def part(house) -> ObservationsLive:
    p = ObservationsLive(MagicMock())
    p.host = house
    return p


def _sample(part: ObservationsLive, at: datetime = NOON) -> None:
    with patch_zone_clock(_make_dt_mock(at)):
        part.sample()


def _stretch(part: ObservationsLive, obs_type: str, temps: list[float], *, minutes: int = 25, **more) -> dict:
    """An open stretch that began ``minutes`` ago, with one reading per temperature, last read just now."""
    start = NOON - timedelta(minutes=minutes)
    step = timedelta(minutes=minutes) / max(1, len(temps))
    obs = {
        "obs_type": obs_type,
        "obs_id": "x",
        "status": "monitoring",
        "start_time": start.isoformat(),
        "last_sample_time": NOON.isoformat(),
        "samples": [
            {"indoor_temp_f": t, "outdoor_temp_f": 55.0, "timestamp": (start + i * step).isoformat()}
            for i, t in enumerate(temps)
        ],
        **more,
    }
    part._pending[obs_type] = obs
    return obs


def _reasons(part: ObservationsLive, obs_type: str) -> list[tuple]:
    return [(e.get("reason"), e["reason_code"]) for e in part.rejections(obs_type)]


def _open_windows(h):
    h.windows_open = True


def _fan_on(h):
    h.engine.fan_owner.active = h.fan = True


def _ventilator_on(h):
    h.ventilator = (1.0, 0.0)


def _heating(h):
    h.climate.state, h.climate.attributes = "heat", {"hvac_action": "heating"}


def _mode_without_action(h):
    h.climate.state, h.climate.attributes = "heat", {}


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        (_open_windows, "sensor_opened"),
        (_fan_on, "fan_activated"),
        (_ventilator_on, "ventilation_started"),
        (_heating, "hvac_started"),
    ],
)
def test_a_drift_that_ends_is_fitted_once_and_noted_as_ended(part, house, event, reason):
    _stretch(part, OBS_TYPE_PASSIVE_DECAY, [70.0, 69.9])
    event(house)
    _sample(part)
    house.history_fits.fit_passive.assert_called_once_with(backfill=False)
    assert _reasons(part, OBS_TYPE_PASSIVE_DECAY) == [(reason, REJECT_STRETCH_ENDED)]
    assert OBS_TYPE_PASSIVE_DECAY not in part._pending


def test_a_heating_mode_that_reports_no_run_ends_drift_and_sun_without_a_fit(part, house):
    _stretch(part, OBS_TYPE_PASSIVE_DECAY, [70.0])
    _stretch(part, OBS_TYPE_SOLAR_GAIN, [70.0])
    _stretch(part, OBS_TYPE_VENT_MECH_DECAY, [70.0])
    _mode_without_action(house)
    _sample(part)
    house.history_fits.fit_passive.assert_not_called()
    house.history_fits.fit_ventilator.assert_not_called()
    for kind in (OBS_TYPE_PASSIVE_DECAY, OBS_TYPE_SOLAR_GAIN, OBS_TYPE_VENT_MECH_DECAY):
        assert [code for _r, code in _reasons(part, kind)] == [REJECT_HVAC_UNREPORTED]


@pytest.mark.parametrize("temps", [[55.5] * 6, [55.5] * 3])
def test_a_drift_ends_when_the_house_has_reached_the_outdoor_temperature(part, house, temps):
    house.indoor = 55.5
    _stretch(part, OBS_TYPE_PASSIVE_DECAY, temps)
    _sample(part)
    ended = len(temps) >= 5
    assert house.history_fits.fit_passive.called is ended
    assert (OBS_TYPE_PASSIVE_DECAY not in part._pending) is ended


def test_a_drift_as_long_as_the_window_is_fitted_and_closed(part, house):
    _stretch(part, OBS_TYPE_PASSIVE_DECAY, [70.0] * (THERMAL_ROLLING_MAX_WINDOW_MINUTES // 5))
    _sample(part)
    house.history_fits.fit_passive.assert_called_once_with(backfill=False)
    assert _reasons(part, OBS_TYPE_PASSIVE_DECAY) == [("max_window_reached", REJECT_STRETCH_ENDED)]


@pytest.mark.parametrize(
    ("event", "reason", "code"),
    [
        (_open_windows, "sensor_opened", None),
        (_fan_on, "fan_activated", REJECT_FAN_ACTIVATED),
        (_ventilator_on, "ventilation_started", None),
        (_heating, "hvac_started", None),
    ],
)
def test_warming_by_the_sun_stops_counting_when_something_else_moves_the_air(part, house, event, reason, code):
    _stretch(part, OBS_TYPE_SOLAR_GAIN, [70.0, 70.0])
    event(house)
    _sample(part)
    ((got, got_code),) = _reasons(part, OBS_TYPE_SOLAR_GAIN)
    assert got == reason and (code is None or got_code == code)


def test_the_sun_going_away_commits_what_was_seen(part, house):
    _stretch(part, OBS_TYPE_SOLAR_GAIN, [71.0 + 0.1 * i for i in range(18)] + [72.4, 72.3, 72.2, 72.1], minutes=20)
    _sample(part)
    assert part._pending[OBS_TYPE_SOLAR_GAIN]["status"] == "committing"
    run_coro(house.started.pop())
    assert OBS_TYPE_SOLAR_GAIN not in part._pending
    assert part.rejections(OBS_TYPE_SOLAR_GAIN) == []
    assert house.sessions == 0  # only heating and cooling runs are counted


def test_a_heating_run_that_is_accepted_is_counted_for_the_day(part, house):
    part._pending[OBS_TYPE_HVAC_HEAT] = {"obs_type": OBS_TYPE_HVAC_HEAT}
    run_coro(part._commit(OBS_TYPE_HVAC_HEAT))
    assert house.sessions == 1 and part.pending_count == 0


def test_numbers_the_engine_refuses_are_noted_with_its_reason(part, house):
    house.learning._commit_event_from_dict.return_value = (None, None, 0.1)
    _stretch(part, OBS_TYPE_SOLAR_GAIN, [70.0, 70.1])
    run_coro(part._commit(OBS_TYPE_SOLAR_GAIN))
    (event,) = part.rejections(OBS_TYPE_SOLAR_GAIN)
    assert event["reason_code"] == REJECT_OLS_BAD_FIT and event["r_squared"] == 0.1
    assert house.learning._state.rejection_log[OBS_TYPE_SOLAR_GAIN] == [event]  # what the learning file stores


def test_paused_learning_drops_the_stretch_unrecorded(part, house):
    house.blocked = True
    _stretch(part, OBS_TYPE_SOLAR_GAIN, [70.0, 70.1])
    run_coro(part._commit(OBS_TYPE_SOLAR_GAIN))
    run_coro(part._commit(OBS_TYPE_SOLAR_GAIN))  # already gone: nothing happens
    house.learning._commit_event_from_dict.assert_not_called()
    assert part.pending_count == 0 and part.rejections(OBS_TYPE_SOLAR_GAIN) == []


def test_the_sun_going_away_after_a_few_readings_teaches_nothing(part, house):
    _stretch(part, OBS_TYPE_SOLAR_GAIN, [72.0, 71.9, 71.8, 71.7, 71.6], minutes=20)
    _sample(part)
    assert [reason for reason, _code in _reasons(part, OBS_TYPE_SOLAR_GAIN)] == ["temperature_falling"]
    house.learning._commit_event_from_dict.assert_not_called()


@pytest.mark.parametrize("change", [0.001, 0.0])
def test_too_many_readings_hand_the_stretch_over_for_learning(part, house, change):
    obs = _stretch(part, OBS_TYPE_SOLAR_GAIN, [70.0 + i * change for i in range(THERMAL_MAX_OBS_SAMPLES)])
    _sample(part)
    assert obs["status"] == "committing" and len(obs["samples"]) == THERMAL_MAX_OBS_SAMPLES
    assert len(house.started) == 1


@pytest.mark.parametrize("missing", ["indoor", "outdoor_temp"])
def test_a_sensor_that_drops_out_adds_no_reading(part, house, missing):
    obs = _stretch(part, OBS_TYPE_PASSIVE_DECAY, [70.0])
    obs["last_sample_time"] = None
    part._pending[OBS_TYPE_HVAC_COOL] = {"status": "monitoring", "_phase": "active", "active_samples": []}
    setattr(house, missing, None)
    _sample(part)
    assert len(obs["samples"]) == 1
    assert part._pending[OBS_TYPE_HVAC_COOL]["active_samples"] == []


def test_a_run_in_progress_is_sampled_on_thermostat_reports_but_not_twice_a_minute(part, house):
    run = {"status": "monitoring", "_phase": "active", "active_start": NOON.isoformat(), "active_samples": []}
    part._pending[OBS_TYPE_HVAC_HEAT] = run
    for seconds, expected in ((0, 1), (30, 1), (90, 2)):
        with patch_zone_clock(_make_dt_mock(NOON + timedelta(seconds=seconds))):
            part.sample_running("heating")
        assert len(run["active_samples"]) == expected
    assert run["active_samples"][-1]["elapsed_minutes"] == 1.5
    run["active_start"] = run["last_event_sample_time"] = 5  # unreadable stamps: the reading still counts
    part.sample_running("heating")
    assert run["active_samples"][-1]["elapsed_minutes"] == 0.0


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        (lambda h: None, "ventilation_stopped"),
        (lambda h: (_ventilator_on(h), _open_windows(h)), "sensor_opened"),
        (lambda h: (_ventilator_on(h), _heating(h)), "hvac_started"),
        (lambda h: (_ventilator_on(h), _fan_on(h)), "fan_activated"),
    ],
)
def test_a_ventilator_stretch_that_ends_is_fitted(part, house, event, reason):
    _stretch(part, OBS_TYPE_VENT_MECH_DECAY, [70.0])
    event(house)
    _sample(part)
    house.history_fits.fit_ventilator.assert_called_once()
    assert _reasons(part, OBS_TYPE_VENT_MECH_DECAY) == [(reason, REJECT_STRETCH_ENDED)]


def test_a_very_long_ventilator_stretch_is_opened_again_without_a_note(part, house):
    old = _stretch(part, OBS_TYPE_VENT_MECH_DECAY, [70.0], minutes=THERMAL_ROLLING_MAX_WINDOW_MINUTES + 1)
    _ventilator_on(house)
    _sample(part)
    assert part._pending.get(OBS_TYPE_VENT_MECH_DECAY) is not old
    assert part.rejections(OBS_TYPE_VENT_MECH_DECAY) == []
    house.history_fits.fit_ventilator.assert_not_called()


def _unreadable_stamps(now: datetime = NOON) -> MagicMock:
    """The clock with Home Assistant's own reaction to a stamp that is no text: an error."""
    clock = _make_dt_mock(now)
    clock.parse_datetime.side_effect = TypeError("expected string")
    return clock


def test_a_stretch_with_unreadable_stamps_goes_on(part, house):
    obs = _stretch(part, OBS_TYPE_SOLAR_GAIN, [70.0, 70.0], last_sample_time=None)
    part._pending[OBS_TYPE_HVAC_COOL] = run = {
        "status": "monitoring",
        "_phase": "active",
        "active_start": "x",
        "last_event_sample_time": "x",
        "active_samples": [],
    }
    with patch_zone_clock(_unreadable_stamps()):
        part.sample()
        part.sample_running("cooling")
        assert part._elapsed_minutes(obs, NOON) == 0.0
    assert [s["elapsed_minutes"] for s in run["active_samples"]] == [0.0, 0.0]
    assert obs["status"] == "monitoring" and len(obs["samples"]) == 3


def test_nothing_starts_while_learning_is_left_out_or_not_there_yet(part, house):
    with patch_zone_clock(_make_dt_mock(NOON)):
        del house.learning
        run_coro(part.start_hvac("heat"))
        part.sample()
        house.learning_exclusion = lambda: "paused"
        run_coro(part.start_hvac("heat"))
        part.sample()
    assert part.pending_count == 0


def test_an_unreadable_start_reads_as_just_started():
    assert ObservationsLive._elapsed_minutes({"start_time": 5}, NOON) == 0.0
    assert ObservationsLive._elapsed_minutes({}, NOON) == 0.0


def test_the_debug_view_lists_open_stretches_also_with_unreadable_stamps(part):
    _stretch(part, OBS_TYPE_PASSIVE_DECAY, [70.0, 69.0], minutes=10)
    part._pending[OBS_TYPE_SOLAR_GAIN] = {"start_time": 5, "last_sample_time": 5}
    with patch_zone_clock(_make_dt_mock(NOON)):
        rows = {r["obs_type"]: r for r in part.pipeline_summary()["pending"]}
    assert rows[OBS_TYPE_PASSIVE_DECAY]["elapsed_minutes"] == 10.0
    with patch_zone_clock(_unreadable_stamps()):
        rows = {r["obs_type"]: r for r in part.pipeline_summary()["pending"]}
    assert rows[OBS_TYPE_PASSIVE_DECAY]["elapsed_minutes"] is None
    assert rows[OBS_TYPE_SOLAR_GAIN]["elapsed_minutes"] is None
    assert rows[OBS_TYPE_SOLAR_GAIN]["status"] == "unknown"


def test_an_event_that_is_not_a_record_is_no_end_of_a_stretch():
    assert not ObservationsLive._is_stretch_end(OBS_TYPE_PASSIVE_DECAY, "damaged")


@pytest.mark.parametrize("stored", [None, ["x"], "x"])
def test_a_damaged_rejection_log_starts_empty(part, house, stored):
    house.learning._state.rejection_log = stored
    part.load({})
    assert part._rejection_log == {}


def test_the_stored_rejections_are_read_back_and_capped(part, house):
    rows = [{"n": i} for i in range(REJECTION_LOG_CAP + 5)]
    house.learning._state.rejection_log = {OBS_TYPE_SOLAR_GAIN: rows, OBS_TYPE_HVAC_HEAT: "damaged"}
    part.load({})
    assert part.rejections(OBS_TYPE_SOLAR_GAIN) == rows[5:]
    assert part.rejections(OBS_TYPE_HVAC_HEAT) == []
    part.add_rejection(OBS_TYPE_SOLAR_GAIN, {"n": "new"})
    assert len(part.rejections(OBS_TYPE_SOLAR_GAIN)) == REJECTION_LOG_CAP
    assert part.save() == {}  # the learning file keeps them, not the zone's state


def test_leaving_learning_out_drops_every_open_stretch_unrecorded(part):
    _stretch(part, OBS_TYPE_PASSIVE_DECAY, [70.0])
    part.drop_all()
    assert part.pending_count == 0 and part._rejection_log == {}


FITS = ("fit_passive", "fit_windows", "fit_fan", "fit_solar_phase", "fit_solar_phase_ac")


def _history(monkeypatch, house) -> tuple[HistoryFitsLive, list[str]]:
    part = HistoryFitsLive(MagicMock())
    part.host = house
    house.learning.reset_vent_rates.return_value = 0
    house.learning.get_thermal_model.return_value = None
    ran: list[str] = []
    for name in FITS:
        monkeypatch.setattr(part, name, lambda _n=name, **_kw: ran.append(_n))
    return part, ran


def test_the_first_cycle_reads_the_old_history_once_and_no_later_start_does(monkeypatch, house):
    part, ran = _history(monkeypatch, house)
    part.first_cycle()
    assert [ran.count(n) for n in FITS] == [2, 3, 3, 1, 1]
    house.learning.seed_vent_rates_from_fits.assert_called_once_with()
    ran.clear()
    part.first_cycle()
    assert ran == []

    later, ran = _history(monkeypatch, house)
    later.load({**part.save(), "solar_phase_ac_backfill": True})
    later.first_cycle()
    assert ran == []


def test_the_old_history_waits_while_learning_is_blocked(monkeypatch, house):
    part, ran = _history(monkeypatch, house)
    house.blocked = True
    part.first_cycle()
    assert ran == [] and not any(part.save().values())


def test_a_damaged_fit_date_does_not_lose_the_other_flags(monkeypatch, house):
    part, _ran = _history(monkeypatch, house)
    part.load({"passive_k_backfilled": True, "last_solar_phase_fit_date": "yesterday"})
    assert part.save()["passive_k_backfilled"] and part.save()["last_solar_phase_fit_date"] is None


def test_history_rows_with_unreadable_times_are_passed_over(house):
    part = HistoryFitsLive(MagicMock())
    part.host = house
    rows = [{"ts": "broken", "indoor": 70.0, "outdoor": 50.0, "hvac": "off", "fan": False}] * 60
    assert part._extract_passive_windows(rows, 30) == []
    assert part._extract_ventilated_windows(rows, 30, fan_state=False) == []
