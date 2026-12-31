"""The hourly target band: which temperatures the house is kept between at each hour.

Occupant view: the band the chart draws, with the ramps at wake-up and bedtime, Away, Vacation, a pre-cool, a planned
arrival, "Start early" and the high-cost periods in it. The forecast, the plan and the Comfort Score read the same one.

Pure: everything comes in as arguments. ``target_band_live`` collects them for a running zone.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .arrival_window import arrival_span
from .automation import ComfortBand, apply_tou_peak, arrival_edges, awake_comfort_edges
from .comfort_periods import early_edges
from .const import (
    DEFAULT_SETBACK_COOL,
    DEFAULT_SETBACK_HEAT,
    OCCUPANCY_AWAY,
    OCCUPANCY_HOME,
    OCCUPANCY_VACATION,
)
from .engine_inputs import TouPeak
from .schedule_times import CONF_SLEEP_TIME, CONF_WAKE_TIME, schedule_time, sleep_plan
from .setpoint_combinations import clamp_to_safety, vacation_edges
from .temperature_settings import setting_f as temperature_setting_f


def compute_target_band_schedule(
    hourly_timestamps: list,
    config: dict,
    occupancy_mode: str,
    now: Any,
    thermal_model: dict | None = None,
    classification: Any | None = None,
    pre_cool_trigger_h: float | None = None,
    pre_cool_target: float | None = None,
    tou_precondition_window: tuple[datetime, datetime, float, str] | None = None,
    restore_hold: bool = False,
    tou_peaks: tuple[TouPeak, ...] = (),
    pre_cool_from: datetime | None = None,
    pre_cool_held: tuple[datetime, datetime, float] | None = None,
) -> list[dict]:
    """Compute the dynamic target band (lower/upper) for each hourly timestamp.

    Returns a list of dicts: [{"ts": ISO_str, "lower": float, "upper": float}].

    Logic per timestamp:
    - Away today: flat setback band ``[setback_heat, setback_cool]``.
    - Vacation (any day): deep setback band from setpoint_combinations.vacation_edges()
      (the optional vacation setpoints, else setback ± VACATION_SETBACK_EXTRA; Issue #1347).

    The trend ``setback_modifier`` is deliberately NOT applied to the away/vacation edges (Issue #1076):
    the engine's ``select_comfort_band()`` does not apply it either (dropped by #249 P3), and this chart
    must show what the thermostat actually holds. The modifier is consumed only by pre-cool
    (``pre_cool_target``, passed in by the caller).
    - Home/guest or future days when away: wake/sleep schedule with ramps.
      Wake ramp: 2h linear interpolation from sleep setback → comfort band.
      Sleep ramp: 1h linear interpolation from comfort band → sleep setback.

    Night-owl schedules (sleep_time < wake_time across midnight) are handled by
    normalising sleep_h += 24 and h += 24 when h < wake_h, keeping comparisons
    in chronological order.

    The sleep edges are the zone's Sleep Heating / Sleep Cooling temperatures, with the same defaults the
    engine's select_comfort_band() arms, never clamped to the away setback, even when sleep heat is below away
    heat or sleep cool above away cool (Issue #1366, closing the #1089 divergence). ``thermal_model`` is not
    read (Issue #2058 removed the learned setback depth); it is kept so callers need not change.

    ``tou_precondition_window`` (Issue #786): ``(window_start, window_end, target, mode)``
    — when a timestamp falls in ``[window_start, window_end)``, the resolved TOU banking
    target overrides ``lower`` (mode="cool", banking toward the floor) or ``upper``
    (mode="heat", banking toward the ceiling), applied as the final step after whichever
    branch above computed the base band — an additive override layer, same shape as the
    existing ``pre_cool_target`` mechanism. This guards the rare case where the
    pre-conditioning window overlaps a wake/sleep ramp transition, where the base band's
    computed value would otherwise not exactly match the commanded setpoint (mandatory
    Chart Coverage rule — the chart must never show a band conflicting with what the
    engine actually commands).

    ``restore_hold`` (Issue #1050, #1048 change 18): an arrival-home comfort restore is being
    HELD by the engine (manual override, unconfirmed change, door pause or open window), so
    the thermostat is still on the away setback. Home timestamps today that are not after
    ``now`` then show the setback band, so the chart never claims comfort the engine is not
    commanding. Later hours show the normal schedule (the hold is expected to clear).

    ``tou_peaks`` (Issue #1984, part B): the "Lower" high-cost periods ahead (``scheduler.peak_windows``). A
    timestamp inside one gets the engine's own adjustment (``automation.apply_tou_peak``, the same call
    ``select_comfort_band()`` makes), before the safety clamp: the band the thermostat holds during the period, so the
    prediction curve and the Comfort Score (which read this band) follow the savings the occupant chose.

    ``pre_cool_trigger_h`` is a clock time, so on its own it matches every night. ``pre_cool_from`` is the instant of
    that trigger: no earlier hour gets the dip. ``pre_cool_held`` (``(since, wake, ceiling)``) is the pre-cool the
    thermostat holds now, drawn for the rest of tonight whatever the next night will do.
    """
    from .coordinator import _parse_time  # noqa: PLC0415 - the forecast functions there use it too

    setback_heat = float(config.get("setback_heat", DEFAULT_SETBACK_HEAT))
    setback_cool = float(config.get("setback_cool", DEFAULT_SETBACK_COOL))
    sleep_heat = temperature_setting_f(config, "sleep_heat")
    sleep_cool = temperature_setting_f(config, "sleep_cool")
    # Issue #1087: the awake edges the thermostat is armed with (widened by aggressive savings) -- the
    # chart's wake/sleep ramps interpolate to/from THESE, not the plain comfort edges.
    # Issue #2004: read per timestamp, so a comfort period shows for exactly its hours.
    _savings = bool(config.get("aggressive_savings", False))

    # Issue #1076: the away/vacation setback edges are the raw config values, exactly what the engine's
    # select_comfort_band() commands -- no trend setback_modifier (see docstring).

    wake_time = _parse_time(schedule_time(config, CONF_WAKE_TIME, "06:30"))
    sleep_time_cfg = _parse_time(schedule_time(config, CONF_SLEEP_TIME, "22:30"))
    wake_h = wake_time.hour + wake_time.minute / 60.0
    sleep_h = sleep_time_cfg.hour + sleep_time_cfg.minute / 60.0
    wake_ramp_h = 2.0
    sleep_ramp_h = 1.0

    # I6: midnight wraparound — night-owl schedules where sleep < wake (e.g. sleep=01:00, wake=09:00)
    night_owl = wake_h > sleep_h
    if night_owl:
        sleep_h += 24  # normalise to a > wake_h value (e.g. 1 → 25)

    now_date = now.date() if hasattr(now, "date") else None
    plan = sleep_plan(config)  # Issue #2008: each date's own wake-up and bedtime

    def _pre_cool_ceiling(at: datetime, past_trigger_clock: bool) -> float | None:
        """The pre-cool ceiling in force or planned at ``at`` (a sleep-band hour), else None."""

        def _like(edge: datetime) -> datetime:
            return edge if at.tzinfo is not None else dt_util.as_local(edge).replace(tzinfo=None)

        if pre_cool_held is not None and _like(pre_cool_held[0]) <= at < _like(pre_cool_held[1]):
            return pre_cool_held[2]
        if pre_cool_target is None or not past_trigger_clock:
            return None
        return pre_cool_target if pre_cool_from is None or at >= _like(pre_cool_from) else None

    result = []
    for ts in hourly_timestamps:
        if ts is None:
            continue
        ts_date = ts.date() if hasattr(ts, "date") else None

        # I5: vacation applies setback to ALL days (not just today); away only applies to today
        arriving = arrival_span(config, ts) if occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION) else None
        if arriving is not None:  # Issue #1981: kept as if somebody were home
            lower, upper = arrival_edges(config, arriving, ts)
        elif occupancy_mode == OCCUPANCY_VACATION:
            lower, upper = vacation_edges(config)  # Issue #1347: same resolver as the engine
        elif ts_date == now_date and (occupancy_mode == OCCUPANCY_AWAY or (restore_hold and ts <= now)):
            lower = setback_heat
            upper = setback_cool
        elif plan is not None:
            share = plan.awake_share(ts, wake_ramp_h, sleep_ramp_h)
            awake_heat, awake_cool = awake_comfort_edges(config, aggressive_savings=_savings, at=ts)
            lower = sleep_heat + share * (awake_heat - sleep_heat)
            upper = sleep_cool + share * (awake_cool - sleep_cool)
            if share == 0.0:
                dip = _pre_cool_ceiling(
                    ts, pre_cool_trigger_h is not None and plan.in_sleep_past(ts, pre_cool_trigger_h)
                )
                upper = dip if dip is not None else upper
        else:
            # Home/guest schedule (or future days when away)
            h = ts.hour + ts.minute / 60.0
            awake_heat, awake_cool = awake_comfort_edges(config, aggressive_savings=_savings, at=ts)
            # I6: normalise h for night-owl schedules
            h_n = h + 24 if (night_owl and h < wake_h) else h

            if h_n < wake_h:
                # Pre-wake: sleep band; apply pre-cool ceiling from trigger time onward
                lower = sleep_heat
                dip = _pre_cool_ceiling(ts, pre_cool_trigger_h is not None and h_n >= pre_cool_trigger_h)
                upper = dip if dip is not None else sleep_cool
            elif h_n < wake_h + wake_ramp_h:
                # Wake ramp: interpolate toward comfort
                frac = (h_n - wake_h) / wake_ramp_h
                lower = sleep_heat + frac * (awake_heat - sleep_heat)
                upper = sleep_cool + frac * (awake_cool - sleep_cool)
            elif h_n < sleep_h:
                # Awake: comfort band (Issue #1087: incl. the aggressive-savings margin)
                lower = awake_heat
                upper = awake_cool
            elif h_n < sleep_h + sleep_ramp_h:
                # Sleep ramp: interpolate toward sleep setback
                frac = (h_n - sleep_h) / sleep_ramp_h
                lower = awake_heat + frac * (sleep_heat - awake_heat)
                upper = awake_cool + frac * (sleep_cool - awake_cool)
            else:
                # Post-sleep: sleep band; apply pre-cool ceiling from trigger time onward
                lower = sleep_heat
                dip = _pre_cool_ceiling(ts, pre_cool_trigger_h is not None and h_n >= pre_cool_trigger_h)
                upper = dip if dip is not None else sleep_cool

        # Issues #2004 / #2008: a planned or running "Start early", as select_comfort_band() applies it.
        if not (restore_hold and ts <= now):
            lower, upper = early_edges(config, ts, lower, upper, ramp=timedelta(hours=wake_ramp_h))

        # Issue #1984 (part B): a Lower / Off high-cost period covering this hour, as select_comfort_band() applies it.
        for _peak in tou_peaks:
            if _peak.covers(ts):
                _occ = occupancy_mode if occupancy_mode == OCCUPANCY_VACATION or ts_date == now_date else OCCUPANCY_HOME
                _occ = _occ if arriving is None else OCCUPANCY_HOME
                _peak_band = apply_tou_peak(
                    ComfortBand(floor=lower, ceiling=upper, active="floor", reason=""),
                    _peak,
                    day_mode=getattr(classification, "hvac_mode", None),
                    occupancy_mode=_occ,
                    config=config,
                )
                lower, upper = _peak_band.floor, _peak_band.ceiling
                break

        # Issue #1983: the lowest / highest safe temperatures the occupant set bound the band, as the engine's
        # select_comfort_band() arms it (a no-op when unset).
        lower, upper = clamp_to_safety(lower, upper, config)

        # Issue #786: TOU pre-conditioning override — additive, applied after whichever
        # branch above computed the base band (see docstring).
        if tou_precondition_window is not None:
            _window_start, _window_end, _tou_target, _tou_mode = tou_precondition_window
            if _window_start <= ts < _window_end:
                if _tou_mode == "cool":
                    lower = _tou_target
                elif _tou_mode == "heat":
                    upper = _tou_target

        result.append({"ts": ts.isoformat(), "lower": round(lower, 1), "upper": round(upper, 1)})

    return result


def band_entry_at(schedule: list[dict], now: datetime) -> dict:
    """The band-schedule entry in force at ``now``: the latest ``ts`` at or before ``now``, else the first entry.

    Shared by ``TargetBandLive.edges_now()`` (chart_log ``lower``/``upper``) and
    ``ChartLive._hold_now()`` (``hold_lower``/``hold_upper``, Issue #1406) so both read the same bucket.
    ``schedule`` must be non-empty.
    """
    best: tuple[datetime, dict] | None = None
    for entry in schedule:
        ts_str = entry.get("ts")
        if not ts_str:
            continue
        try:
            ts_dt = datetime.fromisoformat(ts_str)
            ts_dt = dt_util.as_local(ts_dt) if ts_dt.tzinfo else ts_dt
        except ValueError, TypeError:
            continue
        if ts_dt <= now and (best is None or ts_dt > best[0]):
            best = (ts_dt, entry)
    return best[1] if best is not None else schedule[0]
