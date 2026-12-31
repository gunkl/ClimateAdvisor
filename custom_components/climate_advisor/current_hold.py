"""What the house is held to right now, and the sentence every surface quotes about it (Issue #1404).

``CurrentHold`` is assembled live by ``TargetBandLive.current_hold()``; the wording and the thresholds in force
(``active_thresholds_for``) are here. Nothing is commanded from this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from . import emitter_limiter as el
from . import i18n
from .comfort_band import (
    BAND_CONTEXT_AWAY,
    BAND_CONTEXT_COMFORT,
    BAND_CONTEXT_LINKED_ZONE,
    BAND_CONTEXT_SAFETY_HOLD,
    BAND_CONTEXT_SLEEP,
    BAND_CONTEXT_TOU_EXPANSION,
    BAND_CONTEXT_VACATION,
    BAND_CONTEXTS,
    TOU_PEAK_BAND_CONTEXTS,
    ComfortBand,
    clamp_band_to_safety,
    fallback_edges_without_classification,
    resolve_active_band,
)
from .const import OCCUPANCY_VACATION
from .engine_inputs import TOU_PEAK_NONE
from .record_text import _R
from .safety_hold import HOLD_AWAY_OFF, HOLD_LINKED, HOLD_PEAK_OFF, SafetyHold
from .schedule_times import _in_sleep_window
from .temperature import from_fahrenheit

# ── Issue #1404: the hold every surface quotes ──────────────────────────────────────────────────────────────────────
# Occupant view: while the house pre-cools or pre-heats for a time-of-use high-cost period (a "bank"), the thermostat
# is told the bank target, not the schedule band. Status, the briefing, Next Action, Next Automation, Next 24 hours,
# the reading cards and the chart all quote ONE answer, built here (pure) and assembled live by
# ``TargetBandLive.current_hold()``. DISPLAY ONLY: no decision path reads it; ``_resolved_comfort_band()``
# stays the schedule band every restore, adoption and offset cap resolves against.

# Not in BAND_CONTEXTS (the select_comfort_band() contexts): a bank is laid over the schedule band by the display
# resolver, never chosen by the band selector.
BAND_CONTEXT_TOU_BANK = "tou_bank"
DISPLAY_BAND_CONTEXTS: tuple[str, ...] = (*BAND_CONTEXTS, BAND_CONTEXT_TOU_BANK)


@dataclass(frozen=True)
class TouBankHold:
    """A time-of-use bank that owns the thermostat right now (internal °F)."""

    target: float  # what the thermostat is told
    mode: str  # "cool" (pre-cool) | "heat" (pre-heat)
    ends: datetime  # the high-cost period's start: the bank ends and the schedule band returns
    schedule_id: str | None = None
    period_end: datetime | None = None  # the high-cost period's own end (away/vacation widening), when known


@dataclass(frozen=True)
class CurrentHold:
    """What the house is held to now (Issue #1404).

    ``band`` is the hold (the bank band while banking, else the schedule band); ``schedule_band`` the home / sleep /
    Away / Vacation band underneath; ``after_band`` the band in force when the bank ends (``bank.ends``), which for
    Away/Vacation is the setback band widened for the high-cost period.
    """

    band: ComfortBand
    schedule_band: ComfortBand
    bank: TouBankHold | None = None
    after_band: ComfortBand | None = None
    occupancy_mode: str = "home"
    # The family the thermostat is armed in now ("heat" / "cool"), when known: the bank's mode while banking, else
    # (occupied and awake) the comfort-edge selector's last resolved family, which can differ from the day's mode
    # (e.g. heat 68 F at the floor right after a cool bank ends). None = use the day's mode.
    family: str | None = None
    # Issue #1545: a fireplace burns and someone is home: ``band`` is the fire hold (the Away range, heating its
    # active edge). Never together with a bank (banks are blocked while the fire burns).
    fireplace: bool = False
    # Issue #1986: what the zone does for the zones it is linked with, as (message key, parameters)
    linked: tuple[str, dict[str, Any]] | None = None
    # Issue #1985: the edges held at the safety limits now (``AutomationEngine.safety_hold_now``), so every surface
    # that quotes the hold reads one answer; None: no hold.
    safety_hold: SafetyHold | None = None


def tou_bank_band(schedule: ComfortBand, target: float, mode: str) -> ComfortBand:
    """The band a bank holds (pure): the edge for the bank's mode IS the target the thermostat is told.

    Pre-cool: ceiling = target (the AC runs above it); pre-heat: floor = target. The other edge stays the schedule's,
    moved only as far as needed to keep floor <= ceiling (a sleep-destination bank can aim past it).
    """
    target = float(target)
    if mode == "cool":
        return ComfortBand(
            floor=min(schedule.floor, target),
            ceiling=target,
            active="ceiling",
            reason=_R("reason_tou_pre_cool", target=f"{target:.1f}"),
            context=BAND_CONTEXT_TOU_BANK,
        )
    return ComfortBand(
        floor=target,
        ceiling=max(schedule.ceiling, target),
        active="floor",
        reason=_R("reason_tou_pre_heat", target=f"{target:.1f}"),
        context=BAND_CONTEXT_TOU_BANK,
    )


def hold_band_label_msg(band: ComfortBand, occupancy_mode: str) -> i18n.Msg:
    """The band's name as a message: comfort band / sleep band / Away band / Vacation band (pure)."""
    ctx = getattr(band, "context", "")
    if ctx == BAND_CONTEXT_SAFETY_HOLD:
        return i18n.Msg("status.hold.band_safety")  # Issue #1985
    if ctx == BAND_CONTEXT_LINKED_ZONE:
        return i18n.Msg("status.hold.band_linked")  # Issue #1986
    if ctx in TOU_PEAK_BAND_CONTEXTS:
        return i18n.Msg("status.hold.band_tou_peak")  # Issue #1984: the band lowered for a high-cost period
    if ctx == BAND_CONTEXT_VACATION or (ctx == BAND_CONTEXT_TOU_EXPANSION and occupancy_mode == OCCUPANCY_VACATION):
        return i18n.Msg("status.hold.band_vacation")
    if ctx in (BAND_CONTEXT_AWAY, BAND_CONTEXT_TOU_EXPANSION):
        return i18n.Msg("status.hold.band_away")
    if ctx == BAND_CONTEXT_SLEEP:
        return i18n.Msg("status.hold.band_sleep")
    return i18n.Msg("status.hold.band_comfort")


def hold_band_label(band: ComfortBand, occupancy_mode: str) -> str:
    """'comfort band' / 'sleep band' / 'Away band' / 'Vacation band' for a schedule band (pure; English)."""
    return i18n.render_en(hold_band_label_msg(band, occupancy_mode))


def _hold_band_range_msg(band: ComfortBand, unit: str) -> i18n.Msg:
    """'60–80°F' as a message (display unit, whole degrees; the unit symbol follows the upper edge only)."""
    lo = int(f"{from_fahrenheit(band.floor, unit):.0f}")
    return i18n.Msg("status.hold.range", lo=lo, hi=i18n.Temp(band.ceiling, unit))


def _hold_band_text(band: ComfortBand, unit: str) -> str:
    """'60–80°F' (display unit, whole degrees; English)."""
    return i18n.render_en(_hold_band_range_msg(band, unit))


def _hold_clock(at: datetime) -> str:
    return i18n.format_time(dt_util.as_local(at), "en")


def hold_after_msg(hold: CurrentHold, unit: str) -> i18n.Msg | None:
    """What follows the bank, as a message: 'the Away band widened to 60–83°F until 9:00 PM' with a high-cost
    widening (the Away/Vacation default), 'back to the Away band 60–80°F' without one, 'back to the comfort band
    68–76°F' at home. None without a bank."""
    if hold.bank is None:
        return None
    after = hold.after_band or hold.schedule_band
    label = hold_band_label_msg(after, hold.occupancy_mode)
    range_msg = _hold_band_range_msg(after, unit)
    if getattr(after, "context", "") == BAND_CONTEXT_TOU_EXPANSION:
        if hold.bank.period_end is not None:
            return i18n.Msg(
                "status.hold.after_widened_until",
                label=label,
                range=range_msg,
                until=i18n.Time(dt_util.as_local(hold.bank.period_end)),
            )
        return i18n.Msg("status.hold.after_widened", label=label, range=range_msg)
    return i18n.Msg("status.hold.after_back", label=label, range=range_msg)


def hold_after_text(hold: CurrentHold, unit: str) -> str:
    """What follows the bank (pure, English): 'the Away band widened to 60–83°F until 9:00 PM' ... '' without a bank."""
    msg = hold_after_msg(hold, unit)
    return i18n.render_en(msg) if msg is not None else ""


def hold_sentence_msg(hold: CurrentHold | None, unit: str, *, lowercase: bool = False) -> i18n.Msg | None:
    """The one bank sentence every surface quotes, as a message, or None when no bank owns the thermostat.

    'Pre-cooling to 77°F until the 4:15 PM high-cost period, then the Away band widened to 60–83°F until 9:00 PM'
    (home: '..., then back to the comfort band 68–76°F'). ``lowercase`` is the variant that starts mid-sentence (the
    Status card line), its own catalog message so each language lowercases correctly.
    """
    if hold is not None and hold.bank is None and hold.fireplace:
        # Issue #1545: the fireplace hold, the same sentence on every surface
        return i18n.Msg(
            "status.hold.fireplace_lc" if lowercase else "status.hold.fireplace",
            heat=i18n.Temp(hold.band.floor, unit),
        )
    if hold is None or hold.bank is None:
        return None
    return i18n.Msg(
        "status.hold.sentence_lc" if lowercase else "status.hold.sentence",
        mode=hold.bank.mode,
        target=i18n.Temp(hold.bank.target, unit),
        ends=i18n.Time(dt_util.as_local(hold.bank.ends)),
        after=hold_after_msg(hold, unit),
    )


def linked_sentence_msg(note: tuple[str, dict[str, Any]], *, lowercase: bool = False) -> i18n.Msg:
    """What a zone does for the zones it is linked with (Issue #1986). Only one sentence starts with a common word;
    the others start with a zone's name and need no mid-sentence variant."""
    key, params = note
    if lowercase and key == "status.hold.linked_rooms_heat":
        key = "status.hold.linked_rooms_heat_lc"
    return i18n.Msg(key, **params)


def safety_hold_sentence_msg(hold: CurrentHold | None, unit: str, *, lowercase: bool = False) -> i18n.Msg | None:
    """The sentence every surface quotes while a thermostat set to Off while nobody is home is held at the safety
    limits instead (Issue #1985), or None: 'Heating held at the safety minimum, 50°F, while nobody is home' (cooling,
    both). Only without a bank or a fire hold (those own the sentence then).

    Issue #1984 (part C): a hold that is only a high-cost period's set to Off has its own variant, worded by the edge
    the thermostat is armed on: 'Heating off for the high-cost period, down to the lowest safe temperature, 61°F'
    (cooling: up to the highest)."""
    if hold is None or hold.bank is not None or hold.fireplace:
        return None
    held = hold.safety_hold
    if hold.linked is not None and (held is None or held.reasons in ((), (HOLD_LINKED,))):
        return linked_sentence_msg(hold.linked, lowercase=lowercase)
    if held is None or not held.any:
        return None
    band = hold.band
    if HOLD_AWAY_OFF not in held.reasons:
        if HOLD_PEAK_OFF not in held.reasons:
            return None
        if band.active == "ceiling":
            key = "status.hold.peak_off_cool_lc" if lowercase else "status.hold.peak_off_cool"
            return i18n.Msg(key, cool=i18n.Temp(band.ceiling, unit))
        key = "status.hold.peak_off_heat_lc" if lowercase else "status.hold.peak_off_heat"
        return i18n.Msg(key, heat=i18n.Temp(band.floor, unit))
    if held.run is not None:  # restarted past a safe temperature: one run, then off again
        return i18n.Msg(
            "status.hold.restart_run",
            side=held.run.side,
            target=i18n.Temp(held.run.target_f, unit),
            stop=i18n.Temp(held.run.stop_f, unit),
        )
    if held.heat and held.cool:
        key = "status.hold.safety_both_lc" if lowercase else "status.hold.safety_both"
        return i18n.Msg(key, range=_hold_band_range_msg(band, unit))
    if held.heat:
        key = "status.hold.safety_heat_lc" if lowercase else "status.hold.safety_heat"
        return i18n.Msg(key, heat=i18n.Temp(band.floor, unit))
    key = "status.hold.safety_cool_lc" if lowercase else "status.hold.safety_cool"
    return i18n.Msg(key, cool=i18n.Temp(band.ceiling, unit))


def hold_sentence(hold: CurrentHold | None, unit: str) -> str | None:
    """The one bank sentence every surface quotes (pure, English), or None when no bank owns the thermostat."""
    msg = hold_sentence_msg(hold, unit)
    return i18n.render_en(msg) if msg is not None else None


def _engine_safety_hold(ae: Any, now: datetime | None = None) -> SafetyHold | None:
    """``ae.safety_hold_now(now)`` when ``ae`` is an engine that has it, else None (a stub, a partly built engine)."""
    fn = getattr(ae, "safety_hold_now", None) if ae is not None else None
    if not callable(fn):
        return None
    hold = fn(now)
    return hold if isinstance(hold, SafetyHold) else None


def active_thresholds_for(coordinator: Any, now: datetime | None = None) -> dict[str, Any]:
    """The heat and cool thresholds in force right now for one zone, in °F (Issue #1345).

    The ONE assembly behind the status API's ``ca_target_heat`` / ``ca_target_cool`` and the
    Heat / Cool Threshold sensors, so they can never disagree: heat = the band floor and cool =
    the band ceiling of ONE ``resolve_active_band()`` call (sleep window, Prefer Savings and the
    TOU away/vacation expansion included). Neither edge is resolved on a path of its own.

    Returns ``{"heat", "cool", "context", "provisional"}``. Before the first classification
    (right after a restart) the edges are the display-only ``fallback_edges_without_classification()``
    placeholder, ``context`` is "sleep" or "comfort" by the clock, and ``provisional`` is True:
    nothing is armed with them yet.
    """
    if now is None:
        now = dt_util.now()
    config = coordinator.config
    classification = coordinator.current_classification
    if classification is not None:
        # Issue #1404: while a time-of-use bank owns the setpoint the thermostat is told the bank target, so the
        # thresholds quote it (the shared display resolver, target_band.current_hold()). No bank: unchanged below.
        _hold_fn = getattr(getattr(coordinator, "target_band", None), "current_hold", None)
        _current = _hold_fn(now) if callable(_hold_fn) else None
        if isinstance(_current, CurrentHold) and (_current.bank is not None or _current.fireplace):
            # Issue #1545: the fireplace hold is what the thermostat is told too
            _b = _current.band
            return {"heat": _b.floor, "cool": _b.ceiling, "context": _b.context, "provisional": False}
        ae = coordinator.automation_engine
        band = resolve_active_band(
            classification,
            config,
            occupancy_mode=coordinator._occupancy_mode,
            now=now,
            tou_expansion_f=(ae._active_tou_av_window().expansion_f if ae is not None else 0.0),
            stopped_early=ae is not None and ae.radiator.stop_early_active(now) is True,
            safety_hold=_engine_safety_hold(ae, now),  # Issue #1985
            tou_peak=ae._active_tou_peak(now) if ae is not None else TOU_PEAK_NONE,  # Issue #1984
        )
        # Issue #1371: a held overnight pre-cool is what the thermostat is armed with, so the status API and the
        # threshold sensors quote it (the same substitution apply_classification() makes).
        _hold = getattr(ae, "_hold_pre_cool_band", None) if ae is not None else None
        if callable(_hold):
            _held = _hold(band)
            if isinstance(_held, ComfortBand):
                band = clamp_band_to_safety(_held, config)  # Issue #1983: as _apply_comfort_band() writes it
        out: dict[str, Any] = {"heat": band.floor, "cool": band.ceiling, "context": band.context, "provisional": False}
        # Issue #1983: which edge the occupant's lowest / highest safe temperature holds (only while it does).
        if band.floor_at_safety:
            out["heat_at_safety"] = True
        if band.ceiling_at_safety:
            out["cool_at_safety"] = True
        # Issue #1956 (Radiant overshoot control on): while the heating is let to coast the heat threshold is the
        # lowered target (also observe-only), so the heating group demand and the user's own hardware follow it.
        _coast_fn = getattr(getattr(ae, "radiator", None), "coast_adjustment_view", None)
        _coast = _coast_fn(now) if callable(_coast_fn) else None
        if isinstance(_coast, dict):
            out["heat"] = float(_coast["heat_f"])
            out["coast_adjusted"] = el.coast_adjusted_attr(_coast)
        return out
    heat, cool = fallback_edges_without_classification(now, config)
    return {
        "heat": heat,
        "cool": cool,
        "context": BAND_CONTEXT_SLEEP if _in_sleep_window(now, config) else BAND_CONTEXT_COMFORT,
        "provisional": True,
    }
