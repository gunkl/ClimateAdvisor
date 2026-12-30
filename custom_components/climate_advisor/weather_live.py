"""The weather forecast in the running zone: what the weather service says about today, tomorrow and the days ahead.

Occupant view: the day type, pre-heating, pre-cooling and the window advice are planned from this forecast. When the
weather service is down, the last good forecast is used for as long as it covers the hours ahead (Issue #1337), also
after a restart.

This part fetches the daily and the hourly forecast, keeps the last good one, builds the snapshot a day is classified
from and records each hourly forecast in the archive (Issue #1230 R0). The planning cycle, the briefing and the end of
the day decide when to fetch. The pure half: ``forecast_source``. The current outdoor reading (a sensor, or this
forecast) is the coordinator's.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from . import forecast_source
from .classifier import ForecastSnapshot
from .const import (
    CONF_WEATHER_BIAS,
    DOMAIN,
    ISSUE_WEATHER_NO_FORECAST,
    MAX_WEATHER_BIAS_APPLY_F,
    MIN_WEATHER_BIAS_APPLY_F,
    is_unavailable_state,
)
from .forecast_archive import ForecastArchive
from .temperature import to_fahrenheit, unit_key_from_attr
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

# Issue #1015: a provider low/high this far (°F) from the observed outdoor extreme is
# logged as a WARNING when the observed extreme overrides it (likely a bad sample or a
# unit mismatch). Observability only — never changes the returned values.
OBSERVED_EXTREME_DELTA_F: Final = 20.0


class WeatherHost(ZoneHost):
    """What only this part asks of its zone: the outdoor readings a forecast is compared with."""

    def outdoor_now(self, weather_attrs: Mapping[str, Any]) -> float | None:
        """The outdoor temperature now from the configured source; always a number while the weather service is up."""
        return self._c.readings.outdoor_temp(cast(dict, weather_attrs))

    def outage_outdoor_temp(self) -> float | None:
        """The outdoor temperature while the weather service is down, None when there is no real reading."""
        return self._c.readings.outage_outdoor_temp()

    @property
    def outdoor_history(self) -> list[tuple[str, float]]:
        """Today's outdoor readings."""
        return self._c._outdoor_temp_history

    def extended_hourly(
        self, hourly: list[dict] | None, daily: list[dict] | None, now: datetime, unit: str
    ) -> list[dict]:
        """``hourly`` plus the hours the chart builds from the daily highs and lows."""
        from .coordinator import _build_extended_hourly_forecast

        return _build_extended_hourly_forecast(hourly, daily, now, unit)


class WeatherLive(ZonePart):
    """One zone's weather forecast: fetching, the last good forecast, the day's snapshot and the archive."""

    host: WeatherHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = WeatherHost(coordinator)
        # None until ``open_files``: a zone built without its files (tests, tools) records nothing
        self.archive: ForecastArchive | None = None
        self.hourly: list[dict] = []  # the last good hourly forecast, in °F (Issue #1015)
        # Full multi-day daily forecast (Issue #906), in the provider's unit: the snapshot, the later days' plans and
        # the chart's forecast extension (``_build_extended_hourly_forecast``) read it.
        self.daily: list[dict] = []
        # Issue #874: the hourly forecast is known to be unavailable. Not persisted, so it resets on a restart.
        self._hourly_down = False
        self._outage_state = "live"  # what covers the hourly forecast: "live" | "cached" | "exhausted" (#1337)
        # Issue #1015: one-shot weather-provider unit check state (see ``async_snapshot``)
        self._unit_checked = False
        self.unit_info: dict[str, Any] | None = None
        # Issue #1015: (kind, observed_ts) pairs already warned about today (cleared at end of day)
        self._observed_extreme_warned: set[tuple[str, str]] = set()
        # Issue #1860: the (weather entity, forecast type) last logged, and the missing days already warned about.
        self._daily_type_noted: tuple[str, str | None] | None = None
        self._forecast_missing_warned: set[tuple[str, date]] = set()

    # ---- life cycle ----

    def open_files(self, config_dir: Path, entry_id: str) -> None:
        """This zone's archive. Nothing is read yet (``async_load``)."""
        # Issue #1230 R0: persisted record of what the hourly forecast said at each issue time. Record-only
        # (no automation reads it). load() is blocking.
        self.archive = ForecastArchive(config_dir, entry_id=entry_id)

    async def async_load(self) -> None:
        """Read the archive; called while the zone's state is restored. The load never raises (a corrupt or missing
        file is an empty archive)."""
        if self.archive is not None:
            await self.host.executor_job(self.archive.load)

    def restore_kept(self, kept: Any) -> None:
        """Take over the forecast saved before a restart (Issue #1337). Called by the zone instead of the generic
        restore step: only the zone's restore knows whether the unit changed, and then the forecast is dropped."""
        if not isinstance(kept, dict):
            return
        daily = kept.get("daily")
        hourly = kept.get("hourly")
        if isinstance(daily, list):
            # Issue #1860: past days are dropped, so a forecast saved weeks ago is never matched again.
            self.daily = forecast_source.unexpired_daily_forecast(daily, dt_util.now().date())
        if isinstance(hourly, list):
            self.hourly = forecast_source.unexpired_hourly_forecast(
                [e for e in hourly if isinstance(e, dict)], dt_util.now()
            )

    def save(self) -> dict[str, Any]:
        """The last good forecast, so a restart in the middle of a weather outage still has it (Issue #1337)."""
        return {"kept_forecast": {"daily": list(self.daily or []), "hourly": list(self.hourly or [])}}

    def new_day(self) -> None:
        """The day ends: an observed extreme is warned about again (Issue #1015). The forecast itself is kept."""
        self._observed_extreme_warned = set()

    # ---- the hourly forecast, for whoever asks ----

    def points(self) -> list[tuple[datetime, float]]:
        """The real hourly forecast, times as the weather service gave them."""
        return forecast_source.parse_hourly(self.hourly)

    def forecast_now(self, now: datetime) -> float | None:
        """What the hourly forecast says for the current hour."""
        return forecast_source.current_hour_temp(self.hourly, now)

    def outdoor_at(self, when: datetime) -> float | None:
        """Outdoor temperature expected at ``when`` (Issue #1517): the hourly forecast there when it reaches that
        far, else the current reading; ``None`` when neither is known.

        Occupant view: a lead time (the TOU bank) allows for the house drifting toward the outdoor temperature of
        the moment the period starts, not this minute's.
        """
        forecast, _method = forecast_source.interpolate_outdoor(self.hourly, when)
        return forecast if forecast is not None else self.host.outdoor_temp

    def outlook_hourly(self, hourly: list[tuple[datetime, float]], now: datetime) -> list[tuple[datetime, float]]:
        """``hourly`` (the real forecast) plus the hours built from the daily highs and lows after its last hour (#906).

        Issue #1483: v4's week-long line and the plan's outlook read these; real hours are never replaced. Display and
        plan only: the decisions' forecast stays the real hourly one."""
        last_real = max((d for d, _t in hourly), default=None)
        if last_real is None:
            return list(hourly)
        extended = self.host.extended_hourly(
            self.hourly,
            self.daily,
            now,
            self.host.config.get("temp_unit", "fahrenheit"),
        )
        more = [
            (d2, t)
            for d2, t in (
                (d if d.tzinfo is not None else d.replace(tzinfo=now.tzinfo), t)
                for d, t in forecast_source.parse_hourly(extended)
            )
            if d2 > last_real
        ]
        return list(hourly) + more

    async def async_snapshot(self) -> ForecastSnapshot | None:
        """Pull forecast data from the weather entity.

        Issue #1337: while the weather entity is missing or unavailable, the snapshot is built from the kept daily
        forecast and the live readings (``from_kept_forecast=True``), so the cycle keeps running on data CA already
        has. None only when nothing kept covers today or no real outdoor reading exists.
        """
        weather_entity = self.host.config["weather_entity"]
        weather_state = self.host.hass.states.get(weather_entity)
        if not weather_state:
            _LOGGER.debug(
                "Weather entity %s not found — repair issue should be active",
                weather_entity,
            )
            return self._kept_snapshot()

        # Entity exists but isn't reporting data yet (common after restart)
        if is_unavailable_state(weather_state.state):
            _LOGGER.debug(
                "Weather entity %s is %s — treating as not ready",
                weather_entity,
                weather_state.state,
            )
            return self._kept_snapshot()

        attrs = weather_state.attributes

        # Issue #1015: one-shot check that the weather provider's unit matches CA's
        # configured unit. CA never converts by the provider's unit, so a mismatch makes
        # every reading wrong. Latched only once the provider actually reports a unit.
        if not self._unit_checked:
            _provider_unit = unit_key_from_attr(attrs.get("temperature_unit"))
            if _provider_unit is not None:
                self._unit_checked = True
                _configured_unit = self.host.config.get("temp_unit", "fahrenheit")
                _mismatch = _provider_unit != _configured_unit
                self.unit_info = {
                    "provider_unit": _provider_unit,
                    "configured_unit": _configured_unit,
                    "unit_mismatch": _mismatch,
                }
                if _mismatch:
                    _LOGGER.warning(
                        "Weather unit mismatch: provider_unit=%s configured_unit=%s — "
                        "readings will be misread until corrected",
                        _provider_unit,
                        _configured_unit,
                    )

        # ``weather_down`` is False here, the one case where readings.outdoor_temp() is always a float (its docstring).
        current_outdoor = cast(float, self.host.outdoor_now(attrs))
        forecast = await self._fetch_daily()
        if forecast:
            self.daily = forecast
        else:
            # Issue #1337: an empty daily response keeps the last good forecast; today/tomorrow are
            # still matched by date below, so a day the old forecast no longer covers falls back as before.
            # Issue #1860: minus its past days, so a stale forecast is never used.
            self.daily = forecast_source.unexpired_daily_forecast(self.daily, dt_util.now().date())
            if self.daily:
                _LOGGER.debug("Daily forecast empty for %s — using the last forecast", weather_entity)
                forecast = self.daily
        return self._build_snapshot(forecast, current_outdoor, attrs, from_kept_forecast=False)

    def _kept_snapshot(self) -> ForecastSnapshot | None:
        """A snapshot from the kept daily forecast and live readings while the weather service is down (#1337).

        None when no kept entry is for today (classifying from stand-in highs would be invented data) or when no
        real outdoor reading exists (``readings.outage_outdoor_temp()``: a dedicated sensor, else the kept hourly
        forecast).
        """
        today = dt_util.now().date()
        # Issue #1860: past days are dropped (the daily mirror of forecast_source.unexpired_hourly_forecast()).
        kept = forecast_source.unexpired_daily_forecast(self.daily, today)
        self.daily = kept
        if not any(forecast_source.daily_entry_date(e) == today for e in kept):
            return None
        current_outdoor = self.host.outage_outdoor_temp()
        if current_outdoor is None:
            return None
        _LOGGER.debug("Weather service down — building today's snapshot from the kept forecast")
        return self._build_snapshot(kept, current_outdoor, {}, from_kept_forecast=True)

    def _build_snapshot(
        self, forecast: list, current_outdoor: float, attrs: dict, *, from_kept_forecast: bool
    ) -> ForecastSnapshot:
        """Match today/tomorrow in a daily forecast and build the snapshot (#1337)."""
        current_indoor = self.host.indoor_temp()
        # Resolved up front (not at the bottom of this method, where it used to live):
        # the fallback values below (current_outdoor / current_outdoor - 15) are already
        # internal Fahrenheit — they must NOT be run through to_fahrenheit() a second
        # time. Only a value actually sourced from a forecast entry (still in the
        # weather provider's configured display unit) needs that conversion. The old
        # code applied to_fahrenheit() unconditionally to all four values regardless of
        # origin, silently double-converting the fallback (e.g. 65°F -> 149°F) in any
        # Celsius-configured install whenever the forecast was empty or missing today's/
        # tomorrow's entry — a real, pre-existing sibling of the Issue #903 crash found
        # while fixing it.
        unit = self.host.config.get("temp_unit", "fahrenheit")

        # Extract today and tomorrow from forecast by matching dates.
        # HA daily forecasts vary by provider: some include today, some start
        # from tomorrow. Some use UTC midnight datetimes (e.g.
        # 2026-05-16T00:00:00+00:00 = 2026-05-15 17:00 PDT), which
        # dt_util.as_local() shifts to the previous local day. Build a
        # date-keyed dict so we never assume array position == calendar day.
        # (today_high/today_low/tomorrow_high/tomorrow_low are assigned unconditionally
        # below via _resolve_forecast_temp_f(), which already falls back to
        # current_outdoor/current_outdoor - 15 — no separate pre-init needed.)
        today_fc = None
        tomorrow_fc = None
        if forecast:
            # Use local calendar date for "today" and extract the raw date from
            # each forecast entry without timezone conversion. Weather APIs that
            # use UTC midnight timestamps (e.g. 2026-05-31T00:00:00Z) intend
            # the date portion (2026-05-31) as the forecast date — comparing
            # that raw date against the local calendar date is correct at all
            # hours. Using UTC for "now" breaks in the evening when UTC has
            # rolled to the next calendar day but local time hasn't (Issue #190).
            now_local = dt_util.now()
            now_date = now_local.date()
            tomorrow_date = now_date + timedelta(days=1)
            _LOGGER.debug(
                "_get_forecast raw datetimes (first 5): %s",
                [e.get("datetime") for e in forecast[:5]],
            )
            forecast_by_date: dict = {}
            for entry in forecast:
                # Raw date: no tz conversion. API date intent, compared against local now_date.
                fc_date = forecast_source.daily_entry_date(entry)
                if fc_date is not None:
                    forecast_by_date.setdefault(fc_date, entry)
            today_fc = forecast_by_date.get(now_date)
            tomorrow_fc = forecast_by_date.get(tomorrow_date)
            available_dates = sorted(forecast_by_date.keys())
            # Issue #1860: each missing day is a WARNING once (per day and date), then DEBUG; this runs every cycle.
            _missing_warned = self._forecast_missing_warned
            _missing_warned &= {("today", now_date), ("tomorrow", tomorrow_date)}
            self._forecast_missing_warned = _missing_warned
            for _label, _date, _fc in (("today", now_date, today_fc), ("tomorrow", tomorrow_date, tomorrow_fc)):
                if _fc is not None or not available_dates:
                    continue
                _level = logging.DEBUG if (_label, _date) in _missing_warned else logging.WARNING
                _missing_warned.add((_label, _date))
                _LOGGER.log(
                    _level,
                    "_get_forecast: no entry for %s (%s local); available dates: %s",
                    _label,
                    _date,
                    available_dates,
                )
            _LOGGER.info(
                "_get_forecast matched: today=%s raw_temp=%s, tomorrow=%s raw_temp=%s",
                now_date,
                today_fc.get("temperature") if today_fc else f"none→{current_outdoor}°F fallback",
                tomorrow_date,
                tomorrow_fc.get("temperature") if tomorrow_fc else f"none→{current_outdoor}°F fallback",
            )

        def _warn_if_null_present(fc: dict, key: str, label: str, fallback: float) -> None:
            # dict.get(key, default) only substitutes default when key is ABSENT, not
            # when it's present-but-None (a real weather-API pattern — e.g. today's
            # templow once today's low has already passed). Surface that distinct
            # data-quality case separately from the missing-entry warning above.
            if key in fc and fc.get(key) is None:
                _LOGGER.warning(
                    "Forecast entry for %s has a null %s field — falling back to %.1f°F",
                    label,
                    key,
                    fallback,
                )

        def _resolve_forecast_temp_f(fc: dict | None, key: str, alt_key: str, fallback_f: float) -> float:
            # fallback_f (current_outdoor / current_outdoor - 15) is already internal
            # Fahrenheit — only a value actually sourced from the forecast entry (still
            # in the weather provider's configured display unit) needs to_fahrenheit().
            if fc:
                raw = forecast_source.first_non_none(fc.get(key), fc.get(alt_key))
                if raw is not None:
                    return to_fahrenheit(raw, unit)
            return fallback_f

        if today_fc:
            _warn_if_null_present(today_fc, "temperature", f"today ({now_date})", current_outdoor)
            _warn_if_null_present(today_fc, "templow", f"today ({now_date})", current_outdoor - 15)
        if tomorrow_fc:
            _warn_if_null_present(tomorrow_fc, "temperature", f"tomorrow ({tomorrow_date})", current_outdoor)
            _warn_if_null_present(tomorrow_fc, "templow", f"tomorrow ({tomorrow_date})", current_outdoor - 15)

        today_high = _resolve_forecast_temp_f(today_fc, "temperature", "tempHigh", current_outdoor)
        today_low = _resolve_forecast_temp_f(today_fc, "templow", "tempLow", current_outdoor - 15)
        tomorrow_high = _resolve_forecast_temp_f(tomorrow_fc, "temperature", "tempHigh", current_outdoor)
        tomorrow_low = _resolve_forecast_temp_f(tomorrow_fc, "templow", "tempLow", current_outdoor - 15)
        # Issue #1211: remember when a low is the (outdoor - 15) stand-in above, so nothing claims
        # "windows help" or trains the weather bias from an invented number. The value is unchanged.
        low_is_estimated = not (
            today_fc and forecast_source.first_non_none(today_fc.get("templow"), today_fc.get("tempLow")) is not None
        )
        tomorrow_low_is_estimated = not (
            tomorrow_fc
            and forecast_source.first_non_none(tomorrow_fc.get("templow"), tomorrow_fc.get("tempLow")) is not None
        )

        # The forecast API returns "remaining period" data — as the day
        # progresses, today's high drops to the current temp and today's low
        # becomes tonight's expected low (not this morning's actual low).
        # Fix: use observed temperature history to capture the true daily
        # high and low, so the classification stays stable all day.
        if self.host.outdoor_history:
            observed_temps = [t for _, t in self.host.outdoor_history]
            observed_high = max(observed_temps)
            observed_low = min(observed_temps)
            # Issue #1015 observability: name the sample when it overrides the provider
            # by a physically implausible margin (bad sample / unit mismatch).
            # Latched per (kind, observed_ts) per day: this runs every cycle, and an
            # ordinary day's "remaining-period" provider values would otherwise repeat it.
            _warned = self._observed_extreme_warned
            if today_low - observed_low > OBSERVED_EXTREME_DELTA_F:
                _low_ts = next(ts for ts, t in self.host.outdoor_history if t == observed_low)
                if ("low", _low_ts) not in _warned:
                    _warned.add(("low", _low_ts))
                    _LOGGER.warning(
                        "Observed outdoor extreme overrides forecast: kind=low observed_ts=%s observed_value=%.1f "
                        "provider_value=%.1f delta_f=%.1f",
                        _low_ts,
                        observed_low,
                        today_low,
                        today_low - observed_low,
                    )
            if observed_high - today_high > OBSERVED_EXTREME_DELTA_F:
                _high_ts = next(ts for ts, t in self.host.outdoor_history if t == observed_high)
                if ("high", _high_ts) not in _warned:
                    _warned.add(("high", _high_ts))
                    _LOGGER.warning(
                        "Observed outdoor extreme overrides forecast: kind=high observed_ts=%s observed_value=%.1f "
                        "provider_value=%.1f delta_f=%.1f",
                        _high_ts,
                        observed_high,
                        today_high,
                        observed_high - today_high,
                    )
            today_high = max(today_high, observed_high)
            if observed_low < today_low:
                # A sensor reading is a real upper bound on the day's low, unlike the stand-in.
                low_is_estimated = False
            today_low = min(today_low, observed_low)

        # Apply learned weather bias correction to tomorrow's forecast
        if self.host.config.get("learning_enabled", True) and self.host.config.get(CONF_WEATHER_BIAS, True):
            weather_bias = self.host.learning.get_weather_bias()
            if weather_bias["confidence"] != "none":
                bias_h = max(-MAX_WEATHER_BIAS_APPLY_F, min(MAX_WEATHER_BIAS_APPLY_F, weather_bias["high_bias"]))
                bias_l = max(-MAX_WEATHER_BIAS_APPLY_F, min(MAX_WEATHER_BIAS_APPLY_F, weather_bias["low_bias"]))
                if abs(bias_h) >= MIN_WEATHER_BIAS_APPLY_F:
                    tomorrow_high += bias_h
                if abs(bias_l) >= MIN_WEATHER_BIAS_APPLY_F:
                    tomorrow_low += bias_l
                _LOGGER.debug(
                    "Weather bias applied: high_bias=%.1f°F low_bias=%.1f°F → tomorrow_high=%.1f°F tomorrow_low=%.1f°F",
                    bias_h,
                    bias_l,
                    tomorrow_high,
                    tomorrow_low,
                )
        else:
            _LOGGER.debug("Skipping weather bias correction: learning_enabled or weather_bias_enabled is False")

        _LOGGER.debug(
            "Forecast parse — entries=%d, today_match=%s, tomorrow_match=%s, "
            "today_high=%.1f, today_low=%.1f, tomorrow_high=%.1f, "
            "tomorrow_low=%.1f (outdoor=%.1f)",
            len(forecast) if forecast else 0,
            today_fc.get("datetime", "?") if today_fc else "NONE",
            tomorrow_fc.get("datetime", "?") if tomorrow_fc else "NONE",
            today_high,
            today_low,
            tomorrow_high,
            tomorrow_low,
            current_outdoor,
        )

        return ForecastSnapshot(
            today_high=float(today_high),
            today_low=float(today_low),
            tomorrow_high=float(tomorrow_high),
            tomorrow_low=float(tomorrow_low),
            current_outdoor_temp=float(current_outdoor),
            current_indoor_temp=float(current_indoor) if current_indoor is not None else None,
            current_humidity=attrs.get("humidity"),
            timestamp=dt_util.now(),
            low_is_estimated=low_is_estimated,
            tomorrow_low_is_estimated=tomorrow_low_is_estimated,
            from_kept_forecast=from_kept_forecast,
        )

    def _note_daily_type(self, weather_entity: str, kind: str | None) -> None:
        """Log which forecast type gives the daily high and low, once per weather entity and type (Issue #1860).

        A weather service with none of daily, twice-daily or hourly raises the zone's Repairs notice
        (``weather_no_forecast_<entry_id>``); it is removed once the service (or a newly chosen one) offers one.
        Never raises.
        """
        key = (weather_entity, kind)
        if self._daily_type_noted == key:
            return
        self._daily_type_noted = key
        issue_id = f"{ISSUE_WEATHER_NO_FORECAST}_{getattr(self.host, 'entry_id', None) or 'default'}"
        if kind is None:
            _LOGGER.warning(
                "Weather service offers no forecast: entity=%s — Climate Advisor plans from the current outdoor "
                "temperature; choose a weather service with a daily, twice-daily or hourly forecast",
                weather_entity,
            )
            try:
                ir.async_create_issue(
                    self.host.hass,
                    DOMAIN,
                    issue_id,
                    # Issue #1864: fixable — the fix step shows the Weather Service setting and the occupant saves it.
                    is_fixable=True,
                    is_persistent=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=ISSUE_WEATHER_NO_FORECAST,
                    translation_placeholders={"zone": self.host.title, "entity_id": weather_entity},
                    data={"entry_id": getattr(self.host, "entry_id", None)},
                )
            except Exception:  # noqa: BLE001 - a notice must never break the cycle
                _LOGGER.debug("Weather forecast Repairs notice failed", exc_info=True)
            return
        _LOGGER.info("Daily forecast source: entity=%s type=%s", weather_entity, kind)
        try:
            ir.async_delete_issue(self.host.hass, DOMAIN, issue_id)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Weather forecast Repairs notice removal failed", exc_info=True)

    async def _fetch_daily(self) -> list:
        """Get the daily forecast using the weather.get_forecasts service.

        Issue #1860: the type asked for follows what the weather entity supports (``forecast_source``). Daily when it
        offers one (or does not say): unchanged, and falling back to the deprecated forecast attribute if the service
        call is unavailable. Otherwise twice-daily, turned into daily entries with gaps filled from the hourly
        forecast, or, for an hourly-only entity, daily entries from the hourly forecast alone (no extra call: the
        hourly forecast is the one the cycle already keeps). None of the three: [] and a Repairs notice.
        """
        weather_entity = self.host.config["weather_entity"]
        weather_state = self.host.hass.states.get(weather_entity)
        if not weather_state:
            return []
        kind = forecast_source.daily_forecast_type(
            forecast_source.supported_forecast_types(getattr(weather_state, "attributes", None))
        )
        self._note_daily_type(weather_entity, kind)
        if kind is None:
            return []
        if kind != forecast_source.FORECAST_DAILY:
            twice_daily: list = []
            if kind == forecast_source.FORECAST_TWICE_DAILY:
                try:
                    response_td: Any = await self.host.hass.services.async_call(
                        "weather",
                        "get_forecasts",
                        {"entity_id": weather_entity, "type": forecast_source.FORECAST_TWICE_DAILY},
                        blocking=True,
                        return_response=True,
                    )
                    twice_daily = (response_td.get(weather_entity, {}).get("forecast", []) if response_td else []) or []
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("weather.get_forecasts (twice_daily) failed for %s", weather_entity)
            if not twice_daily and kind == forecast_source.FORECAST_TWICE_DAILY:
                return []  # the service is down: the kept forecast is used (Issue #1337)
            return forecast_source.build_daily_forecast(
                twice_daily,
                self.hourly,
                self.host.config.get("temp_unit", "fahrenheit"),
                dt_util.now().tzinfo or UTC,
            )
        try:
            response: Any = await self.host.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": weather_entity, "type": "daily"},
                blocking=True,
                return_response=True,
            )
            forecasts: list = response.get(weather_entity, {}).get("forecast", []) if response else []
            if forecasts:
                return forecasts
        except Exception:  # noqa: BLE001
            _LOGGER.debug(
                "weather.get_forecasts service call failed for %s; falling back to forecast attribute",
                weather_entity,
            )

        # Fallback: deprecated forecast attribute
        weather_state = self.host.hass.states.get(weather_entity)
        if weather_state:
            # the attribute is returned exactly as the entity reports it (as before; a provider may report None)
            return cast(list, weather_state.attributes.get("forecast", []))
        return []

    async def async_refresh_hourly(self) -> None:
        """Refetch the (°F-normalised) hourly forecast into the coordinator AND engine copies.

        Single choke point for every refresh site (30-min cycle, briefing, end-of-day)
        so the engine's copy can never lag the coordinator's (Issue #1016).

        Issue #1337: only a fetch that returns entries replaces the forecast. A failed or empty
        fetch (weather outage) keeps the last good one, minus the hours already past, so every
        consumer keeps using real forecast hours for as long as they last; the cosine model only
        takes over once they run out.
        """
        fetched = await self._fetch_hourly()
        if fetched:
            self.hourly = fetched
            self._outage_state = "live"
        else:
            kept = forecast_source.unexpired_hourly_forecast(self.hourly, dt_util.now())
            self.hourly = kept
            self._note_outage(kept)
        if fetched:
            # Issue #1230 R0: archive ONLY a successful fetch that returned entries - never the kept-forecast
            # branch above (an outage snapshot would re-record old data under a new issue time).
            try:
                await self._record_archive(fetched)
            except Exception:  # noqa: BLE001 - the archive must never break a coordinator cycle
                _LOGGER.warning("Forecast archive: could not record snapshot", exc_info=True)

    async def _fetch_hourly(self) -> list:
        """Get hourly forecast data from the weather entity.

        Returns a list of hourly forecast dicts, or [] if the weather
        integration does not support hourly forecasts or the call fails.

        Issue #1860 (mirror of the daily type choice): an entity that says it has no hourly forecast is not asked,
        so a refusal Home Assistant always gives is not announced as an outage.
        """
        weather_entity = self.host.config["weather_entity"]
        weather_state = self.host.hass.states.get(weather_entity)
        if not weather_state:
            return []
        supported = forecast_source.supported_forecast_types(getattr(weather_state, "attributes", None))
        if supported is not None and forecast_source.FORECAST_HOURLY not in supported:
            _LOGGER.debug("Hourly forecast not offered by %s", weather_entity)
            return []
        try:
            response: Any = await self.host.hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": weather_entity, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
            raw = (response.get(weather_entity, {}).get("forecast", []) if response else []) or []
            # Issue #1015: the provider reports hourly temperatures in the entity's
            # native unit. Normalise a COPY to internal °F here, at the single source,
            # so every consumer of hourly (ODE cache, nat-vent guard/
            # plan, Next Automation card, chart) sees °F regardless of install unit.
            unit = self.host.config.get("temp_unit", "fahrenheit")
            normalised: list = []
            for entry in raw:
                if not isinstance(entry, dict):
                    normalised.append(entry)
                    continue
                new_entry = dict(entry)
                for key in ("temperature", "temp"):
                    value = new_entry.get(key)
                    if value is None or isinstance(value, bool):
                        continue
                    try:
                        new_entry[key] = to_fahrenheit(float(value), unit)
                    except ValueError, TypeError:
                        continue
                normalised.append(new_entry)
            _LOGGER.debug("Hourly forecast normalised: entries=%d unit=%s", len(normalised), unit)
            if self._hourly_down:
                # Issue #1322: the outage is over; the next failure starts a new one and is announced again.
                self._hourly_down = False
                _LOGGER.info(
                    "Hourly forecast available again for %s — live forecast in use entries=%d",
                    weather_entity,
                    len(normalised),
                )
            return normalised
        except Exception:  # noqa: BLE001
            # Issue #874 / #1322: the service call itself failed (weather source unavailable or unsupported). Announce
            # it once per outage at ERROR (#874's level) and stay DEBUG while it lasts; the fetch is retried on every
            # cycle, and the success path above logs the return and re-arms this for the next outage.
            if not self._hourly_down:
                self._hourly_down = True
                _LOGGER.error(
                    "Hourly forecast unavailable for %s — using the last forecast until it returns, "
                    "the cosine model past its end",
                    weather_entity,
                )
            _LOGGER.debug(
                "Hourly forecast not available for %s; keeping the last forecast",
                weather_entity,
            )
            return []

    def _note_outage(self, kept: list[dict]) -> None:
        """Log, once per change, whether an outage is covered by the kept forecast or has run past it (#1337)."""
        state = "cached" if kept else "exhausted"
        previous = self._outage_state
        if previous == state:
            return
        self._outage_state = state
        weather_entity = self.host.config.get("weather_entity")
        if state == "cached":
            _LOGGER.info(
                "Hourly forecast unavailable for %s — using the last forecast, covering until %s (%d entries)",
                weather_entity,
                kept[-1].get("datetime") or kept[-1].get("time"),
                len(kept),
            )
        elif previous == "cached":
            _LOGGER.warning(
                "Hourly forecast for %s still unavailable and the last forecast has run out — using the cosine model",
                weather_entity,
            )

    async def _record_archive(self, fetched: list) -> None:
        """Archive the hourly forecast just fetched (Issue #1230 R0).

        May raise; the caller (``async_refresh_hourly``) swallows and logs, so the archive can
        never break a cycle.

        ``fetched`` is the list ``_fetch_hourly()`` returned: real provider hours, already
        normalised to internal °F at that source (Issue #1015) - passed through, never converted again.
        Entries flagged ``synthetic`` (the chart's extended days) are excluded defensively. The in-memory
        record is cheap; only the file write goes to the executor, and only when the archive changed.
        """
        if self.archive is None:
            return
        real = [e for e in fetched if isinstance(e, dict) and not e.get("synthetic")]
        hourly = forecast_source.parse_hourly(real)
        if hourly and self.archive.record(dt_util.now(), str(self.host.config.get("weather_entity", "")), hourly):
            await self.host.executor_job(self.archive.save)  # self.<attr> shape: AST offload guard
