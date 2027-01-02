"""The radiator / underfloor model: the pure halves of its wiring (Issue #1775, phases 2 and 3).

Occupant view: for a zone whose ``heating_system`` is radiators or underfloor, Climate Advisor learns a model of how
slowly that heat reaches the room, in the background, and keeps score of how well it predicts. Until the occupant picks
it as the prediction engine (Settings -> Prediction engine, phase 3) nothing the occupant sees or feels changes: no
decision, setpoint, Status number or chart line reads the model. An error here is caught by the coordinator and only
logged. A forced-air zone (the default) runs and stores nothing.

This module holds no state and touches no Home Assistant objects, so every function is safe to run in an executor thread
or a worker process. ``EmitterLive`` (emitter_live.py) owns scheduling and the stored files
(``emitter_archive``); the scores are ``emitter_scores``. Spec: ``docs/predictor-emitter-spec.md``.

* ``run_fit_job``   - chart log + forecast archive snapshots -> ``predictor_emitter.fit`` -> model dict (worker job).
* ``run_cycle``     - advance the two filters, then ``predict`` the next day for the reading Climate Advisor uses.
* ``model_summary`` - what the Debug tab shows.

It reuses ``v4_shadow``'s job plumbing (payload windowing, timezone and snapshot encoding), so a fit sees exactly the
rows and forecasts a v4 fit sees on the same night.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from . import heater_power, predictor_emitter, real_sun, v4_shadow
from .const import (
    DEFAULT_HEATING_SYSTEM,
    HEATING_SYSTEM_UNDERFLOOR,
)
from .predictor_v4 import CA_NODE, SleepLoop, V4Input, V4Sample, samples_from_chart_log

_LOGGER = logging.getLogger(__name__)

#: The label shown next to v4's in the Debug tab (the engine id is ``predictor_emitter.EMITTER_ENGINE_ID``).
SHADOW_LABEL = f"{predictor_emitter.EMITTER_ENGINE_LABEL} (shadow)"

#: The fit's look-ahead (hours): the longest lead the promotion criteria score (1, 4 and 12 h).
FIT_HORIZON_H = 12


def tau_bounds(heating_system: str | None) -> tuple[float, float]:
    """The ``tau_e`` bounds: underfloor (and storage) may be slow (up to 8 h), radiators and room heaters up to 3 h."""
    if heating_system == HEATING_SYSTEM_UNDERFLOOR:
        return predictor_emitter.TAU_E_BOUNDS_SLOW
    return predictor_emitter.TAU_E_BOUNDS


def tau_starts(heating_system: str | None) -> tuple[float, float]:
    """The two ``tau_e`` start values of the fit (the emitter type's prior, Issue #1775 phase 4a): radiators
    (0.5 h, 2 h), underfloor (2 h, 5 h), so a slow floor starts in the hours range it lives in, inside its bounds."""
    if heating_system == HEATING_SYSTEM_UNDERFLOOR:
        return predictor_emitter.TAU_E_STARTS_SLOW
    return predictor_emitter.TAU_E_STARTS


# ---------------------------------------------------------------------------
# Fit
# ---------------------------------------------------------------------------


def fit_job_payload(
    *,
    chart_entries: Sequence[Mapping[str, Any]],
    snapshots_fn: Any,
    tz: tzinfo,
    now: datetime,
    heating_system: str,
    primary_aliases: Sequence[str] = (),
    sleep_window: Sequence[Any] | None = None,
    train_days: float | None = None,
    raw_snapshots_fn: Any = None,
    chart_window_fn: Any = None,
    previous_fit: Any = None,
) -> dict[str, Any]:
    """The JSON payload of :func:`run_fit_job`: :func:`run_fit`'s arguments, callables as data.

    Runs in the EXECUTOR, never on the event loop (it windows the chart rows and reads the forecast archive), exactly
    like ``v4_shadow.fit_job_payload``, whose helpers it uses: the same rows and snapshots, so the emitter fit and the
    v4 fit of one night train on the same history."""
    entries = list(chart_entries)
    if train_days:
        entries = v4_shadow.window_chart_rows(entries, now, train_days, chart_window_fn)
    return {
        "chart_entries": entries,
        **v4_shadow.snapshot_payload(
            snapshots_fn, raw_snapshots_fn, v4_shadow.fit_snapshot_window(now, train_days), "emitter fit"
        ),
        "tz": v4_shadow.encode_tz(tz, now),
        "home": real_sun.encode_home(entries),
        "now": now.isoformat(),
        "heating_system": heating_system,
        "primary_aliases": list(primary_aliases),
        "sleep_window": v4_shadow.jsonable_window(sleep_window),
        "train_days": train_days,
        "previous_fit": real_sun.sun_record(previous_fit),
    }


def run_fit_job(payload: Mapping[str, Any]) -> list[Any]:
    """:func:`run_fit` from JSON data only (the worker process calls this). Returns ``[model_dict, seconds, line]``.

    ``run_fit`` is resolved at call time, so a monkeypatch of it holds."""
    tz, now, snapshots_fn = v4_shadow.job_clock_and_archive(payload)
    out = run_fit(
        chart_entries=payload.get("chart_entries") or [],
        snapshots_fn=snapshots_fn,
        tz=tz,
        now=now,
        heating_system=str(payload.get("heating_system") or DEFAULT_HEATING_SYSTEM),
        primary_aliases=tuple(payload.get("primary_aliases") or ()),
        in_sleep=v4_shadow.sleep_predicate(payload.get("sleep_window")),
        train_days=payload.get("train_days"),
        previous_fit=payload.get("previous_fit"),
    )
    return list(out)


def run_fit(
    *,
    chart_entries: Sequence[Mapping[str, Any]],
    snapshots_fn: Any,
    tz: tzinfo,
    now: datetime,
    heating_system: str,
    primary_aliases: Sequence[str] = (),
    in_sleep: Any = None,
    train_days: float | None = None,
    previous_fit: Any = None,
) -> tuple[dict[str, Any], float, str]:
    """Fit the emitter model on the reading Climate Advisor uses. Blocking and CPU-bound: a worker process only.

    Same history as the v4 fit (``train_days`` of chart rows, the same forecast snapshots); the model's primary node is
    the stitched ``_ca`` reading. Returns ``(model_dict, seconds, summary_line)``. Raises on any failure; the caller
    keeps the previous model."""
    t0 = time.perf_counter()
    snapshots: list[dict[str, Any]] = []
    if snapshots_fn is not None:
        try:
            snapshots = list(snapshots_fn(*v4_shadow.fit_snapshot_window(now, train_days)))
        except Exception:  # noqa: BLE001 - a bad forecast archive degrades the fit to chart-log-only, not to no fit
            _LOGGER.warning("emitter fit: forecast archive unreadable; fitting from the chart log alone", exc_info=True)
            snapshots = []
    entries = list(chart_entries)
    if train_days:
        entries = v4_shadow.rows_in_window(entries, now, train_days)
    timed = heater_power.timed_rows(entries)
    watts = heater_power.levels(timed)  # Issue #2149
    samples = samples_from_chart_log(
        entries,
        tz=tz,
        archive_snapshots=snapshots or None,
        primary=None,
        primary_aliases=tuple(primary_aliases),
        in_sleep=in_sleep,
        heat_ref_w=watts.ref_w if watts is not None else None,
    )
    model = predictor_emitter.fit(
        samples,
        primary=CA_NODE,
        tz=tz,
        now=now,
        horizon_h=FIT_HORIZON_H,
        tau_bounds=tau_bounds(heating_system),
        tau_starts=tau_starts(heating_system),
        previous_fit=previous_fit,
    )
    out = heater_power.with_levels(predictor_emitter.to_dict(model), watts, timed)
    v4_shadow.add_heating_demand_check(out, samples, tz)
    diag = predictor_emitter.emitter_diagnostics(model)
    line = (
        f"confidence={diag['confidence']} tau_e={diag['tau_e_h']}h cost_cut={diag['cost_cut']} "
        f"anchors={(model.fit or {}).get('n_anchors')} {real_sun.describe(model.fit)}"
    )
    return out, time.perf_counter() - t0, line


# ---------------------------------------------------------------------------
# Per-cycle prediction
# ---------------------------------------------------------------------------


def run_cycle(
    *,
    model_dict: Mapping[str, Any],
    now: datetime,
    tz: tzinfo,
    reading: float | None,
    mass_f: float | None,
    emitter_f: float | None,
    steps: int,
    sample_fields: Mapping[str, Any],
    inputs: Sequence[V4Input],
    outdoor_now_f: float | None = None,
    forecast_now_f: float | None = None,
    hvac_action_now: str | None = None,
    run_elapsed_min: float | None = None,
    step_min: int = 15,
    baseline: bool = False,
    ca_sleep_time: str | None = None,
    ca_wake_time: str | None = None,
    sleep_loop: SleepLoop | None = None,
) -> tuple[dict[str, list[tuple[datetime, float]]] | None, float | None, float | None]:
    """Advance the hidden-mass and emitter filters ``steps`` grid steps, then predict. Blocking CPU: use the executor.

    ``baseline=True`` (Issue #1775, phase 3; v4's ``run_cycle(baseline=True)``) predicts the house with NO thermostat
    setpoints and nothing running: "when does the house leave the band on its own?", the question the ceiling guard and
    the nat-vent plan ask of the primary engine. ``sleep_loop`` (with ``ca_sleep_time`` / ``ca_wake_time``, the display
    cycle only) emulates the remote-sensor outer loop in the sleep window, as v4's display forecast does (Issue #1553);
    the baseline never uses it.

    Returns ``(predictions, mass_f, emitter_f)``. ``predictions`` is ``{primary: [(ts, temp_f), ...]}`` or ``None`` when
    the confidence is ``none``, the reading is missing or there is no forecast to predict from (the filters were still
    advanced). A missing reading leaves the filters where they were. Raises ``ValueError`` for a stored model that
    cannot be read; the caller catches it."""
    model = predictor_emitter.from_dict(dict(model_dict))
    if model is None:
        raise ValueError("stored emitter model is not readable (unknown schema or malformed)")
    step = timedelta(minutes=step_min)
    readings: dict[str, float | None] = {model.primary: reading}
    mass, emitter = mass_f, emitter_f
    for i in range(max(0, steps)):
        ts = (now.astimezone(UTC) - step * (steps - 1 - i)).astimezone(now.tzinfo)
        sample = V4Sample(ts=ts, readings=readings, **dict(sample_fields))
        stepped = predictor_emitter.step_mass(model, mass_f=mass, reading=reading)
        mass = stepped if math.isfinite(stepped) else mass
        emitter = predictor_emitter.step_emitter(model, emitter_f=emitter, sample=sample)
    if not inputs:
        return None, mass, emitter
    inputs = list(inputs)
    if baseline:
        inputs = [dataclasses.replace(i, heat_sp_f=None, cool_sp_f=None) for i in inputs]
        hvac_action_now = None  # no HVAC in the baseline: nothing is running
    curve = predictor_emitter.predict(
        model,
        now=now,
        reading=reading,
        mass_f=mass,
        emitter_f=emitter,
        inputs=inputs,
        tz=tz,
        outdoor_now_f=outdoor_now_f,
        forecast_now_f=forecast_now_f,
        hvac_action_now=hvac_action_now,
        run_elapsed_min=run_elapsed_min,
        ca_sleep_time=ca_sleep_time,
        ca_wake_time=ca_wake_time,
        sleep_loop=None if baseline else sleep_loop,
    )
    return ({model.primary: curve} if curve else None), mass, emitter


# ---------------------------------------------------------------------------
# What the Debug tab shows
# ---------------------------------------------------------------------------


# The fit's English reason text -> a stable code the dashboard words in the viewer's language (Issue #1775). The text
# itself stays in the stored model; an unknown text (a future reason) gives no code and the panel shows none.
_REASON_CODES: dict[str, str] = {
    "under 3 days of samples": "under_min_days",
    "too few samples": "under_min_days",
    "too few anchors": "under_min_days",
    "fit diverged": "diverged",
    "non-finite initial cost": "diverged",
    "does not beat no-change at 4 h by 10 %": "no_skill",
    "under 10 days of samples": "under_ok_days",
    "heating not yet observed": "no_heat",
    "too few accepted thermostat starts in heating": "few_starts",
}


def reason_code(reason: str | None) -> str | None:
    """The code for a fit reason text (``under_min_days``, ``diverged``, ``no_skill``, ``under_ok_days``, ``no_heat``,
    ``few_starts``), or None for no reason or one this table does not know (an unexpected
    ``fit failed: ...`` text): the panel then shows no reason rather than English text."""
    if not reason:
        return None
    return _REASON_CODES.get(reason)


def model_summary(model_dict: Mapping[str, Any] | None) -> dict[str, Any]:
    """The stored model in plain fields for the Debug tab; ``has_model`` False for none / unreadable. Never raises.

    Degrees are internal F here; the coordinator converts the ones it shows. ``diagnostics`` is
    ``predictor_emitter.emitter_diagnostics`` (``tau_e_h``, ``confidence``, ``cost_cut``, ``post_stop_rise_min``,
    ``post_stop_runs``); nothing acts on it."""
    empty: dict[str, Any] = {"has_model": False, "confidence": "none", "diagnostics": None}
    if not isinstance(model_dict, Mapping):
        return empty
    try:
        model = predictor_emitter.from_dict(dict(model_dict))
        if model is None:
            return empty
        fit = model.fit or {}
        return {
            "has_model": True,
            "confidence": model.confidence,
            "fitted_at": model.fitted_at,
            "primary": model.primary,
            "span_days": fit.get("span_days"),
            "n_anchors": fit.get("n_anchors"),
            "reason": fit.get("reason") or None,
            "reason_code": reason_code(fit.get("reason")),
            "diagnostics": predictor_emitter.emitter_diagnostics(model),
        }
    except Exception:  # noqa: BLE001 - a debug field must never raise
        _LOGGER.debug("emitter model summary failed", exc_info=True)
        return empty


def display_scores(scores: Mapping[str, Any] | None, delta: Callable[[float], float | None]) -> dict[str, Any] | None:
    """The stored scores (degrees F) with each error converted by ``delta`` for display; ``None`` when there are none.

    ``delta`` converts a temperature DIFFERENCE (``temperature.display_delta`` in the user's unit); the counts and the
    heating-day numbers are unchanged. Never raises: a malformed record reads as no scores."""
    if not isinstance(scores, Mapping):
        return None
    err_keys = ("emitter_mae", "v4_mae", "flat_mae", "delta", "emitter_bias", "v4_bias")

    def conv(row: Any) -> dict[str, Any]:
        src = row if isinstance(row, Mapping) else {}
        out: dict[str, Any] = {"n": int(src.get("n") or 0)}
        if "heating_days" in src:
            out["heating_days"] = int(src.get("heating_days") or 0)
        for k in err_keys:
            v = src.get(k)
            out[k] = (
                delta(float(v)) if isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) else None
            )
        return out

    try:
        leads = scores.get("leads")
        return {
            "at": scores.get("at"),
            "window_days": scores.get("window_days"),
            "heating_days": int(scores.get("heating_days") or 0),
            "min_heating_days": scores.get("min_heating_days"),
            "leads": {k: conv(v) for k, v in (leads.items() if isinstance(leads, Mapping) else [])},
            "post_start": conv(scores.get("post_start")),
            "post_stop": conv(scores.get("post_stop")),
        }
    except Exception:  # noqa: BLE001 - a debug field must never raise
        _LOGGER.debug("emitter display scores failed", exc_info=True)
        return None
