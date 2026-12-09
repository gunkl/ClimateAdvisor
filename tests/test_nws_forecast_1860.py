"""Issue #1860: a weather service without a daily forecast (the National Weather Service) still gives a forecast.

Occupant view: with the National Weather Service as the weather entity, Climate Advisor plans each day from that
day's forecast high and low (from the twice-daily forecast, gaps filled from the hourly one), never from a forecast
saved weeks ago and never from "current outdoor temperature as the high, minus 15 as the low". A weather service that
gives no forecast at all is named in Settings and in Repairs.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import sys
import types
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import forecast_source as fs  # noqa: E402
from custom_components.climate_advisor.temperature import to_fahrenheit  # noqa: E402

_PST = timezone(timedelta(hours=-8))
_TODAY = date(2026, 12, 9)
_MORNING = datetime(2026, 12, 9, 10, 0, tzinfo=_PST)
_WEATHER = "weather.nws_home"
_NWS_FEATURES = fs.FEATURE_FORECAST_HOURLY | fs.FEATURE_FORECAST_TWICE_DAILY  # homeassistant/components/nws/weather.py


def _mod():
    return importlib.import_module("custom_components.climate_advisor.coordinator")


def _period(day: date, hour: int, is_daytime: bool, temp: float, **extra) -> dict:
    """One NWS twice-daily entry: ``datetime`` is the period's start time at the forecast point's offset."""
    start = datetime(day.year, day.month, day.day, hour, tzinfo=_PST)
    return {"datetime": start.isoformat(), "is_daytime": is_daytime, "temperature": temp, **extra}


def _nws_week(start: date = _TODAY) -> list[dict]:
    """``Today`` (from 10:00), ``Tonight``, then day/night pairs, as NWS lists them in the morning."""
    out = [_period(start, 10, True, 58.0, condition="sunny"), _period(start, 18, False, 41.0, condition="clear-night")]
    for k in range(1, 4):
        d = start + timedelta(days=k)
        out += [_period(d, 6, True, 60.0 + k), _period(d, 18, False, 40.0 + k)]
    return out


def _hourly_f(start: datetime, hours: int, temps) -> list[dict]:
    return [{"datetime": (start + timedelta(hours=h)).isoformat(), "temperature": temps(h)} for h in range(hours)]


def _by_date(entries: list[dict]) -> dict[date, dict]:
    return {fs.daily_entry_date(e): e for e in entries}


# ---- support detection -----------------------------------------------------------------------------------------------


class TestSupportDetection:
    @pytest.mark.parametrize(
        ("features", "expected"),
        [
            (_NWS_FEATURES, {"hourly", "twice_daily"}),
            (1, {"daily"}),
            (7, {"daily", "hourly", "twice_daily"}),
            (0, set()),
        ],
    )
    def test_reads_the_feature_bits(self, features, expected):
        assert fs.supported_forecast_types({"supported_features": features}) == frozenset(expected)

    @pytest.mark.parametrize("attrs", [None, {}, {"supported_features": None}, {"supported_features": True}])
    def test_unknown_when_the_entity_does_not_say(self, attrs):
        assert fs.supported_forecast_types(attrs) is None

    @pytest.mark.parametrize(
        ("supported", "expected"),
        [
            (None, "daily"),  # unknown: as before #1860
            (frozenset({"daily", "twice_daily", "hourly"}), "daily"),  # daily stays first
            (frozenset({"twice_daily", "hourly"}), "twice_daily"),
            (frozenset({"hourly"}), "hourly"),
            (frozenset(), None),
        ],
    )
    def test_daily_first_then_twice_daily_then_hourly(self, supported, expected):
        assert fs.daily_forecast_type(supported) == expected

    def test_offers_any_forecast(self):
        assert fs.offers_any_forecast({"supported_features": _NWS_FEATURES})
        assert fs.offers_any_forecast({})  # unknown is never flagged
        assert not fs.offers_any_forecast({"supported_features": 0})


# ---- twice-daily to daily --------------------------------------------------------------------------------------------


class TestTwiceDailyToDaily:
    def test_day_gives_the_high_and_the_following_night_the_low(self):
        out = _by_date(fs.build_daily_forecast(_nws_week(), [], "fahrenheit", _PST))
        assert (out[_TODAY]["temperature"], out[_TODAY]["templow"]) == (58.0, 41.0)
        tomorrow = _TODAY + timedelta(days=1)
        assert (out[tomorrow]["temperature"], out[tomorrow]["templow"]) == (61.0, 41.0)
        assert out[_TODAY]["condition"] == "sunny"
        # Day-shaped: one entry per date at local midnight, oldest first (the chart's day-spacing check reads this).
        assert out[_TODAY]["datetime"] == "2026-12-09T00:00:00-08:00"
        assert list(out) == sorted(out)

    def test_missing_night_has_no_low_without_hourly_and_the_hourly_low_with_it(self):
        week = [e for e in _nws_week() if e["is_daytime"]]
        assert "templow" not in _by_date(fs.build_daily_forecast(week, [], "fahrenheit", _PST))[_TODAY]
        # Hourly from 10:00 today for 30 h: coldest hour between 18:00 and 05:59 is 03:00 tomorrow (h=17) -> 33.
        hourly = _hourly_f(_MORNING, 30, lambda h: 50.0 - h if h <= 17 else 33.0 + (h - 17))
        today = _by_date(fs.build_daily_forecast(week, hourly, "fahrenheit", _PST))[_TODAY]
        assert today["temperature"] == 58.0  # the day entry wins over the hourly
        assert today["templow"] == 33.0

    def test_missing_day_in_the_evening_keeps_tonights_low_and_no_invented_high(self):
        """At 20:00 NWS starts at ``Tonight``: today keeps its low; the high is left to the observed history."""
        week = _nws_week()[1:]
        evening_hourly = _hourly_f(datetime(2026, 12, 9, 20, 0, tzinfo=_PST), 6, lambda h: 45.0 - h)
        today = _by_date(fs.build_daily_forecast(week, evening_hourly, "fahrenheit", _PST))[_TODAY]
        assert today["templow"] == 41.0
        assert "temperature" not in today

    def test_missing_day_filled_from_the_hourly_daytime_hours(self):
        week = [e for e in _nws_week() if not (e["is_daytime"] and e["datetime"].startswith("2026-12-10"))]
        hourly = _hourly_f(datetime(2026, 12, 10, 0, 0, tzinfo=_PST), 24, lambda h: 40.0 + h)  # warmest daytime 17:00
        tomorrow = _by_date(fs.build_daily_forecast(week, hourly, "fahrenheit", _PST))[_TODAY + timedelta(days=1)]
        assert tomorrow["temperature"] == 57.0
        assert tomorrow["templow"] == 41.0  # the night entry still wins

    def test_a_night_that_started_after_midnight_belongs_to_the_previous_date(self):
        """At 02:00 NWS lists ``Overnight`` (02:00-06:00): that is last night's low, not tonight's."""
        tomorrow = _TODAY + timedelta(days=1)
        entries = [
            _period(tomorrow, 2, False, 35.0),
            _period(tomorrow, 6, True, 60.0),
            _period(tomorrow, 18, False, 42.0),
        ]
        out = _by_date(fs.build_daily_forecast(entries, [], "fahrenheit", _PST))
        assert out[_TODAY] == {"datetime": "2026-12-09T00:00:00-08:00", "templow": 35.0}
        assert (out[tomorrow]["temperature"], out[tomorrow]["templow"]) == (60.0, 42.0)

    def test_hourly_entries_are_read_in_local_time(self):
        """An hourly forecast in UTC: 02:00 UTC on 10 Dec is 18:00 on 9 Dec in PST, a night hour of 9 Dec."""
        hourly = [{"datetime": "2026-12-10T02:00:00+00:00", "temperature": 39.0}]
        out = _by_date(fs.build_daily_forecast([], hourly, "fahrenheit", _PST))
        assert out[_TODAY]["templow"] == 39.0 and "temperature" not in out[_TODAY]

    def test_celsius_provider_keeps_its_unit_and_converts_the_hourly_fill_back(self):
        """Daily entries stay in the provider's unit (the snapshot converts them); the °F hourly fill is put back
        into °C."""
        week = [_period(_TODAY, 10, True, 14.0)]
        hourly = _hourly_f(datetime(2026, 12, 9, 18, 0, tzinfo=_PST), 12, lambda h: 50.0)  # 50 °F all night
        today = _by_date(fs.build_daily_forecast(week, hourly, "celsius", _PST))[_TODAY]
        assert today["temperature"] == 14.0
        assert today["templow"] == pytest.approx(10.0)

    def test_hourly_only_provider(self):
        hourly = _hourly_f(datetime(2026, 12, 9, 0, 0, tzinfo=_PST), 48, lambda h: 40.0 + (h % 24))
        out = _by_date(fs.build_daily_forecast(None, hourly, "fahrenheit", _PST))
        assert out[_TODAY]["temperature"] == 57.0  # 17:00
        assert out[_TODAY]["templow"] == 40.0  # 00:00 tomorrow

    def test_precipitation_chance_is_the_larger_of_day_and_night(self):
        week = [
            _period(_TODAY, 10, True, 58.0, precipitation_probability=20),
            _period(_TODAY, 18, False, 41.0, precipitation_probability=70),
        ]
        assert fs.build_daily_forecast(week, [], "fahrenheit", _PST)[0]["precipitation_probability"] == 70.0

    def test_entries_without_a_time_or_temperature_are_skipped(self):
        junk = ["x", {"datetime": "bad", "temperature": 1}, {"is_daytime": True}, _period(_TODAY, 10, True, None)]
        assert fs.build_daily_forecast(junk, [{"datetime": None}, "y"], "fahrenheit", _PST) == []
        odd = [_period(_TODAY, 10, True, "warm", precipitation_probability="likely")]
        assert fs.build_daily_forecast(odd, [], "fahrenheit", _PST) == []

    def test_missing_is_daytime_is_read_by_the_start_hour(self):
        entries = [
            {"datetime": "2026-12-09T09:00:00-08:00", "temperature": 55.0},
            {"datetime": "2026-12-09T19:00:00-08:00", "temperature": 38.0},
        ]
        today = fs.build_daily_forecast(entries, [], "fahrenheit", _PST)[0]
        assert (today["temperature"], today["templow"]) == (55.0, 38.0)


class TestUnexpiredDailyForecast:
    def test_drops_past_dates_and_unreadable_entries(self):
        kept = [
            {"datetime": "2026-11-21T00:00:00-08:00", "temperature": 70},
            {"datetime": "2026-12-09T00:00:00+00:00", "temperature": 60},
            {"datetime": "2026-12-10", "temperature": 61},
            {"datetime": None},
            "junk",
        ]
        assert [e["temperature"] for e in fs.unexpired_daily_forecast(kept, _TODAY)] == [60, 61]
        assert fs.unexpired_daily_forecast(None, _TODAY) == []


# ---- the coordinator -------------------------------------------------------------------------------------------------


def _service(features: int | None, twice_daily: list[dict] | None = None, daily: list[dict] | None = None):
    """A weather.get_forecasts stand-in that refuses an unsupported type as Home Assistant does
    (``homeassistant/components/weather/services.py``: ServiceValidationError ``unsupported_forecast_type``)."""
    calls: list[str] = []

    async def _call(domain, service, data, blocking=False, return_response=False):
        kind = data["type"]
        calls.append(kind)
        bit = {"daily": fs.FEATURE_FORECAST_DAILY, "twice_daily": fs.FEATURE_FORECAST_TWICE_DAILY}.get(kind, 2)
        if features is not None and not features & bit:
            raise RuntimeError(f"unsupported_forecast_type {kind}")
        return {data["entity_id"]: {"forecast": (twice_daily if kind == "twice_daily" else daily) or []}}

    return AsyncMock(side_effect=_call), calls


def _coord(features: int | None, *, twice_daily=None, daily=None, hourly=None, unit="fahrenheit", kept=None):
    mod = _mod()
    coord = object.__new__(mod.ClimateAdvisorCoordinator)
    attrs = {"temperature": 50.0, "temperature_unit": "°F" if unit == "fahrenheit" else "°C"}
    if features is not None:
        attrs["supported_features"] = features
    coord.hass = MagicMock()
    coord.hass.states.get = MagicMock(return_value=SimpleNamespace(state="sunny", attributes=attrs))
    coord.hass.services.async_call, calls = _service(features, twice_daily, daily)
    coord.config = {"weather_entity": _WEATHER, "climate_entity": "climate.t", "temp_unit": unit}
    coord.config["learning_enabled"] = False
    coord._entry_id = "Z1"
    coord._indoor_zone_title = MagicMock(return_value="House")
    coord._hourly_forecast_temps = hourly or []
    coord._daily_forecast_full = kept or []
    coord._outdoor_temp_history = []
    coord._weather_unit_checked = True
    coord._get_outdoor_temp = MagicMock(return_value=50.0)
    coord._get_indoor_temp = MagicMock(return_value=70.0)
    coord._outage_outdoor_temp = MagicMock(return_value=50.0)
    coord.learning = MagicMock()
    return coord, calls


def _run(coro_fn, now: datetime = _MORNING):
    mod = _mod()
    with patch.object(mod.dt_util, "now", return_value=now), patch.object(mod, "ir") as ir:
        result = asyncio.run(coro_fn()) if inspect.iscoroutinefunction(coro_fn) else coro_fn()
    return result, ir


class TestCoordinatorForecastSource:
    def test_nws_today_and_tomorrow_come_from_the_twice_daily_forecast(self):
        """The reported bug: before #1860 the daily request was refused and today fell back to outdoor / outdoor-15."""
        coord, calls = _coord(_NWS_FEATURES, twice_daily=_nws_week())
        snap, _ = _run(coord._get_forecast)
        assert calls == ["twice_daily"]  # one call per cycle, as before
        assert (snap.today_high, snap.today_low) == (58.0, 41.0)
        assert (snap.tomorrow_high, snap.tomorrow_low) == (61.0, 41.0)
        assert snap.low_is_estimated is False

    def test_nws_in_celsius(self):
        week = [_period(_TODAY, 10, True, 14.0), _period(_TODAY, 18, False, 5.0)]
        coord, _ = _coord(_NWS_FEATURES, twice_daily=week, unit="celsius")
        snap, _ = _run(coord._get_forecast)
        assert snap.today_high == pytest.approx(to_fahrenheit(14.0, "celsius"))
        assert snap.today_low == pytest.approx(to_fahrenheit(5.0, "celsius"))

    def test_nws_gap_filled_from_the_hourly_forecast_ends_in_the_same_fahrenheit_value(self):
        week = [_period(_TODAY, 10, True, 14.0)]
        hourly = _hourly_f(datetime(2026, 12, 9, 18, 0, tzinfo=_PST), 12, lambda h: 41.0)  # °F, as kept
        coord, _ = _coord(_NWS_FEATURES, twice_daily=week, hourly=hourly, unit="celsius")
        snap, _ = _run(coord._get_forecast)
        assert snap.today_low == pytest.approx(41.0)

    def test_a_daily_provider_is_asked_for_daily_as_before(self):
        daily = [{"datetime": "2026-12-09T00:00:00+00:00", "temperature": 66.0, "templow": 47.0}]
        coord, calls = _coord(fs.FEATURE_FORECAST_DAILY | fs.FEATURE_FORECAST_HOURLY, daily=daily)
        data, _ = _run(coord._get_forecast_data)
        assert calls == ["daily"] and data == daily

    def test_an_entity_that_does_not_report_its_features_is_asked_for_daily(self):
        daily = [{"datetime": "2026-12-09", "temperature": 66.0, "templow": 47.0}]
        coord, calls = _coord(None, daily=daily)
        data, _ = _run(coord._get_forecast_data)
        assert calls == ["daily"] and data == daily

    def test_an_hourly_only_provider_uses_the_kept_hourly_forecast_without_another_call(self):
        hourly = _hourly_f(datetime(2026, 12, 9, 6, 0, tzinfo=_PST), 24, lambda h: 40.0 + h)
        coord, calls = _coord(fs.FEATURE_FORECAST_HOURLY, hourly=hourly)
        data, _ = _run(coord._get_forecast_data)
        assert calls == []
        assert (data[0]["temperature"], data[0]["templow"]) == (51.0, 52.0)

    def test_a_failed_twice_daily_call_keeps_the_last_forecast(self):
        kept = [{"datetime": "2026-12-09T00:00:00-08:00", "temperature": 59.0, "templow": 40.0}]
        coord, _ = _coord(_NWS_FEATURES, twice_daily=[], kept=kept)
        snap, _ = _run(coord._get_forecast)
        assert (snap.today_high, snap.today_low) == (59.0, 40.0)

    def test_no_forecast_at_all_raises_the_repairs_notice_once_and_clears_it_when_one_returns(self, caplog):
        coord, calls = _coord(0)
        with caplog.at_level(logging.INFO):
            data, ir = _run(coord._get_forecast_data)
            _run(coord._get_forecast_data)
        assert data == [] and calls == []
        ir.async_create_issue.assert_called_once()
        args, kwargs = ir.async_create_issue.call_args
        assert args[2] == "weather_no_forecast_Z1" and kwargs["translation_key"] == "weather_no_forecast"
        assert kwargs["translation_placeholders"] == {"zone": "House", "entity_id": _WEATHER}
        # Issue #1864: the notice has a fix step (choose another weather service) aimed at this zone
        assert kwargs["is_fixable"] is True and kwargs["data"] == {"entry_id": "Z1"}
        assert len([r for r in caplog.records if "offers no forecast" in r.message]) == 1
        coord.hass.states.get.return_value.attributes["supported_features"] = _NWS_FEATURES
        _, ir = _run(coord._get_forecast_data)
        ir.async_delete_issue.assert_called_once_with(coord.hass, "climate_advisor", "weather_no_forecast_Z1")

    def test_an_entity_without_hourly_is_not_asked_for_it_nor_announced_as_an_outage(self, caplog):
        """The mirror of the daily choice: Home Assistant always refuses it, so it is not an outage."""
        coord, calls = _coord(fs.FEATURE_FORECAST_DAILY)
        with caplog.at_level(logging.DEBUG):
            data, _ = _run(coord._get_hourly_forecast_data)
        assert data == [] and calls == []
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        coord, calls = _coord(_NWS_FEATURES)
        _run(coord._get_hourly_forecast_data)
        assert calls == ["hourly"]

    def test_the_forecast_type_is_logged_once_per_entity(self, caplog):
        coord, _ = _coord(_NWS_FEATURES, twice_daily=_nws_week())
        with caplog.at_level(logging.INFO):
            for _ in range(3):
                _run(coord._get_forecast_data)
        lines = [r for r in caplog.records if r.message.startswith("Daily forecast source:")]
        assert len(lines) == 1 and lines[0].levelno == logging.INFO
        assert "type=twice_daily" in lines[0].message and _WEATHER in lines[0].message


class TestKeptDailyForecastNeverStale:
    _STALE = [{"datetime": f"2026-11-{d}T00:00:00-08:00", "temperature": 80.0, "templow": 60.0} for d in range(21, 27)]

    def test_on_use_a_weeks_old_kept_forecast_is_dropped(self, caplog):
        """The reported log: 21-26 November still in use on 9 December."""
        coord, _ = _coord(fs.FEATURE_FORECAST_DAILY, daily=[], kept=list(self._STALE))
        with caplog.at_level(logging.WARNING):
            snap, _ = _run(coord._get_forecast)
        assert coord._daily_forecast_full == []
        assert not [r for r in caplog.records if "no entry for today" in r.message]
        assert snap.today_high == 50.0  # no forecast for today: the live reading, as for any missing day

    def test_on_use_today_and_later_are_kept(self):
        today = {"datetime": "2026-12-09T00:00:00-08:00", "temperature": 59.0, "templow": 40.0}
        coord, _ = _coord(fs.FEATURE_FORECAST_DAILY, daily=[], kept=[*self._STALE, today])
        snap, _ = _run(coord._get_forecast)
        assert coord._daily_forecast_full == [today]
        assert snap.today_high == 59.0

    def test_the_outage_snapshot_drops_past_days(self):
        today = {"datetime": "2026-12-09T00:00:00-08:00", "temperature": 59.0, "templow": 40.0}
        coord, _ = _coord(fs.FEATURE_FORECAST_DAILY, kept=[*self._STALE, today])
        snap, _ = _run(coord._kept_forecast_snapshot)
        assert coord._daily_forecast_full == [today]
        assert snap.from_kept_forecast is True and snap.today_high == 59.0

    def test_the_outage_snapshot_with_only_past_days_is_none(self):
        coord, _ = _coord(fs.FEATURE_FORECAST_DAILY, kept=list(self._STALE))
        snap, _ = _run(coord._kept_forecast_snapshot)
        assert snap is None and coord._daily_forecast_full == []


class TestMissingDayWarnedOnce:
    def test_a_missing_today_is_a_warning_once_then_debug(self, caplog):
        mod = _mod()
        coord, _ = _coord(fs.FEATURE_FORECAST_DAILY)
        coord._build_forecast_snapshot = types.MethodType(mod.ClimateAdvisorCoordinator._build_forecast_snapshot, coord)
        later = [{"datetime": "2026-12-11T00:00:00-08:00", "temperature": 59.0, "templow": 40.0}]
        with caplog.at_level(logging.DEBUG, logger="custom_components.climate_advisor.coordinator"):
            for _ in range(3):
                _run(lambda: coord._build_forecast_snapshot(later, 50.0, {}, from_kept_forecast=False))
        today = [r for r in caplog.records if "no entry for today" in r.message]
        assert [r.levelno for r in today] == [logging.WARNING, logging.DEBUG, logging.DEBUG]
        # A new day is a new gap: warned again.
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="custom_components.climate_advisor.coordinator"):
            _run(
                lambda: coord._build_forecast_snapshot(later, 50.0, {}, from_kept_forecast=False),
                now=_MORNING + timedelta(days=1),
            )
        tomorrow = [r for r in caplog.records if "no entry for today" in r.message]
        assert [r.levelno for r in tomorrow] == [logging.WARNING]


# ---- setup and options -----------------------------------------------------------------------------------------------


def _weather_state(features: int) -> SimpleNamespace:
    return SimpleNamespace(state="sunny", attributes={"supported_features": features})


class TestSetupWarning:
    USER_INPUT = {
        "weather_entity": _WEATHER,
        "climate_entity": "climate.living_room",
        "notify_service": "notify.notify",
    }

    def _flow(self, features: int):
        from tests.test_config_flow import _make_config_flow

        flow = _make_config_flow()
        flow.hass.states.get = MagicMock(return_value=_weather_state(features))
        flow.async_step_unit = AsyncMock(return_value={"type": "form", "step_id": "unit"})
        return flow

    def test_no_forecast_warns_once_and_the_identical_resubmit_continues(self):
        flow = self._flow(0)
        first = asyncio.run(flow.async_step_user(dict(self.USER_INPUT)))
        assert first["type"] == "form" and first["errors"] == {"weather_entity": "weather_no_forecast_warning"}
        second = asyncio.run(flow.async_step_user(dict(self.USER_INPUT)))
        assert second["step_id"] == "unit"
        assert flow._data["weather_entity"] == _WEATHER

    @pytest.mark.parametrize("features", [_NWS_FEATURES, fs.FEATURE_FORECAST_DAILY, fs.FEATURE_FORECAST_HOURLY])
    def test_any_forecast_type_is_accepted_without_a_warning(self, features):
        flow = self._flow(features)
        assert asyncio.run(flow.async_step_user(dict(self.USER_INPUT)))["step_id"] == "unit"

    def test_options_core_warns_once_then_saves(self):
        from tests.test_config_flow import _make_options_flow

        data = {"weather_entity": "weather.old", "climate_entity": "climate.x", "notify_service": "notify.notify"}
        flow, captured = _make_options_flow(data)
        flow.config_entry.title = "House"
        flow.config_entry.unique_id = "climate.x"
        flow.config_entry.entry_id = "z1"
        flow.hass.config_entries.async_entries.return_value = []
        flow.hass.states.get = MagicMock(return_value=_weather_state(0))
        submit = {
            "zone_name": "House",
            "weather_entity": _WEATHER,
            "climate_entity": "climate.x",
            "temp_unit": "fahrenheit",
            "notify_service": "notify.notify",
        }
        first = asyncio.run(flow.async_step_core(dict(submit)))
        assert first["errors"] == {"weather_entity": "weather_no_forecast_warning"}
        assert "data" not in captured
        asyncio.run(flow.async_step_core(dict(submit)))
        assert captured["data"]["weather_entity"] == _WEATHER


def test_removing_a_zone_removes_its_no_forecast_notice():
    from custom_components.climate_advisor import async_remove_entry

    removed = SimpleNamespace(entry_id="gone", data={})
    hass = MagicMock()
    hass.data = {}
    hass.config_entries.async_entries.return_value = [removed]
    hass.async_add_executor_job = AsyncMock()
    with (
        patch("custom_components.climate_advisor.ir.async_get", return_value=MagicMock()),
        patch("custom_components.climate_advisor.ir.async_delete_issue") as delete,
        patch("custom_components.climate_advisor.preferred_ai_task_entity", return_value=None),
    ):
        asyncio.run(async_remove_entry(hass, removed))
    assert any(c.args[2] == "weather_no_forecast_gone" for c in delete.call_args_list)
