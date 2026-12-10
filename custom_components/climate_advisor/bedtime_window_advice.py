"""Bedtime window advice: will open windows take the bedroom below the sleep floor before morning? (Issue #1876)

Occupant view: on a cool autumn evening the windows are open (and were recommended open). With the fan off the bedroom
keeps sliding through the open window all night; on four real nights it sat 1.4-2 F under the sleep floor for 4-5 hours
and the heat ran next morning. Climate Advisor cannot close windows, so before bed it says so instead: "Close the
windows before bed - the bedroom would drop to about X by morning", and stops recommending open windows for that night.

Pure: the coordinator gathers the inputs (the sleep-window comfort sensor, the forecast overnight low, the learned
open-window rate, the hours to wake, the cooling-need permit) and acts on the answer (Next Action card, briefing line,
one notice per night, ``windows_recommended`` withdrawn). Advice only: nothing here changes a setting or the thermostat.

Physics: Newton cooling toward the forecast overnight low at the learned windows-only rate (``k_vent_window``), the same
model and the same time-to-floor helper (``nat_vent_gate.hours_to_threshold``) the nat-vent start gate uses (#1872).
Toward the low rather than the falling evening outdoor temperature, so the projection leans cold; a slow default rate
when the rate is not learned, so an unlearned house is advised less, never more, than a learned one.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .const import DEFAULT_OPEN_WINDOW_RATE_PER_H
from .nat_vent_gate import VENT_RATE_SOURCE_DEFAULT, VentRate, hours_to_threshold, resolve_vent_rate

ADVICE_CLOSE = "close_before_bed"
ADVICE_STAYS_ABOVE = "stays_above_floor"
ADVICE_COOLING_NEEDED = "cooling_needed"
ADVICE_NO_DATA = "no_data"

# The nat-vent start veto while the advice holds (Issue #1876, owner decision 2026-12-10): a window-cooling session
# and a "close the windows" push must not coexist: no session (idle or fan) starts while the advice says close up.
VETO_BEDTIME_CLOSE_WINDOWS = "bedtime_close_windows"


def open_window_rate(model: Mapping[str, Any] | None) -> VentRate:
    """The windows-only venting rate (Issue #1876): the learned ``k_vent_window``, else
    ``DEFAULT_OPEN_WINDOW_RATE_PER_H``. Read through the one rate resolver (``resolve_vent_rate``) with only the window
    rate offered, so the fan rate (about 4x faster) never stands in for open windows with the fan off."""
    rate = resolve_vent_rate({"k_vent_window": (model or {}).get("k_vent_window")})
    if rate.source == VENT_RATE_SOURCE_DEFAULT:
        return VentRate(per_h=DEFAULT_OPEN_WINDOW_RATE_PER_H, source=VENT_RATE_SOURCE_DEFAULT)
    return rate


def cooling_still_needed(
    *,
    bedroom_f: float | None,
    comfort_heat: float,
    comfort_cool: float,
    nat_vent_delta: float,
    forecast_max_24h_f: float | None,
) -> bool:
    """Whether the open windows are still doing a cooling job tonight (Issue #1876; the cooling-need permit).

    The room is warmer than the middle of the comfort band, or the next 24 hours reach the whole-house fan's own
    ceiling threshold (``comfort_cool + natural_vent_delta``: a day hot enough that the night's stored coolness is
    worth a cool bedroom). A no-forecast night is judged on the room alone.
    """
    if bedroom_f is not None and bedroom_f > (comfort_heat + comfort_cool) / 2.0:
        return True
    return forecast_max_24h_f is not None and forecast_max_24h_f >= comfort_cool + nat_vent_delta


@dataclass(frozen=True)
class BedtimeWindowInputs:
    bedroom_f: float | None  # the sleep-window comfort sensor now (internal F)
    overnight_low_f: float | None  # the forecast low between now and wake
    hours_to_wake: float
    sleep_floor_f: float  # sleep_heat: the floor in force overnight
    rate: VentRate  # ``open_window_rate()``
    cooling_needed: bool  # ``cooling_still_needed()``


@dataclass(frozen=True)
class BedtimeWindowAdvice:
    outcome: str  # ADVICE_*
    projected_wake_f: float | None = None  # the bedroom at wake with the windows open
    hours_to_floor: float | None = None  # inf when the floor is never reached

    @property
    def close_before_bed(self) -> bool:
        return self.outcome == ADVICE_CLOSE


def projected_temp(*, indoor: float, outdoor: float, rate_per_h: float, hours: float) -> float:
    """Indoor after ``hours`` of Newton cooling toward ``outdoor`` (the forward form of ``hours_to_threshold``)."""
    return outdoor + (indoor - outdoor) * math.exp(-max(rate_per_h, 0.0) * max(hours, 0.0))


def decide_bedtime_window_advice(inputs: BedtimeWindowInputs) -> BedtimeWindowAdvice:
    """Close the windows before bed when, with them open, the bedroom reaches the sleep floor before wake."""
    if inputs.bedroom_f is None or inputs.overnight_low_f is None or inputs.hours_to_wake <= 0:
        return BedtimeWindowAdvice(ADVICE_NO_DATA)
    hours = hours_to_threshold(
        indoor=inputs.bedroom_f,
        outdoor=inputs.overnight_low_f,
        threshold=inputs.sleep_floor_f,
        rate_per_h=inputs.rate.per_h,
    )
    projected = projected_temp(
        indoor=inputs.bedroom_f,
        outdoor=inputs.overnight_low_f,
        rate_per_h=inputs.rate.per_h,
        hours=inputs.hours_to_wake,
    )
    if inputs.cooling_needed:
        return BedtimeWindowAdvice(ADVICE_COOLING_NEEDED, projected, hours)
    if hours < inputs.hours_to_wake:
        return BedtimeWindowAdvice(ADVICE_CLOSE, projected, hours)
    return BedtimeWindowAdvice(ADVICE_STAYS_ABOVE, projected, hours)
