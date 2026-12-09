"""Which forecast a weather entity offers, and a daily forecast built from the others (Issue #1860).

Occupant view: a weather service that has no daily forecast (the National Weather Service gives only a twice-daily
and an hourly one) still gives Climate Advisor a high and a low for today and the days ahead, so the day type,
pre-cooling, pre-heating and window advice are planned from a real forecast.

Pure functions, no Home Assistant calls: the coordinator fetches, this module decides and converts.

Conventions (spec: ``docs/forecast-pipeline-spec.md`` "Forecast type"):

- The built daily entries have the shape of a provider's daily entry: ``datetime`` (local midnight of the date),
  ``temperature`` (the high) and ``templow`` (the low), in the provider's unit like every daily entry; the snapshot
  converts them to °F later (``_build_forecast_snapshot``).
- A twice-daily entry's date is the raw date of its ``datetime`` (no time-zone conversion, the #190 rule every daily
  entry follows). A day entry gives that date's high. A night entry gives the low of the date whose evening it starts
  on: the night that starts on the evening of 9 December is 9 December's low (as the National Weather Service pairs
  "Wednesday" with "Wednesday Night"). A night entry that starts before noon (an "Overnight" period shown after
  midnight) belongs to the previous date.
- Where a date has no high or no low, the hourly forecast fills it: the high is the warmest hour from 06:00 to
  17:59 local on that date, the low the coldest hour from 18:00 that evening to 05:59 the next morning (the same day
  and night the twice-daily periods cover). The hourly forecast is in °F (normalised where it is fetched, Issue
  #1015), so those values are converted back to the provider's unit.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any, Final

from .temperature import from_fahrenheit

FORECAST_DAILY: Final = "daily"
FORECAST_TWICE_DAILY: Final = "twice_daily"
FORECAST_HOURLY: Final = "hourly"

# Home Assistant's ``WeatherEntityFeature`` bits (homeassistant/components/weather/const.py). Kept as plain numbers so
# the pure module needs no Home Assistant import; ``tests_ha/test_nws_forecast_1860.py`` checks they match HA's.
FEATURE_FORECAST_DAILY: Final = 1
FEATURE_FORECAST_HOURLY: Final = 2
FEATURE_FORECAST_TWICE_DAILY: Final = 4

_DAY_START_HOUR: Final = 6
_NIGHT_START_HOUR: Final = 18
_NOON: Final = 12


def supported_forecast_types(attrs: Mapping[str, Any] | None) -> frozenset[str] | None:
    """The forecast types a weather entity's state says it supports, or None when it does not say.

    None (no ``supported_features`` attribute, or one that is not a number) means unknown: the caller keeps the
    behaviour from before #1860 (ask for the daily forecast).
    """
    if not attrs:
        return None
    raw = attrs.get("supported_features")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    types = set()
    if raw & FEATURE_FORECAST_DAILY:
        types.add(FORECAST_DAILY)
    if raw & FEATURE_FORECAST_TWICE_DAILY:
        types.add(FORECAST_TWICE_DAILY)
    if raw & FEATURE_FORECAST_HOURLY:
        types.add(FORECAST_HOURLY)
    return frozenset(types)


def daily_forecast_type(supported: frozenset[str] | None) -> str | None:
    """Where the daily high and low come from: daily first, then twice-daily, then hourly; None when none is offered.

    Unknown support (``supported`` None) answers daily, as before #1860.
    """
    if supported is None:
        return FORECAST_DAILY
    for kind in (FORECAST_DAILY, FORECAST_TWICE_DAILY, FORECAST_HOURLY):
        if kind in supported:
            return kind
    return None


def offers_any_forecast(attrs: Mapping[str, Any] | None) -> bool:
    """False only when the entity says it supports none of daily, twice-daily or hourly (unknown counts as True)."""
    return daily_forecast_type(supported_forecast_types(attrs)) is not None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except ValueError, TypeError:
        return None


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _is_daytime(entry: Mapping[str, Any], when: datetime) -> bool:
    flag = entry.get("is_daytime")
    if isinstance(flag, bool):
        return flag
    # ``is_daytime`` is mandatory for a twice-daily forecast in Home Assistant; a provider that leaves it out is
    # read by the start hour, as the periods themselves are drawn (06:00-18:00 day).
    return _DAY_START_HOUR <= when.hour < _NIGHT_START_HOUR


def _twice_daily_by_date(entries: Iterable[Any]) -> tuple[dict[date, dict], dict[date, dict]]:
    """``(day entries, night entries)`` keyed by the date each belongs to (the first entry for a date wins)."""
    days: dict[date, dict] = {}
    nights: dict[date, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        when = _parse(entry.get("datetime"))
        if when is None:
            continue
        if _is_daytime(entry, when):
            days.setdefault(when.date(), entry)
        else:
            night_date = when.date() - timedelta(days=1) if when.hour < _NOON else when.date()
            nights.setdefault(night_date, entry)
    return days, nights


def _hourly_by_date(hourly_f: Iterable[Any], tz: tzinfo) -> tuple[dict[date, float], dict[date, float]]:
    """``(warmest daytime hour, coldest night hour)`` per date from the hourly forecast, in °F."""
    highs: dict[date, float] = {}
    lows: dict[date, float] = {}
    for entry in hourly_f:
        if not isinstance(entry, dict):
            continue
        when = _parse(entry.get("datetime") or entry.get("time"))
        temp = _number(entry.get("temperature") if entry.get("temperature") is not None else entry.get("temp"))
        if when is None or temp is None:
            continue
        local = when.astimezone(tz) if when.tzinfo is not None else when
        if _DAY_START_HOUR <= local.hour < _NIGHT_START_HOUR:
            d = local.date()
            highs[d] = max(highs.get(d, temp), temp)
        else:
            d = local.date() if local.hour >= _NIGHT_START_HOUR else local.date() - timedelta(days=1)
            lows[d] = min(lows.get(d, temp), temp)
    return highs, lows


def build_daily_forecast(
    twice_daily: Iterable[Any] | None,
    hourly_f: Iterable[Any] | None,
    unit: str,
    tz: tzinfo,
) -> list[dict]:
    """Daily-shaped entries (one per date, oldest first) from a twice-daily forecast and the °F hourly forecast.

    ``twice_daily`` is the provider's twice-daily response (provider unit), empty for an hourly-only provider.
    ``hourly_f`` is the hourly forecast already normalised to °F. ``unit`` is the configured (provider) unit; ``tz``
    the local time zone. A date with neither a high nor a low is left out. Neither input is changed.
    """
    days, nights = _twice_daily_by_date(twice_daily or [])
    hourly_highs, hourly_lows = _hourly_by_date(hourly_f or [], tz)
    out: list[dict] = []
    for d in sorted(set(days) | set(nights) | set(hourly_highs) | set(hourly_lows)):
        day = days.get(d)
        night = nights.get(d)
        high = _number(day.get("temperature")) if day else None
        low = _number(night.get("temperature")) if night else None
        if high is None and d in hourly_highs:
            high = from_fahrenheit(hourly_highs[d], unit)
        if low is None and d in hourly_lows:
            low = from_fahrenheit(hourly_lows[d], unit)
        if high is None and low is None:
            continue
        entry: dict[str, Any] = {"datetime": datetime.combine(d, time(0), tzinfo=tz).isoformat()}
        if high is not None:
            entry["temperature"] = high
        if low is not None:
            entry["templow"] = low
        condition = next((p.get("condition") for p in (day, night) if p and p.get("condition")), None)
        if condition is not None:
            entry["condition"] = condition
        chances = [c for c in (_number(p.get("precipitation_probability")) for p in (day, night) if p) if c is not None]
        if chances:
            entry["precipitation_probability"] = max(chances)
        out.append(entry)
    return out


def daily_entry_date(entry: Any) -> date | None:
    """The raw calendar date of a daily forecast entry, as ``_build_forecast_snapshot()`` matches it (#190, #1337).

    The one reading of a daily entry's date: the snapshot's matching, the kept-forecast checks and the pruning below
    all use it."""
    if not isinstance(entry, dict):
        return None
    when = _parse(entry.get("datetime"))
    return when.date() if when is not None else None


def unexpired_daily_forecast(daily_forecast: Iterable[Any] | None, today: date) -> list[dict]:
    """The entries of a kept daily forecast for today or later (Issue #1860; the daily mirror of
    ``coordinator._unexpired_hourly_forecast``).

    Entries without a readable date are dropped, as the hourly pruning drops entries without a readable time.
    """
    kept: list[dict] = []
    for entry in daily_forecast or []:
        d = daily_entry_date(entry)
        if d is not None and d >= today:
            kept.append(entry)
    return kept
