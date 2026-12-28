"""Thermal learning's own bookkeeping: per kind of observation, how many were kept and why the others were not.

Occupant view: the Analysis page and the assistant can say "nothing learned yet, the heating runs were too short"
instead of leaving the reader to guess. Pure: the zone's ``sensor_health`` part passes what was recorded.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Final

from . import ventilation as vent_input
from .const import (
    OBS_TYPE_HVAC_COOL,
    OBS_TYPE_HVAC_HEAT,
    OBS_TYPE_PASSIVE_DECAY,
    OBS_TYPE_SOLAR_GAIN,
    OBS_TYPE_VENT_BYPASS_DECAY,
    OBS_TYPE_VENT_FAN_DECAY,
    OBS_TYPE_VENT_MECH_DECAY,
    OBS_TYPE_VENT_WINDOW_DECAY,
    REJECT_ABANDONED,
    REJECT_CYCLE_EXCLUDED_WINDOW_FAN,
    REJECT_CYCLE_GAP_RESTART,
    REJECT_CYCLE_NO_OFF_EDGE,
    REJECT_CYCLE_SENSOR_SWAP,
    REJECT_CYCLE_SETPOINT_CHANGE,
    REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION,
    REJECT_CYCLE_THERMOSTAT_UNAVAILABLE,
    REJECT_CYCLE_TOO_SHORT,
    REJECT_FAN_ACTIVATED,
    REJECT_HVAC_MODE_SWITCH,
    REJECT_HVAC_UNREPORTED,
    REJECT_INDOOR_UNAVAILABLE,
    REJECT_NEW_SESSION,
    REJECT_NO_INTERIOR_PEAK,
    REJECT_NO_K_PASSIVE,
    REJECT_OLS_BAD_FIT,
    REJECT_OLS_BOUNDS,
    REJECT_OLS_WRONG_SIGN,
    REJECT_SMALL_DELTA,
    REJECT_STRETCH_ENDED,
    REJECT_TOO_FEW_BLOCKS,
    REJECT_TOO_FEW_SAMPLES,
    REJECT_WINDOW_TOO_SHORT,
)

# Issue #1775: observation types whose end is a normal end of a stretch (the chart-log fit runs over it)
STRETCH_OBS_TYPES: Final = (
    OBS_TYPE_PASSIVE_DECAY,
    OBS_TYPE_VENT_WINDOW_DECAY,
    OBS_TYPE_VENT_FAN_DECAY,
    OBS_TYPE_VENT_MECH_DECAY,  # Issue #1914
    OBS_TYPE_VENT_BYPASS_DECAY,
)


def is_stretch_end(obs_type: str, event: Any) -> bool:
    """True for a stored event that is a normal end of a passive/ventilation stretch (Issue #1775).

    ``stretch_ended`` is only written after the chart-log fit ran. Versions before 0.9.106 wrote every end of
    these types as ``abandoned`` with no ``reason`` key, so an ``abandoned`` event WITHOUT that key on a stretch
    type reads as an end too (shown as "ended", not claimed as fitted). A new ``abandoned`` event (it has a
    ``reason``) is a stretch cut short before any fit ran, e.g. HVAC started with too few samples: a real skip."""
    if not isinstance(event, dict):
        return False
    code = event.get("reason_code", REJECT_ABANDONED)
    return code == REJECT_STRETCH_ENDED or (
        obs_type in STRETCH_OBS_TYPES and code == REJECT_ABANDONED and "reason" not in event
    )


def build(
    *,
    thermal_observations: Any,
    rejections: Callable[[str], list[Any]],
    model_cache: Any,
    config: Mapping[str, Any] | None,
    fan_disabled: bool,
    for_display: bool = False,
) -> dict[str, Any]:
    """What was kept and skipped, as a per-obs-type health dict for get_thermal_model().

    Returns a dict keyed by obs_type, each value containing:
      - attempts: committed + total rejections
      - committed: number of successfully committed observations
      - rejections: per-reason-code counts
      - last_rejection: the most recent rejection event dict, or None

    ``for_display=True`` (the dashboard payload and the AI context, Issue #1775) adds ``ended`` per type (normal
    stretch ends, see ``is_stretch_end``), ``skips`` (per-code counts without the ends), ``skipped`` (their
    sum) and ``last_skip`` (the newest event that is not an end, else None), leaves the ends out of ``attempts`` and
    drops the ventilation-fan row when no fan is configured. The default keeps the shape the
    ``thermal_learning_health`` sensor attribute has always had (automations may read it).
    """
    all_obs_types = [
        OBS_TYPE_PASSIVE_DECAY,
        OBS_TYPE_VENT_WINDOW_DECAY,
        OBS_TYPE_VENT_FAN_DECAY,
        OBS_TYPE_SOLAR_GAIN,
        OBS_TYPE_HVAC_HEAT,
        OBS_TYPE_HVAC_COOL,
    ]
    if vent_input.ventilation_configured(config):
        # Issue #1914: only in a zone with a ventilator, so every other zone's shape is unchanged
        all_obs_types[3:3] = [t for t, _k, _m, _f in vent_input.MECH_VENT_TYPES]
    all_reason_codes = [
        REJECT_TOO_FEW_SAMPLES,
        REJECT_TOO_FEW_BLOCKS,
        REJECT_SMALL_DELTA,
        REJECT_OLS_BAD_FIT,
        REJECT_OLS_WRONG_SIGN,
        REJECT_OLS_BOUNDS,
        REJECT_ABANDONED,
        REJECT_INDOOR_UNAVAILABLE,
        REJECT_WINDOW_TOO_SHORT,
        REJECT_NO_INTERIOR_PEAK,
        REJECT_NO_K_PASSIVE,
        REJECT_CYCLE_TOO_SHORT,
        REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION,
        REJECT_CYCLE_EXCLUDED_WINDOW_FAN,
        REJECT_CYCLE_SETPOINT_CHANGE,
        REJECT_CYCLE_GAP_RESTART,
        REJECT_CYCLE_THERMOSTAT_UNAVAILABLE,
        REJECT_NEW_SESSION,
        REJECT_FAN_ACTIVATED,
        REJECT_HVAC_MODE_SWITCH,
        REJECT_HVAC_UNREPORTED,
        REJECT_CYCLE_NO_OFF_EDGE,
        REJECT_CYCLE_SENSOR_SWAP,
    ]
    if for_display:
        all_reason_codes.append(REJECT_STRETCH_ENDED)  # the sensor attribute keeps its old set of codes
    _hvac_mode_to_obs_type: dict[Any, str] = {  # Any keys: looked up with whatever a stored observation holds
        "passive": OBS_TYPE_PASSIVE_DECAY,
        "vent_window": OBS_TYPE_VENT_WINDOW_DECAY,
        "vent_fan": OBS_TYPE_VENT_FAN_DECAY,
        "vent_mech": OBS_TYPE_VENT_MECH_DECAY,  # Issue #1914
        "vent_bypass": OBS_TYPE_VENT_BYPASS_DECAY,
        "solar": OBS_TYPE_SOLAR_GAIN,
        "heat": OBS_TYPE_HVAC_HEAT,
        "cool": OBS_TYPE_HVAC_COOL,
    }
    health: dict[str, Any] = {}
    for obs_type in all_obs_types:
        if obs_type == OBS_TYPE_VENT_FAN_DECAY and fan_disabled:
            continue  # Issue #1775: no fan configured, so there is nothing to learn about it
        events = rejections(obs_type)
        rejection_counts: dict[str, int] = {rc: 0 for rc in all_reason_codes}
        for ev in events:
            rc = ev.get("reason_code", REJECT_ABANDONED)
            if rc in rejection_counts:
                rejection_counts[rc] += 1
        last = events[-1] if events else None
        committed = (
            sum(
                1
                for o in thermal_observations
                if isinstance(o, dict) and _hvac_mode_to_obs_type.get(o.get("hvac_mode")) == obs_type
            )
            if isinstance(thermal_observations, list)
            else 0
        )
        health[obs_type] = {
            "attempts": committed + sum(rejection_counts.values()),
            "committed": committed,
            "rejections": rejection_counts,
            "last_rejection": last,
        }
        if for_display:
            # Issue #1775: the one place that decides which stored events are normal stretch ends. The dashboard and
            # the AI context read ``skipped`` / ``skips`` / ``last_skip`` and never re-apply the rule.
            skips: dict[str, int] = {}
            last_skip = None
            ended = 0
            for ev in events:
                if is_stretch_end(obs_type, ev):
                    ended += 1
                    continue
                code = ev.get("reason_code", REJECT_ABANDONED)
                if code in rejection_counts:
                    skips[code] = skips.get(code, 0) + 1
                last_skip = ev
            health[obs_type]["ended"] = ended
            health[obs_type]["attempts"] -= ended
            health[obs_type]["skips"] = skips
            health[obs_type]["skipped"] = sum(skips.values())
            health[obs_type]["last_skip"] = last_skip

    # Issue #1512: the pooled cycle model's current fit per mode (the codes above count what it excluded)
    for _m in ("heat", "cool"):
        _fit = model_cache.get(f"cycle_fit_{_m}") if isinstance(model_cache, dict) else None
        health[f"cycle_fit_{_m}"] = dict(_fit) if isinstance(_fit, dict) else None

    # Per-source observation counts (dual-estimator instrumentation)
    if isinstance(thermal_observations, list):
        health["source_endpoint_count"] = sum(
            1 for o in thermal_observations if isinstance(o, dict) and o.get("source") == "endpoint"
        )
        health["source_block_ols_count"] = sum(
            1 for o in thermal_observations if isinstance(o, dict) and o.get("source") == "block_ols"
        )
    else:
        health["source_endpoint_count"] = 0
        health["source_block_ols_count"] = 0

    return health
