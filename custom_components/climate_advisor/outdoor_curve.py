"""The outdoor temperature ahead, hour by hour, made from the weather forecast (pure).

Occupant view: the outdoor line of the Status chart and the briefing, and the hours every forecast of the house is made
with. A provider without an hourly forecast still gives a line: a smooth day between today's high and low.

``forecast_source`` reads what the provider offers; here its hours become a curve. The hours made up for days beyond the
hourly forecast are for the chart only (``_build_extended_hourly_forecast``).
"""

from __future__ import annotations

import logging
import math
import statistics
from datetime import date, datetime, time, timedelta
from typing import Any, Final

from homeassistant.util import dt as dt_util

from .forecast_source import parse_hourly as _parse_forecast_entries
from .temperature import to_fahrenheit

_LOGGER = logging.getLogger(__name__)


def _cosine_outdoor_curve(high: float, low: float) -> list[dict]:
    """Sinusoidal outdoor temperature model (peak 3 PM, trough 3 AM).

    This is the original prediction model, now used as a fallback when
    hourly forecast data is not available from the weather integration.
    """
    mid = (high + low) / 2.0
    amp = (high - low) / 2.0
    return [
        {
            "hour": h,
            "temp": round(mid + amp * math.cos(2 * math.pi * (h - 15) / 24), 1),
        }
        for h in range(24)
    ]


def _build_outdoor_curve(
    high: float,
    low: float,
    hourly_forecast: list[dict] | None,
) -> list[dict]:
    """Build 24 hourly outdoor temperature predictions.

    Uses actual hourly forecast data for the *shape* of the curve (when
    peaks and troughs occur), then normalises the result so the range
    spans the daily forecast ``high`` / ``low``.  Falls back to the
    sinusoidal model when no usable hourly data is available.
    """
    if not hourly_forecast:
        return _cosine_outdoor_curve(high, low)

    # Parse hourly entries into an integer-hour lookup (today only).
    # Use dt_util for timezone-aware "today" so UTC datetimes are
    # compared against the correct local date.
    today = dt_util.now().date()
    known: dict[int, float] = {}
    for entry in hourly_forecast:
        dt_str = entry.get("datetime") or entry.get("time")
        temp = entry.get("temperature") if entry.get("temperature") is not None else entry.get("temp")
        if dt_str is None or temp is None:
            continue
        try:
            dt_obj = datetime.fromisoformat(dt_str)
            # Convert to local time before extracting the date so that
            # UTC timestamps map to the correct calendar day.
            local_dt = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
            if local_dt.date() != today:
                continue
            known[local_dt.hour] = float(temp)
        except ValueError, TypeError:
            continue

    if not known:
        return _cosine_outdoor_curve(high, low)

    # Fill all 24 hours: known values, linear interpolation for gaps,
    # cosine fallback at the edges.
    cosine = {p["hour"]: p["temp"] for p in _cosine_outdoor_curve(high, low)}
    known_hours = sorted(known)
    raw: list[float] = []

    for h in range(24):
        if h in known:
            raw.append(known[h])
        else:
            before = [k for k in known_hours if k < h]
            after = [k for k in known_hours if k > h]
            if before and after:
                h0, h1 = before[-1], after[0]
                frac = (h - h0) / (h1 - h0)
                raw.append(known[h0] + frac * (known[h1] - known[h0]))
            else:
                raw.append(cosine[h])

    # Normalise so the curve spans the daily high/low.  The hourly
    # forecast often has a narrower range than the daily summary; this
    # keeps the shape realistic while honouring the reported extremes.
    raw_min = min(raw)
    raw_max = max(raw)
    if raw_max - raw_min > 0.1:
        scale = (high - low) / (raw_max - raw_min)
        result = [{"hour": h, "temp": round(low + (t - raw_min) * scale, 1)} for h, t in enumerate(raw)]
    else:
        # Flat or near-flat hourly data — fall back to cosine
        result = _cosine_outdoor_curve(high, low)

    return result


def _synthesize_hourly_day(high: float, low: float, day_date: date, hours: range | None = None) -> list[dict]:
    """Build synthetic hourly forecast entries for a specific calendar date.

    Uses the sinusoidal cosine outdoor-temperature model (peak 3 PM, trough 3 AM)
    to shape the day, scaled to the given ``high``/``low``. Extracted from the
    former inline cosine-fallback block in ``_build_predicted_indoor_future()``
    (Issue #906) so it can be reused both for that fallback (today/tomorrow) and
    for chart forecast extension beyond met.no's 48-hour hourly horizon
    (arbitrary future ``day_date``, potentially many days out).

    Each hourly timestamp is built via
    ``dt_util.as_local(datetime.combine(day_date, time(hour=h)).replace(tzinfo=None))``
    — the same DST-safe pattern already used elsewhere in this file for
    constructing a datetime on an arbitrary future date (see
    ``compute_pre_cool_trigger_time()``). This re-derives the correct UTC offset
    per date from the timezone database, so a synthetic day that falls on the far
    side of a DST transition from "now" does not silently drift by an hour —
    unlike timedelta arithmetic on an already-localized datetime, which reuses
    the offset computed for a different date.

    ``hours``, when given, restricts synthesis to that subset of hours (e.g.
    ``range(11, 24)`` to fill only the remainder of a partially-real day at the
    48h-horizon seam — Issue #906 verification round, Fix 2). Defaults to all
    24 hours of ``day_date``.

    Returns list of {"datetime": ISO_str, "temperature": float} for the
    requested hours of ``day_date``.
    """
    cosine = _cosine_outdoor_curve(high, low)
    wanted_hours = set(hours) if hours is not None else None
    result = []
    for entry in cosine:
        h = entry["hour"]
        if wanted_hours is not None and h not in wanted_hours:
            continue
        hour_dt = dt_util.as_local(datetime.combine(day_date, time(hour=h)).replace(tzinfo=None))
        result.append(
            {
                "datetime": hour_dt.isoformat(),
                "temperature": entry["temp"],
            }
        )
    return result


_DAILY_FORECAST_MIN_SPACING_HOURS: Final = 20


def _build_extended_hourly_forecast(
    hourly_forecast: list[dict] | None,
    daily_forecast: list[dict] | None,
    now: datetime,
    unit: str,
) -> list[dict]:
    """Extend a real hourly forecast with synthetic days derived from the daily forecast.

    Chart-only helper (Issue #906) — the weather integration's hourly forecast
    (met.no: 48h) is far shorter than its daily forecast (met.no: 6 days), which
    left the chart's Target Band/Predicted Indoor/Forecast Outdoor/activity bars
    stuck at ~2 days regardless of the selected chart range. This function builds
    a longer list for chart rendering only — callers must NOT assign the result
    back onto ``self.weather.hourly`` or the automation engine's copy;
    real HVAC control must never see low-confidence multi-day extrapolation.

    For each day covered by ``daily_forecast`` beyond the last local calendar
    date covered by ``hourly_forecast``, synthesizes 24 hourly entries via
    ``_synthesize_hourly_day()`` from that day's forecast high/low, tagged
    ``"synthetic": True`` (an additive key — existing parsers only read
    ``"datetime"``/``"temperature"`` so this is safe to add).

    Timezone handling (see Issue #190 — do not swap these two conventions):
    - ``hourly_forecast`` entries are genuine specific-moment timestamps, so
      their calendar date is found via ``dt_util.as_local(dt).date()``,
      matching ``_compute_day_hvac_modes()``'s existing convention.
    - ``daily_forecast`` entries are day-labels whose UTC-midnight timestamp
      encodes the provider's intended calendar day in the date component
      itself. Their date is read via the raw ``.date()`` on the parsed
      datetime — explicitly NOT ``dt_util.as_local()`` — exactly as
      ``WeatherLive`` already does. Converting via ``as_local()`` here
      would shift the date backward a day in negative-UTC-offset zones and
      silently reintroduce Issue #190.

    Fails safe (returns ``hourly_forecast`` unchanged) when ``daily_forecast``
    doesn't look day-spaced — e.g. the deprecated ``forecast`` attribute
    fallback, which isn't guaranteed to be day-spaced.

    Partial-day seam fill (Issue #906 verification round, Fix 2): met.no's 48h
    hourly window ends mid-day, not at a day boundary, so the LAST calendar day
    covered by real hourly data is usually only partially covered. When
    ``daily_forecast`` has a raw-date-matched entry for that same date, the
    hours strictly after the last real hourly timestamp are filled with
    synthetic entries too (tagged ``"synthetic": True``), closing the seam
    before full synthetic days begin. If no daily-forecast entry exists for
    that exact date, the boundary is left as-is — there's no high/low to
    extrapolate a partial fill from.

    Entries with an unparseable or missing ``datetime``/``time`` field (Issue
    #906 verification round, Fix 1) are dropped from the merge entirely rather
    than given a sentinel timestamp — a sentinel is not safely comparable
    against the aware datetimes produced elsewhere in this merge.

    Does not mutate either input list.
    """
    raw_real_entries = list(hourly_forecast) if hourly_forecast else []

    # Fix 1(a): drop real entries whose datetime can't be parsed, instead of
    # letting them reach the sort key with a sentinel value later. Mirrors
    # _parse_forecast_entries()'s existing skip-on-failure behavior.
    real_entries: list[dict] = []
    for entry in raw_real_entries:
        dt_str = entry.get("datetime") or entry.get("time")
        if not dt_str:
            continue
        try:
            datetime.fromisoformat(dt_str)
        except ValueError, TypeError:
            continue
        real_entries.append(entry)

    if not daily_forecast:
        return real_entries

    # Parse daily entries as (raw_datetime, entry) pairs — raw date, no as_local().
    daily_parsed: list[tuple[datetime, dict]] = []
    for entry in daily_forecast:
        dt_str = entry.get("datetime")
        if not dt_str:
            continue
        try:
            dt_obj = datetime.fromisoformat(dt_str)
        except ValueError, TypeError:
            continue
        daily_parsed.append((dt_obj, entry))

    if len(daily_parsed) < 2:
        _LOGGER.debug(
            "Daily forecast has too few entries (%d) to establish day-spacing — skipping chart extension",
            len(daily_parsed),
        )
        return real_entries

    daily_parsed.sort(key=lambda pair: pair[0])
    gaps_hours = [(b[0] - a[0]).total_seconds() / 3600.0 for a, b in zip(daily_parsed, daily_parsed[1:], strict=False)]
    median_gap = statistics.median(gaps_hours)
    if median_gap < _DAILY_FORECAST_MIN_SPACING_HOURS:
        _LOGGER.debug(
            "Daily forecast spacing too tight for day-shaped data (median gap %.1fh) — skipping chart extension",
            median_gap,
        )
        return real_entries

    # Last LOCAL calendar date (and instant) covered by real hourly data.
    last_real_local_date: date | None = None
    last_real_local_dt: datetime | None = None
    for dt_obj, _temp in _parse_forecast_entries(hourly_forecast):
        local_dt = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
        local_date = local_dt.date()
        if last_real_local_date is None or local_date > last_real_local_date:
            last_real_local_date = local_date
            last_real_local_dt = local_dt
        elif local_date == last_real_local_date and (last_real_local_dt is None or local_dt > last_real_local_dt):
            last_real_local_dt = local_dt

    if last_real_local_date is None:
        # No real hourly data at all — anchor to "now"'s local date so we extend
        # from today forward rather than synthesizing already-past daily-forecast days.
        now_local = dt_util.as_local(now) if now.tzinfo else now
        last_real_local_date = now_local.date() - timedelta(days=1)

    def _daily_high_low(entry: dict) -> tuple[float, float] | None:
        high_raw = entry.get("temperature", entry.get("tempHigh"))
        low_raw = entry.get("templow", entry.get("tempLow"))
        if high_raw is None or low_raw is None:
            return None
        return to_fahrenheit(high_raw, unit), to_fahrenheit(low_raw, unit)

    synthetic_entries: list[dict] = []
    synthetic_days = 0

    # Fix 2: partial-day fill for the boundary day itself, if the daily
    # forecast has a raw-date match for it — closes the real ~14h hole that
    # would otherwise sit between the last real hourly entry and the first
    # full synthetic day.
    if last_real_local_dt is not None:
        for dt_obj, entry in daily_parsed:
            if dt_obj.date() != last_real_local_date:
                continue
            hl = _daily_high_low(entry)
            if hl is None:
                _LOGGER.debug(
                    "_build_extended_hourly_forecast: skipping partial-day fill for %s — missing high/low",
                    last_real_local_date,
                )
                break
            remaining_hours = range(last_real_local_dt.hour + 1, 24)
            if remaining_hours:
                high_f, low_f = hl
                partial_entries = _synthesize_hourly_day(high_f, low_f, last_real_local_date, hours=remaining_hours)
                for day_entry in partial_entries:
                    day_entry["synthetic"] = True
                synthetic_entries.extend(partial_entries)
            break

    for dt_obj, entry in daily_parsed:
        # Raw date — API date intent, no tz conversion (Issue #190 convention).
        entry_date = dt_obj.date()
        if last_real_local_date is not None and entry_date <= last_real_local_date:
            continue

        hl = _daily_high_low(entry)
        if hl is None:
            _LOGGER.debug(
                "_build_extended_hourly_forecast: skipping %s — missing high/low",
                entry_date,
            )
            continue

        high_f, low_f = hl
        day_entries = _synthesize_hourly_day(high_f, low_f, entry_date)
        for day_entry in day_entries:
            day_entry["synthetic"] = True
        synthetic_entries.extend(day_entries)
        synthetic_days += 1

    if not synthetic_entries:
        return real_entries

    combined = real_entries + synthetic_entries

    def _sort_key(entry: dict) -> datetime:
        # Fix 1(b): normalize every remaining entry's sort key to a mutually
        # comparable AWARE local datetime — real entries may be naive or aware
        # depending on the weather integration, synthetic entries are always
        # aware (via dt_util.as_local() in _synthesize_hourly_day()). Mixing
        # naive and aware datetimes in a sort key raises TypeError; both
        # naive and aware inputs are normalized via dt_util.as_local() here
        # (HA's own convention: a naive datetime is treated as already being
        # in local time), which is idempotent for already-aware input. This
        # only affects the transient sort key, not the stored "datetime"
        # string values in the returned entries.
        dt_str: Any = entry.get("datetime") or entry.get("time")
        dt_obj = datetime.fromisoformat(dt_str)
        return dt_util.as_local(dt_obj)

    combined.sort(key=_sort_key)

    _LOGGER.info(
        "Chart forecast extended: %d real hourly entries + %d synthetic entries from daily forecast "
        "(hourly horizon: %s)",
        len(real_entries),
        len(synthetic_entries),
        last_real_local_date.isoformat() if last_real_local_date else "none",
    )

    return combined


def _build_future_forecast_outdoor(
    hourly_forecast: list[dict] | None,
    classification: Any | None = None,
) -> list[dict]:
    """Extract future hourly outdoor temps from the weather forecast.

    Returns all entries at or after now as {"ts": ISO_string, "temp": float}.
    Covers all available forecast days (2-10+), not just today.
    Unlike _build_outdoor_curve, values are NOT normalised to daily high/low —
    the raw forecast temperatures are used directly.

    If hourly_forecast is empty or yields no future entries and classification
    is provided, falls back to a cosine curve using today's high/low so the
    chart future region is never blank on daily-only weather integrations.
    """
    now = dt_util.now()
    result: list[dict[str, Any]] = []
    for dt_obj, temp in _parse_forecast_entries(hourly_forecast):
        local_dt = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
        if local_dt < now:
            continue
        result.append({"ts": local_dt.isoformat(), "temp": round(temp, 1)})
    if not result and classification is not None:
        # Hourly forecast unavailable — build cosine curve for display
        cosine = _cosine_outdoor_curve(classification.today_high, classification.today_low)
        for entry in cosine:
            h = entry["hour"]
            future_dt = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=h)
            if future_dt < now:
                future_dt += timedelta(days=1)
            result.append({"ts": future_dt.isoformat(), "temp": round(float(entry["temp"]), 1)})
    result.sort(key=lambda x: x["ts"])
    return result
