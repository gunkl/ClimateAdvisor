"""Day type classification and forecast analysis for Climate Advisor."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time

from .const import (
    CLASSIFICATION_HYSTERESIS_F,
    DAY_TYPE_COLD,
    DAY_TYPE_COOL,
    DAY_TYPE_HOT,
    DAY_TYPE_MILD,
    DAY_TYPE_WARM,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    ECONOMIZER_EVENING_START_HOUR,
    ECONOMIZER_MORNING_END_HOUR,
    ECONOMIZER_MORNING_START_HOUR,
    MILD_WINDOW_CLOSE_HOUR,
    MILD_WINDOW_OPEN_HOUR,
    THRESHOLD_COOL,
    THRESHOLD_HOT,
    THRESHOLD_MILD,
    THRESHOLD_WARM,
    TREND_THRESHOLD_MODERATE,
    TREND_THRESHOLD_SIGNIFICANT,
    WARM_WINDOW_CLOSE_HOUR,
    WARM_WINDOW_OPEN_HOUR,
    WINDOW_OPPORTUNITY_MAX_LOW_F,
)
from .temperature import outdoor_air_helps

_LOGGER = logging.getLogger(__name__)


@dataclass
class ForecastSnapshot:
    """A snapshot of relevant forecast data."""

    today_high: float
    today_low: float
    tomorrow_high: float
    tomorrow_low: float
    current_outdoor_temp: float
    current_indoor_temp: float | None = None
    current_humidity: float | None = None
    timestamp: datetime | None = None
    # Issue #1211: True when the forecast provided no low and ``today_low`` / ``tomorrow_low``
    # holds a stand-in (outdoor - 15) instead. The value is kept so the ODE and the outdoor
    # curve keep working; consumers that make a claim from the low (windows_recommended, the
    # learning record) must not trust it.
    low_is_estimated: bool = False
    tomorrow_low_is_estimated: bool = False
    # Issue #1337: True when built from the kept daily forecast because the weather service is down.
    # Everything that only needs the data runs as usual; only "the service is back" bookkeeping waits.
    from_kept_forecast: bool = False


@dataclass
class DayClassification:
    """The result of classifying a day and its trend."""

    day_type: str
    trend_direction: str  # "warming", "cooling", "stable"
    trend_magnitude: float  # degrees of change
    today_high: float
    today_low: float
    tomorrow_high: float
    tomorrow_low: float
    applied_threshold_f: float | None = None  # Threshold that produced day_type
    threshold_margin_f: float | None = None  # today_high - applied_threshold_f
    low_is_estimated: bool = False  # Issue #1211: today_low is a stand-in, not a forecast
    tomorrow_low_is_estimated: bool = False
    # Issue #1337: True when built from the kept daily forecast because the weather service is down.
    # Everything that only needs the data runs as usual; only "the service is back" bookkeeping waits.
    from_kept_forecast: bool = False
    # Issue #1211: the occupant's configured comfort band, used by the shared "would outside air
    # help?" rule when deciding windows_recommended (the old warm rule used the DEFAULT ceiling).
    comfort_heat: float = DEFAULT_COMFORT_HEAT
    comfort_cool: float = DEFAULT_COMFORT_COOL
    # Hysteresis seed: whether the previous classification of this day recommended windows.
    windows_hysteresis_seed: bool = False

    # Computed recommendations
    hvac_mode: str = ""  # "heat", "cool", "off", "auto"
    pre_condition: bool = False  # Should we pre-heat or pre-cool?
    pre_condition_target: float | None = None
    windows_recommended: bool = False
    # Issue #1211: the classifier's own windows answer, before the coordinator's live outdoor gate clears
    # ``windows_recommended``. Hysteresis seed for the next cycle and the briefing drift trigger key on it.
    forecast_windows_recommended: bool = False
    window_open_time: time | None = None
    window_close_time: time | None = None
    setback_modifier: float = 0.0  # Degrees to adjust setback based on trend
    window_opportunity_morning: bool = False  # Morning window cooling possible on hot days
    window_opportunity_evening: bool = False  # Evening window cooling possible on hot days
    window_opportunity_morning_start: time | None = None
    window_opportunity_morning_end: time | None = None
    window_opportunity_evening_start: time | None = None
    window_opportunity_evening_end: time | None = None

    def __post_init__(self) -> None:
        """Compute recommendations based on classification."""
        self._compute_recommendations()

    def _set_windows_recommended(self) -> None:
        """Set ``windows_recommended`` from the shared rule (Issue #1211).

        ``today_high`` is already ``max(forecast high, observed so far)`` and ``today_low`` the min (the
        coordinator folds the observed extremes in), so the recommendation recovers on its own as the day
        warms. A missing/estimated low (``None``) is "no recommendation" -- never an invented one.
        ``forecast_windows_recommended`` keeps the classifier's own answer: the live outdoor gate may clear
        ``windows_recommended`` later, but hysteresis and the briefing drift trigger key on this one.
        """
        helps = outdoor_air_helps(
            self.today_low,
            self.today_high,
            self.comfort_heat,
            self.comfort_cool,
            low_is_estimated=self.low_is_estimated,
            was_helping=self.windows_hysteresis_seed,
        )
        self.forecast_windows_recommended = bool(helps)
        self.windows_recommended = self.forecast_windows_recommended

    def _compute_recommendations(self) -> None:
        """Derive actionable recommendations from the day type and trend."""

        # Determine HVAC mode
        if self.day_type == DAY_TYPE_HOT:
            self.hvac_mode = "cool"
            # Check if morning/evening temps might be favorable for window cooling
            # If today's low is within 5°F of a typical comfort_cool (75°F), windows could help
            if self.today_low <= WINDOW_OPPORTUNITY_MAX_LOW_F:  # Today's low is moderate enough for window opportunity
                self.window_opportunity_morning = True
                self.window_opportunity_morning_start = time(ECONOMIZER_MORNING_START_HOUR, 0)
                self.window_opportunity_morning_end = time(ECONOMIZER_MORNING_END_HOUR, 0)
            if self.tomorrow_low <= WINDOW_OPPORTUNITY_MAX_LOW_F:  # Tomorrow's low suggests cool evening
                self.window_opportunity_evening = True
                self.window_opportunity_evening_start = time(ECONOMIZER_EVENING_START_HOUR, 0)
                self.window_opportunity_evening_end = time(0, 0)  # midnight
            _LOGGER.debug(
                "HOT day window opportunity — today_low=%.1f (morning=%s), "
                "tomorrow_low=%.1f (evening=%s), eligibility_low_max=%.0f°F",
                self.today_low,
                self.window_opportunity_morning,
                self.tomorrow_low,
                self.window_opportunity_evening,
                WINDOW_OPPORTUNITY_MAX_LOW_F,
            )
        elif self.day_type == DAY_TYPE_WARM:
            self.hvac_mode = "off"
            self.window_open_time = time(WARM_WINDOW_OPEN_HOUR, 0)
            self.window_close_time = time(WARM_WINDOW_CLOSE_HOUR, 0)
            # Issue #1211: the shared "would outside air help?" rule, with the occupant's configured
            # comfort band (this used the DEFAULT ceiling, so a 78 F ceiling or a 70 F floor was ignored).
            self._set_windows_recommended()
        elif self.day_type == DAY_TYPE_MILD:
            self.hvac_mode = "off"
            self.window_open_time = time(MILD_WINDOW_OPEN_HOUR, 0)
            self.window_close_time = time(MILD_WINDOW_CLOSE_HOUR, 0)
            # Issue #1211: was unconditionally True. Times stay set either way (pre-cool scheduling and the
            # nat-vent plan read them); only the recommendation is conditional.
            self._set_windows_recommended()
        elif self.day_type == DAY_TYPE_COOL or self.day_type == DAY_TYPE_COLD:
            self.hvac_mode = "heat"

        _LOGGER.debug(
            "Recommendations — type=%s, mode=%s, windows=%s",
            self.day_type,
            self.hvac_mode,
            self.windows_recommended,
        )

        # Trend modifiers
        if self.trend_direction == "cooling" and self.trend_magnitude >= TREND_THRESHOLD_SIGNIFICANT:
            # Big cold front coming — pre-heat and conservative setback
            self.pre_condition = True
            self.pre_condition_target = 3.0  # 3°F above comfort
            self.setback_modifier = 3.0  # Don't set back as far
        elif self.trend_direction == "warming" and self.trend_magnitude >= TREND_THRESHOLD_SIGNIFICANT:
            # Warming trend — more aggressive setback tonight
            self.setback_modifier = -3.0  # Set back further, tomorrow handles it
        elif self.trend_direction == "cooling" and self.trend_magnitude >= TREND_THRESHOLD_MODERATE:
            self.pre_condition = True
            self.pre_condition_target = 2.0
            self.setback_modifier = 2.0
        elif self.trend_direction == "warming" and self.trend_magnitude >= TREND_THRESHOLD_MODERATE:
            self.setback_modifier = -2.0

        if self.pre_condition or self.setback_modifier != 0:
            _LOGGER.debug(
                "Trend modifier — pre_condition=%s, setback_modifier=%.1f°F",
                self.pre_condition,
                self.setback_modifier,
            )


# Ordered classification bands from cold→hot, with their lower thresholds.
_DAY_TYPE_ORDER = [DAY_TYPE_COLD, DAY_TYPE_COOL, DAY_TYPE_MILD, DAY_TYPE_WARM, DAY_TYPE_HOT]
_BAND_LOWER_THRESHOLD = {
    DAY_TYPE_COOL: THRESHOLD_COOL,
    DAY_TYPE_MILD: THRESHOLD_MILD,
    DAY_TYPE_WARM: THRESHOLD_WARM,
    DAY_TYPE_HOT: THRESHOLD_HOT,
}


def _should_stick(
    today_high: float,
    previous_day_type: str,
    margin: float,
    band_thresholds: dict[str, float] | None = None,
) -> bool:
    """Return True if the temperature is in the dead zone around a threshold.

    When a prior classification exists, the temperature must move beyond
    the threshold by *margin* degrees to justify switching.  This prevents
    bouncing when the forecast fluctuates near a boundary.

    band_thresholds: optional dict mapping day-type → lower threshold (°F).
    Defaults to the module-level _BAND_LOWER_THRESHOLD when not supplied.
    """
    thresholds = band_thresholds if band_thresholds is not None else _BAND_LOWER_THRESHOLD
    prev_idx = _DAY_TYPE_ORDER.index(previous_day_type)

    # Upper boundary: to move UP, temp must reach next band's threshold + margin
    if prev_idx < len(_DAY_TYPE_ORDER) - 1:
        upper_type = _DAY_TYPE_ORDER[prev_idx + 1]
        upper_threshold = thresholds[upper_type]
        if today_high >= upper_threshold and today_high < upper_threshold + margin:
            return True

    # Lower boundary: to move DOWN, temp must drop below own threshold - margin
    if prev_idx > 0:
        own_threshold = thresholds[previous_day_type]
        if today_high < own_threshold and today_high >= own_threshold - margin:
            return True

    return False


def classify_day(
    forecast: ForecastSnapshot,
    previous_day_type: str | None = None,
    *,
    threshold_hot: float = THRESHOLD_HOT,
    threshold_warm: float = THRESHOLD_WARM,
    threshold_mild: float = THRESHOLD_MILD,
    threshold_cool: float = THRESHOLD_COOL,
    comfort_heat: float = DEFAULT_COMFORT_HEAT,
    comfort_cool: float = DEFAULT_COMFORT_COOL,
    previous_windows_recommended: bool = False,
) -> DayClassification:
    """Classify the day type and trend from forecast data.

    Args:
        forecast: Current forecast snapshot with today/tomorrow temps.
        previous_day_type: If set, apply hysteresis to prevent threshold
            bouncing when the forecast fluctuates near a boundary.
        threshold_hot: Forecast high at/above which the day is "hot" (°F).
        threshold_warm: Forecast high at/above which the day is "warm" (°F).
        threshold_mild: Forecast high at/above which the day is "mild" (°F).
        threshold_cool: Forecast high at/above which the day is "cool" (°F).
        comfort_heat / comfort_cool: The occupant's configured comfort band (°F), used by the shared
            outside-air rule that decides ``windows_recommended`` (Issue #1211).
        previous_windows_recommended: Whether the previous classification of this day recommended
            windows; gives that decision hysteresis so a forecast sitting on a threshold does not
            flip it every cycle.

    Returns:
        DayClassification with day type, trend, and recommendations.
    """
    today_high = forecast.today_high
    tomorrow_high = forecast.tomorrow_high

    # Per-call band threshold dict for hysteresis (uses caller-supplied values).
    _band = {
        DAY_TYPE_COOL: threshold_cool,
        DAY_TYPE_MILD: threshold_mild,
        DAY_TYPE_WARM: threshold_warm,
        DAY_TYPE_HOT: threshold_hot,
    }

    # Classify day type based on today's high
    if today_high >= threshold_hot:
        day_type = DAY_TYPE_HOT
    elif today_high >= threshold_warm:
        day_type = DAY_TYPE_WARM
    elif today_high >= threshold_mild:
        day_type = DAY_TYPE_MILD
    elif today_high >= threshold_cool:
        day_type = DAY_TYPE_COOL
    else:
        day_type = DAY_TYPE_COLD

    # Apply hysteresis: if we have a prior classification, only change
    # if the temperature has moved beyond the threshold by the margin.
    if (
        previous_day_type is not None
        and day_type != previous_day_type
        and _should_stick(today_high, previous_day_type, CLASSIFICATION_HYSTERESIS_F, _band)
    ):
        _LOGGER.debug(
            "Hysteresis — today_high=%.0f°F would be %s but sticking with %s",
            today_high,
            day_type,
            previous_day_type,
        )
        day_type = previous_day_type

    _LOGGER.debug("Day type — today_high=%.0f°F, classified=%s", today_high, day_type)

    # Threshold that produced the final day_type (post-hysteresis), and how far
    # today's high sits from it — surfaced to callers/Activity Record so the
    # "why" behind classification_applied isn't only in a debug log (Issue #593).
    _threshold_for_type = {
        DAY_TYPE_HOT: threshold_hot,
        DAY_TYPE_WARM: threshold_warm,
        DAY_TYPE_MILD: threshold_mild,
        DAY_TYPE_COOL: threshold_cool,
        DAY_TYPE_COLD: threshold_cool,
    }
    applied_threshold = _threshold_for_type[day_type]
    threshold_margin = today_high - applied_threshold

    # Determine trend by comparing tomorrow to today
    high_delta = tomorrow_high - today_high
    low_delta = forecast.tomorrow_low - forecast.today_low
    avg_delta = (high_delta + low_delta) / 2

    if avg_delta > 2:
        trend_direction = "warming"
    elif avg_delta < -2:
        trend_direction = "cooling"
    else:
        trend_direction = "stable"

    trend_magnitude = abs(avg_delta)

    _LOGGER.debug(
        "Trend — high_delta=%.1f°F, low_delta=%.1f°F, avg=%.1f°F, direction=%s, magnitude=%.1f°F",
        high_delta,
        low_delta,
        avg_delta,
        trend_direction,
        trend_magnitude,
    )

    return DayClassification(
        day_type=day_type,
        trend_direction=trend_direction,
        trend_magnitude=trend_magnitude,
        today_high=today_high,
        today_low=forecast.today_low,
        tomorrow_high=tomorrow_high,
        tomorrow_low=forecast.tomorrow_low,
        applied_threshold_f=applied_threshold,
        threshold_margin_f=round(threshold_margin, 1),
        low_is_estimated=forecast.low_is_estimated,
        tomorrow_low_is_estimated=forecast.tomorrow_low_is_estimated,
        comfort_heat=comfort_heat,
        comfort_cool=comfort_cool,
        windows_hysteresis_seed=previous_windows_recommended,
    )
