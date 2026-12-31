"""Prediction-engine registry (Issue #1230): one contract per engine, a primary and an optional shadow per zone.

Occupant view: Settings -> Prediction engine picks the engine whose line is the Status chart's main prediction (v4 by
default) and, optionally, a second one drawn for comparison. Only those two run; any other engine is not fitted, not
predicted and not archived. While the primary has not finished learning, Climate Advisor shows the plain schedule
estimate (the no-model fallback it has always had) and says so; it never silently swaps in the other engine.

Adding an engine (a v5) is ``register(MyEngine())``: the options form, the validation, the "at most two run" rule, the
chart payload's engine catalogue and the archive lookups all read this registry (``tests/test_prediction_engines.py``
proves it with a fake v5).

CONTROL (Issue #1230 R6b). The PRIMARY engine drives every prediction-dependent decision (the ODE ceiling guard, the
nat-vent plan's cutoff, the nat-vent start veto, the time-of-use bank's lead time). The
coordinator asks this module for the two things those decisions read, and hands them to the engine/scheduler as plain
values, so no decision module imports this one or names an engine (``tests/test_v4_shadow_structural.py`` guards it):

* ``control_model(source, config, base)``: the v3-shaped thermal-model dict the rate reads use (``k_active_heat``,
  ``k_active_cool``, ``k_passive``, ``confidence``, ...). v3 primary: ``base`` itself. A usable v4: ``base`` with the
  v4-derived scalars laid over it (``predictor_v4.control_rates``). A primary with no usable fit: ``base`` with those
  scalars blanked, which is exactly what the decisions already read while v3 itself has not finished learning.
* ``control_path(source, config, now)``: the primary's forward path for the CA-read line (``None`` = none this cycle).

The SHADOW engine never reaches this code: nothing below reads ``shadow_id``. When the primary has no usable fit the
decisions use today's "learning not finished" defaults, never the other engine.

AVAILABILITY (Issue #1775, phase 3). An engine may declare ``available(config)``; one without it is always available.
The radiator / underfloor model (``emitter``) is available only while the zone's ``heating_system`` is radiators or
underfloor. The user chooses that system, it is never detected. An unavailable engine is not offered by the options form
(``options``), is refused by ``validate``, is left out of the display catalogue, and reads as the default engine
(primary) or "none" (comparison) wherever the stored choice is read (``primary_id`` / ``shadow_id``): the value is
kept, so switching ``heating_system`` back restores the choice, and one warning is logged per bad value. Releases before
0.9.130 know no ``emitter``: they treat the stored value like any unknown one (primary -> v4, comparison -> none).

An engine is read through a ``source`` (the coordinator, duck-typed), so this module needs no Home Assistant import.
"""

from __future__ import annotations

import bisect
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, TypeGuard, cast, runtime_checkable

from . import real_sun
from .const import (
    CONF_HEATING_SYSTEM,
    CONF_PRIMARY_ENGINE,
    CONF_SHADOW_ENGINE,
    DEFAULT_HEATING_SYSTEM,
    DEFAULT_PRIMARY_ENGINE,
    DEFAULT_SHADOW_ENGINE,
    EMITTER_ARCHIVE_FILE,
    EMITTER_ENGINE_LABEL,
    EMITTER_HEATING_SYSTEMS,
    EMITTER_MODEL_FILE,
    ENGINE_EMITTER,
    ENGINE_NONE,
    ENGINE_V3,
    ENGINE_V4,
    V4_ARCHIVE_FILE,
    V4_MODEL_FILE,
)

_LOGGER = logging.getLogger(__name__)

CA_LINE = "_ca"  # the line that follows the sensor Climate Advisor reads (the archive's and the chart's name for it)
# "none" = still learning (v3's own ramp-fallback threshold is the same). v4 grades its fit "none" | "low" | "ok";
# v3 "none" | "low" | "medium" | "high". ("ok" was missing before R6b, so a fully fitted v4 read as still learning.)
USABLE_CONFIDENCE = ("low", "ok", "medium", "high")

Path = list[tuple[datetime, float]]  # [(timestamp, temp in degrees F)]

CONTROL_PATH_MAX_AGE_S = 2700.0  # a control path older than 1.5 cycles is not this cycle's: treated as none
# What the rate decisions read while the primary has no usable fit: exactly the v3 thermal model of a home that has not
# finished learning (no rates, no passive coefficient, confidence "none"), so the decisions take their defaults.
CONTROL_BLANK_MODEL: dict[str, Any] = {
    "confidence": "none",
    "confidence_k_passive": "none",
    "k_passive": None,
    "k_active_heat": None,
    "k_active_cool": None,
    "heating_rate_f_per_hour": None,
    "cooling_rate_f_per_hour": None,
    "k_vent_window": None,  # Issue #1505: v4 supplies these too, so they are blanked with the rest while it learns
    "k_vent_fan": None,
    "confidence_k_vent": "none",
}


@runtime_checkable
class PredictionEngine(Protocol):
    """What the coordinator and the display need from an engine. Temperatures are internal degrees F."""

    id: str
    label: str
    state_file: str  # the zone's own state file (the fitted model); v3's is the learning database
    archive_file: str  # what the engine said N hours ahead, for the accuracy views

    def fit(self, history: Mapping[str, Any]) -> Any:
        """Learn from the zone's history and return the engine's state (blocking; run in the executor)."""

    def predict(self, state: Any, horizon_hours: float, plan_inputs: Mapping[str, Any]) -> dict[str, Path]:
        """``{sensor: [(ts, temp_f), ...]}`` for the next ``horizon_hours`` (``"_ca"`` = the line CA reads)."""

    def confidence(self, state: Any) -> str:
        """ "none" | "low" | "medium" | "high"."""

    def state_of(self, source: Any) -> Any:
        """The state the source (coordinator) currently holds for this engine."""

    def future_path(self, source: Any) -> dict[str, Path]:
        """The newest forward prediction the source cached for this engine (what the chart draws)."""

    def past(self, source: Any, sensor: str, lead: str, start: float, end: float) -> dict[int, float]:
        """What the engine said ``lead`` ahead for each 30-minute slot in ``[start, end)``: ``{slot_epoch: temp_f}``."""


def usable(engine: PredictionEngine, source: Any) -> bool:
    """True once the engine has a usable fit (confidence above "none")."""
    try:
        return engine.confidence(engine.state_of(source)) in USABLE_CONFIDENCE
    except Exception:  # noqa: BLE001 - a display read never raises
        _LOGGER.debug("prediction engine %s: usable() failed", engine.id, exc_info=True)
        return False


def _parse(entries: Sequence[Mapping[str, Any]] | None) -> Path:
    out: Path = []
    for e in entries or []:
        ts, temp = e.get("ts"), e.get("temp")
        if not isinstance(ts, str) or temp is None:
            continue
        try:
            out.append((datetime.fromisoformat(ts), float(temp)))
        except ValueError:
            continue
    return out


class V3Engine:
    """Today's ODE prediction: the learning database's thermal model, ``_last_predicted_indoor``, ``_pred_archive``."""

    id = ENGINE_V3
    label = "v3"
    state_file = "climate_advisor_learning.json"
    archive_file = "climate_advisor_learning.json"  # the 4 h-ahead ``pred_archive`` lives in the learning state

    def fit(self, history: Mapping[str, Any]) -> Any:
        """v3 learns continuously inside the learning engine; its state is the thermal model it holds."""
        learning = history.get("learning")
        getter = getattr(learning, "get_thermal_model", None)
        return getter() if callable(getter) else dict(history.get("thermal_model") or {})

    def predict(self, state: Any, horizon_hours: float, plan_inputs: Mapping[str, Any]) -> dict[str, Path]:
        build: Callable[..., Any] | None = plan_inputs.get("build_predicted_indoor")
        if build is None:
            return {}
        rows = build(thermal_model=state, **dict(plan_inputs.get("kwargs") or {}))
        pts = _parse(rows)
        if pts:
            end = pts[0][0].timestamp() + horizon_hours * 3600.0
            pts = [p for p in pts if p[0].timestamp() <= end]
        return {CA_LINE: pts} if pts else {}

    def confidence(self, state: Any) -> str:
        return str((state or {}).get("confidence", "none")) if isinstance(state, Mapping) else "none"

    def state_of(self, source: Any) -> Any:
        # Issue #1443: the coordinator owns the thermal model (the engine reads it, holds no copy).
        model = getattr(source, "_thermal_model", None)
        return model if isinstance(model, Mapping) else {}

    def future_path(self, source: Any) -> dict[str, Path]:
        pts = _parse(getattr(source, "_last_predicted_indoor", None))
        return {CA_LINE: pts} if pts else {}

    def control_model(self, state: Any, base: Mapping[str, Any] | None) -> dict[str, Any]:
        """v3's own model IS the decisions' model: handed back unchanged."""
        return dict(base) if base is not None else dict(state or {})

    def control_path(self, source: Any, now: datetime) -> dict[str, Path]:
        return self.future_path(source)  # the cycle's own curve, rebuilt before the decisions

    def past(self, source: Any, sensor: str, lead: str, start: float, end: float) -> dict[int, float]:
        """v3's one line (``_ca``): at 4 h the chart-log ``_pred_archive`` (its long history) first; every look-ahead
        it reached also from its own ``_v3_archive`` (1/4/12/24 h, Issue #1492) for the slots the former lacks."""
        if sensor != CA_LINE:
            return {}
        out: dict[int, float] = {}
        if lead == "4h":
            archive = getattr(source, "_pred_archive", None) or {}
            out = {int(k): float(v) for k, v in archive.items() if start <= k < end}
        v3_archive = getattr(source, "_v3_archive", None)
        if v3_archive is not None:
            for slot, v in v3_archive.series(CA_LINE, lead, start, end).items():
                out.setdefault(int(slot), v)
        return out


def _of(source: Any, path: str) -> Any:
    """The value at ``path`` ("name" or "part.name") on the source, None when a step is missing."""
    for name in path.split("."):
        source = getattr(source, name, None)
    return source


class _HouseModelEngine(ABC):
    """What v4 and the radiator / underfloor model share: a fitted nine-parameter house model, the ``*_shadow``
    module that fits and predicts it, a ``predictor_*`` module that reads it back, a model store and an archive on
    the source (the coordinator), and the same control interface (``control_model`` rates cache, ``control_path``,
    ``HouseStepper``).

    A subclass names its pieces (the class attributes below) and its two modules (``_shadow`` / ``_predictor``, imported
    lazily) and keeps only what really differs: ``_run_cycle`` (the shadow's own return shape), ``_paths`` (how the
    ``_ca`` line is derived) and, for the radiator model, ``available``. Everything that branches on "which engine" in
    this module reads these attributes instead of an engine id."""

    id: str
    label: str
    state_file: str
    archive_file: str
    # Where the source keeps this engine's things: an attribute, or one of a zone part ("v4.store")
    fit_running_attr: str  # the source's flag that is True while this engine's fit runs
    store_attr: str  # the source's model store ...
    model_attr: str  # ... and the attribute of that store holding the fitted model dict
    future_attr: str  # the source's newest display forecast ({"predictions": ...})
    control_future_attr: str  # the source's forecast computed this cycle before the decisions
    archive_attr: str  # the source's archive of what the engine said 1/4/12/24 h ahead
    emitter_aware = False  # True: the house stepper also carries the emitter-aware fields (step_heat / coast)
    _rates_cache: tuple[Any, dict[str, Any]] | None = None

    @abstractmethod
    def _shadow(self) -> Any:
        """The engine's ``*_shadow`` module (``run_fit`` / ``run_cycle``), imported lazily."""

    @abstractmethod
    def _predictor(self) -> Any:
        """The engine's ``predictor_*`` module (``from_dict`` / ``control_rates``), imported lazily."""

    @abstractmethod
    def _run_cycle(self, state: Any, plan_inputs: Mapping[str, Any]) -> Any:
        """The shadow module's ``run_cycle`` predictions (``{sensor: [(ts, temp_f)]}``)."""

    @abstractmethod
    def _paths(self, source: Any, future: Any) -> dict[str, Path]:
        """``{sensor: [(ts, temp_f)]}`` from a cached forecast (``future``), with the ``_ca`` line derived."""

    def loader(self) -> Callable[[dict[str, Any]], Any]:
        """The model's ``from_dict`` (the loader returns None for a model that cannot be read back)."""
        loader: Callable[[dict[str, Any]], Any] = self._predictor().from_dict
        return loader

    def fit(self, history: Mapping[str, Any]) -> Any:
        model, _seconds, _summary = self._shadow().run_fit(**dict(history))
        return model

    def predict(self, state: Any, horizon_hours: float, plan_inputs: Mapping[str, Any]) -> dict[str, Path]:
        preds = self._run_cycle(state, plan_inputs)
        if not preds:
            return {}
        out: dict[str, Path] = {}
        for sensor, pts in preds.items():
            if not pts:
                continue
            end = pts[0][0].timestamp() + horizon_hours * 3600.0
            out[str(sensor)] = [(t, float(v)) for t, v in pts if t.timestamp() <= end]
        return out

    def confidence(self, state: Any) -> str:
        return str(state.get("confidence", "none")) if isinstance(state, Mapping) else "none"

    def stored_state_of(self, source: Any) -> Any:
        """The model exactly as the last fit saved it."""
        store = _of(source, self.store_attr)
        model = getattr(store, self.model_attr, None)
        return model if isinstance(model, Mapping) else None

    def state_of(self, source: Any) -> Any:
        """The model as it is at the power the heater runs at now (Issue #2149; the stored one without a power sensor):
        the rates, the stepper and every plan below read this one."""
        model = self.stored_state_of(source)
        at_power = _of(source, f"{self.store_attr.split('.')[0]}.host.at_current_power")
        now = at_power(model) if model is not None and callable(at_power) else model
        return now if isinstance(now, Mapping) else model

    def future_path(self, source: Any) -> dict[str, Path]:
        return self._paths(source, _of(source, self.future_attr))

    def control_model(self, state: Any, base: Mapping[str, Any] | None) -> dict[str, Any]:
        """``base`` (the v3 thermal-model dict; swing, solar phase, ... stay v3's) with the model's rate scalars laid
        over (``predictor_*.control_rates``; the emitter model uses v4's maths on its own house)."""
        predictor = self._predictor()
        out = dict(base or {})
        if not isinstance(state, Mapping):
            return out
        key = (state.get("fitted_at"), state.get("confidence"), tuple(sorted((state.get("house") or {}).items())))
        cached = self._rates_cache
        if cached is None or cached[0] != key:
            model = predictor.from_dict(dict(state))
            cached = (key, predictor.control_rates(model) if model is not None else {})
            self._rates_cache = cached
        out.update(cached[1])
        return out

    def control_path(self, source: Any, now: datetime) -> dict[str, Path]:
        """The forward prediction the coordinator computed THIS cycle before the decisions; none when stale."""
        future = _of(source, self.control_future_attr)
        return _fresh_control_paths(lambda f: self._paths(source, f), future, now)

    def past(self, source: Any, sensor: str, lead: str, start: float, end: float) -> dict[int, float]:
        archive = _of(source, self.archive_attr)
        return dict(archive.series(sensor, lead, start, end)) if archive is not None else {}


class V4Engine(_HouseModelEngine):
    """The per-sensor v4 engine: ``v4_shadow`` fit/predict, its model file and its ``V4Archive`` (1/4/12/24 h)."""

    id = ENGINE_V4
    label = "Standard model (v4)"
    state_file = V4_MODEL_FILE
    archive_file = V4_ARCHIVE_FILE
    fit_running_attr = "v4.fit_running"
    store_attr = "v4.store"
    model_attr = "v4_model"
    future_attr = "v4.last_future"
    control_future_attr = "v4.control_future"
    archive_attr = "v4.archive"

    def _shadow(self) -> Any:
        from . import v4_shadow  # noqa: PLC0415

        return v4_shadow

    def _predictor(self) -> Any:
        from . import predictor_v4  # noqa: PLC0415

        return predictor_v4

    def _run_cycle(self, state: Any, plan_inputs: Mapping[str, Any]) -> Any:
        preds, _mass = self._shadow().run_cycle(model_dict=state, **dict(plan_inputs))
        return preds

    def _paths(self, source: Any, future: Any) -> dict[str, Path]:
        preds = future.get("predictions") if isinstance(future, Mapping) else None
        if not isinstance(preds, Mapping):
            return {}
        out = {str(k): [(t, float(v)) for t, v in pts] for k, pts in preds.items() if pts}
        if (
            CA_LINE not in out
        ):  # the CA-read line follows the model's primary sensor (the archive derives it the same way)
            model = self.state_of(source)
            primary = model.get("primary") if isinstance(model, Mapping) else None
            if primary in out:
                out[CA_LINE] = list(out[primary])
        return out

    def unusable_fit_notes(self, source: Any) -> tuple[str, str]:
        """``(notice, refit_note)`` for refits that keep coming back unusable while the learned model stays in use
        (Issue #1529, display only): the Status chart note from ``V4_UNUSABLE_WARN_REFITS`` in a row, and the AI context
        line from the first one (with the count)."""
        from . import v4_shadow  # noqa: PLC0415

        rec = getattr(_of(source, self.store_attr), "unusable_fit", None)
        notice = v4_shadow.unusable_fit_notice(rec)
        refit_note = ""
        if isinstance(rec, dict):
            refit_note = (
                f"{self.label}: {v4_shadow.describe_unusable_fit(rec)} (decisions still use that "
                f"model; {rec.get('count', 1)} unusable refit(s) in a row)"
            )
        return notice, refit_note


class EmitterEngine(_HouseModelEngine):
    """The radiator / underfloor model (Issue #1775, phase 3): ``emitter_shadow`` fit/predict, its model file and its
    ``EmitterArchive`` (1/4/12/24 h), for the one line it predicts, ``_ca``.

    Selectable (``available``) only for a zone whose ``heating_system`` is radiators or underfloor. It drives exactly
    what v4 drives, through the same control interface (``control_model`` / ``control_path`` / ``HouseStepper``)."""

    id = ENGINE_EMITTER
    label = EMITTER_ENGINE_LABEL
    state_file = EMITTER_MODEL_FILE
    archive_file = EMITTER_ARCHIVE_FILE
    fit_running_attr = "emitter.fit_running"
    store_attr = "emitter.store"
    model_attr = "model"
    future_attr = "emitter.last_future"
    control_future_attr = "emitter.control_future"
    archive_attr = "emitter.archive"
    emitter_aware = True

    def available(self, config: Mapping[str, Any] | None) -> bool:
        """True when ``heating_system`` is radiators or underfloor (no option stored, or no config: forced air)."""
        return is_emitter_system(config)

    def _shadow(self) -> Any:
        from . import emitter_shadow  # noqa: PLC0415

        return emitter_shadow

    def _predictor(self) -> Any:
        from . import predictor_emitter  # noqa: PLC0415

        return predictor_emitter

    def _run_cycle(self, state: Any, plan_inputs: Mapping[str, Any]) -> Any:
        preds, _mass, _emitter = self._shadow().run_cycle(model_dict=state, **dict(plan_inputs))
        return preds

    def _paths(self, source: Any, future: Any) -> dict[str, Path]:
        preds = future.get("predictions") if isinstance(future, Mapping) else None
        if not isinstance(preds, Mapping):
            return {}
        out = {str(k): [(t, float(v)) for t, v in pts] for k, pts in preds.items() if pts}
        primary = next(iter(out), None)
        if CA_LINE not in out and primary is not None:  # the model's one node IS the reading Climate Advisor uses
            out[CA_LINE] = list(out[primary])
        return out


def _fresh_control_paths(paths: Callable[[Any], dict[str, Path]], future: Any, now: datetime) -> dict[str, Path]:
    """``paths(future)`` when ``future`` was computed this cycle (within ``CONTROL_PATH_MAX_AGE_S``), else none."""
    at = future.get("at") if isinstance(future, Mapping) else None
    try:
        stamp = datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        stamp = None
    if stamp is None:
        return {}
    try:
        age = (now - stamp).total_seconds()
    except TypeError:  # naive vs aware: cannot order them, so do not trust it
        return {}
    if age < -60.0 or age > CONTROL_PATH_MAX_AGE_S:
        return {}
    return paths(future)


ENGINES: dict[str, PredictionEngine] = {}


def register(engine: PredictionEngine) -> PredictionEngine:
    """Add (or replace) an engine. A v5 is one call; nothing else in the integration names the engine ids."""
    ENGINES[engine.id] = engine
    return engine


def unregister(engine_id: str) -> None:
    ENGINES.pop(engine_id, None)


register(V3Engine())
register(V4Engine())
register(EmitterEngine())

_warned: set[str] = set()


def _warn_once(key: str, msg: str, *args: Any) -> None:
    if key not in _warned:
        _warned.add(key)
        _LOGGER.warning(msg, *args)


def is_emitter_system(config: Mapping[str, Any] | None) -> bool:
    """True when the zone's ``heating_system`` is radiators or underfloor. An entry from before the option, a missing
    or an unknown value reads as forced air (the default), so nothing runs for it. The one copy: ``emitter_shadow``
    and the coordinator use it too."""
    return (config or {}).get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM) in EMITTER_HEATING_SYSTEMS


def is_available(engine: PredictionEngine, config: Mapping[str, Any] | None) -> bool:
    """True when ``engine`` may be chosen for this zone (an engine without ``available`` always may)."""
    check = getattr(engine, "available", None)
    return bool(check(config)) if callable(check) else True


def primary_id(config: Mapping[str, Any] | None) -> str:
    """The configured primary engine; an unknown value, or an engine that is not available for this zone (``emitter``
    while ``heating_system`` is not radiators / underfloor), reads as the default (one warning per bad value). The
    stored value is never changed, so switching ``heating_system`` back restores the choice."""
    raw = (config or {}).get(CONF_PRIMARY_ENGINE, DEFAULT_PRIMARY_ENGINE)
    if isinstance(raw, str) and raw in ENGINES:
        if is_available(ENGINES[raw], config):
            return raw
        _warn_once(
            f"p:{raw}:na",
            "primary_engine %r is not available for heating_system %r: using %s (the stored choice is kept)",
            raw,
            (config or {}).get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM),
            DEFAULT_PRIMARY_ENGINE,
        )
        return DEFAULT_PRIMARY_ENGINE if DEFAULT_PRIMARY_ENGINE in ENGINES else next(iter(ENGINES))
    _warn_once(f"p:{raw}", "Unknown primary_engine %r: using %s", raw, DEFAULT_PRIMARY_ENGINE)
    return DEFAULT_PRIMARY_ENGINE if DEFAULT_PRIMARY_ENGINE in ENGINES else next(iter(ENGINES))


def shadow_id(config: Mapping[str, Any] | None) -> str:
    """The configured shadow engine or ``"none"``. Unknown, not available for this zone, or equal to the primary, reads
    as none (one warning); the stored value is kept."""
    raw = (config or {}).get(CONF_SHADOW_ENGINE, DEFAULT_SHADOW_ENGINE)
    if raw in (None, "", ENGINE_NONE):
        return ENGINE_NONE
    if not isinstance(raw, str) or raw not in ENGINES:
        _warn_once(f"s:{raw}", "Unknown shadow_engine %r: no comparison engine", raw)
        return ENGINE_NONE
    if not is_available(ENGINES[raw], config):
        _warn_once(
            f"s:{raw}:na",
            "shadow_engine %r is not available for heating_system %r: no comparison engine (the stored choice is kept)",
            raw,
            (config or {}).get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM),
        )
        return ENGINE_NONE
    if raw == primary_id(config):
        _warn_once(f"s=p:{raw}", "shadow_engine %r equals the primary engine: no comparison engine", raw)
        return ENGINE_NONE
    return raw


def running_ids(config: Mapping[str, Any] | None) -> list[str]:
    """The engines that RUN for this zone: the primary and the optional shadow, never more than two (Issue #1230 O3).

    v3's OBSERVATIONS (the learning database's samples, which v4's control model also lays its scalars over) are
    inputs, not an engine, and always keep being collected (``observations_running()``); v3's modelled curve and its
    4 h archive are built only when v3 is the primary or the shadow."""
    ids = [primary_id(config)]
    shadow = shadow_id(config)
    if shadow != ENGINE_NONE:
        ids.append(shadow)
    return ids


def observations_running() -> bool:
    """v3's learning observations are collected whatever the engine choice (inputs, not an engine)."""
    return True


def is_running(config: Mapping[str, Any] | None, engine_id: str) -> bool:
    return engine_id in running_ids(config)


def validate(primary: str, shadow: str, config: Mapping[str, Any] | None = None) -> str | None:
    """An options-form error key, or None. The shadow, when set, must differ from the primary.

    ``config`` (the zone's stored settings) decides which engines are available: an engine the zone cannot use
    (``emitter`` while ``heating_system`` is forced air) is ``unknown_engine``, as if it were not registered. With no
    ``config`` every registered engine that needs none is valid."""
    if primary not in ENGINES or not is_available(ENGINES[primary], config):
        return "unknown_engine"
    if shadow not in (ENGINE_NONE, ""):
        if shadow not in ENGINES or not is_available(ENGINES[shadow], config):
            return "unknown_engine"
        if shadow == primary:
            return "shadow_same_as_primary"
    return None


def options(include_none: bool, config: Mapping[str, Any] | None = None) -> list[tuple[str, str]]:
    """``[(id, label)]`` for the settings forms, straight from the registry (plus "none" for the shadow).

    Only the engines available for the zone are offered (``config`` = its stored settings; the radiator / underfloor
    model needs ``heating_system`` radiators or underfloor, so without a config it is not offered)."""
    out = [(e.id, e.label) for e in ENGINES.values() if is_available(e, config)]
    return ([(ENGINE_NONE, "None")] + out) if include_none else out


def engine_state(source: Any, config: Mapping[str, Any] | None) -> dict[str, Any]:
    """The display block: who is primary/shadow, each engine's status, and the learning/fallback state of the primary.

    ``fallback`` is True while the primary has no usable fit: the chart then shows the schedule estimate (the engine-
    agnostic no-model path), never the other engine. ``fitting`` is True while the primary's fit is running.
    """
    primary, shadow = primary_id(config), shadow_id(config)
    running = running_ids(config)
    catalogue = []
    for e in ENGINES.values():
        if not is_available(e, config):
            continue  # an engine this zone cannot use (emitter on forced air) is not in the catalogue at all
        is_run = e.id in running
        try:
            ok = usable(e, source) if is_run else False
            conf = e.confidence(e.state_of(source)) if is_run else "none"
        except Exception:  # noqa: BLE001 - display only
            ok, conf = False, "none"
        catalogue.append(
            {
                "id": e.id,
                "label": e.label,
                "running": is_run,
                "primary": e.id == primary,
                "shadow": e.id == shadow,
                "usable": ok,
                "confidence": conf,
            }
        )
    prim = next(c for c in catalogue if c["id"] == primary)
    fit_attr = getattr(ENGINES[primary], "fit_running_attr", None)  # v3 (and a v5 without one) never "fits" here
    fitting = bool(_of(source, fit_attr)) if fit_attr else False
    fallback = not prim["usable"]
    if fallback and fitting:
        text = f"Learning: {ENGINES[primary].label} is fitting from your history"
    elif fallback:
        text = "Prediction: learning — showing the schedule estimate"
    else:
        text = ""
    ready = (not fallback) and control_capable(ENGINES[primary])
    # Issue #1529: refits that keep coming back unusable while the learned model stays in use (display only)
    notice = refit_note = ""
    notes = getattr(ENGINES[primary], "unusable_fit_notes", None)  # an engine that reports unusable refits (v4)
    if callable(notes) and not fallback:
        try:
            notice, refit_note = notes(source)  # Status chart note / AI context line
        except Exception:  # noqa: BLE001 - display only
            notice = refit_note = ""
    return {
        "notice": notice,
        "refit_note": refit_note,
        "primary": primary,
        "shadow": shadow,
        "engines": catalogue,
        "primary_state": "learning" if fallback else "ready",
        "fallback": fallback,
        "fitting": fitting,
        "text": text,
        # Issue #1230 R6b: what runs the house. "defaults" = the primary has no usable fit, so pre-heat, the ceiling
        # guard and the time-of-use bank use today's "learning not finished" behaviour.
        "control": {
            "engine": primary,
            "source": primary if ready else "defaults",
            "ready": ready,
            "text": (
                ""
                if ready
                else f"Climate Advisor is using its default plan for pre-heat, the time-of-use bank, "
                f"the ceiling guard, setbacks and the window close time until "
                f"{ENGINES[primary].label} has learned your home."
            ),
        },
    }


def primary_path(path_by_sensor: Mapping[str, Path]) -> Path:
    """The CA-read line of an engine's forward prediction, else the first sensor's, else nothing."""
    if CA_LINE in path_by_sensor:
        return list(path_by_sensor[CA_LINE])
    return list(next(iter(path_by_sensor.values()), []))


# ----------------------------------------------------------------------------------------------------- control feed
def _control_engine(config: Mapping[str, Any] | None) -> PredictionEngine:
    return ENGINES[primary_id(config)]


@runtime_checkable
class ControlEngine(PredictionEngine, Protocol):
    """An engine that can drive decisions: it also answers the two control questions."""

    def control_model(self, state: Any, base: Mapping[str, Any] | None) -> dict[str, Any]:
        """``base`` (the v3 thermal-model dict) with this engine's rate scalars laid over it."""

    def control_path(self, source: Any, now: datetime) -> dict[str, Path]:
        """The forward prediction computed this cycle before the decisions (empty when stale)."""


def control_capable(engine: PredictionEngine) -> TypeGuard[ControlEngine]:
    """An engine can drive decisions when it answers both control questions (a v5 without them stays display-only)."""
    return callable(getattr(engine, "control_model", None)) and callable(getattr(engine, "control_path", None))


def control_ready(source: Any, config: Mapping[str, Any] | None) -> bool:
    """True when the PRIMARY engine has a usable fit and can drive decisions; False = today's learning defaults."""
    engine = _control_engine(config)
    return control_capable(engine) and usable(engine, source)


@dataclass(frozen=True)
class HouseStepper:
    """The primary engine's own house model, one 15-min step at a time (Issue #1505), for the operation timeline.

    ``step(t, mass, outdoor, windows, fan, local_hour) -> (t_next, mass_next)`` with the equipment off;
    ``heat_gain`` / ``cool_gain`` (F/h on the room) are what one hour of full heating / cooling adds in that step
    (the step is linear in duty). Engine-neutral, so the decision-path timeline never names an engine.

    Emitter-aware fields (Issue #1775, phase 4a), all ``None`` unless the primary is the radiator / underfloor model
    with a usable fit whose time constant is more than a few minutes (v4, v3 and a forced-air-like emitter fit leave
    them ``None``, so every consumer's forced-air path is exactly what it was):

    * ``step_heat(t, mass, e, u, outdoor, windows, fan, local_hour) -> (t_next, mass_next, e_next)``: one step with the
      heating at duty ``u`` (0..1) and the emitter holding ``e`` F/h of heat; ``e`` is the state a duty-1 run builds
      toward ``heat_gain``.
    * ``coast(t, mass, e, outdoor, windows, fan, local_hour) -> (minutes, peak)``: after a stop from ``e``, how long
      the room keeps rising (whole 15-minute steps) and the temperature of that first peak.
    * ``e_start``: the COLD floor of the emitter state a lead starts from (0.0). The lead starts from the warm state
      that holds the room at its start reading (``thermal_lead_time.emitter_hold_state``, between this floor and
      ``heat_gain``), because every real caller starts from a house held at a heating setpoint.

    Consumers branch on ``step_heat is not None`` and fall back to ``step`` + ``heat_gain`` otherwise."""

    step: Callable[[float, float, float, float, float, float], tuple[float, float]]
    heat_gain: float
    cool_gain: float
    step_heat: Callable[[float, float, float, float, float, float, float, float], tuple[float, float, float]] | None = (
        None
    )
    coast: Callable[[float, float, float, float, float, float, float], tuple[float, float]] | None = None
    e_start: float | None = None

    def coast_minutes(
        self, t: float, mass: float, e: float, outdoor: float, win: float, fan: float, hour: float
    ) -> float | None:
        """Minutes the room keeps rising after a stop from emitter state ``e`` (first peak); ``None`` if no emitter."""
        if self.coast is None:
            return None
        return self.coast(t, mass, e, outdoor, win, fan, hour)[0]


def control_state(source: Any, config: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """The primary engine's stored model dict when it can drive decisions (a usable house model), else None."""
    engine = _control_engine(config)
    if not isinstance(engine, _HouseModelEngine) or not control_ready(source, config):
        return None
    state = engine.state_of(source)
    return state if isinstance(state, Mapping) else None


def control_stepper(
    source: Any,
    config: Mapping[str, Any] | None,
    *,
    gains: Mapping[str, float] | None = None,
    heat_tau_e: float | None = None,
    near: Callable[[float], tuple[float | None, float]] | None = None,
) -> HouseStepper | None:
    """The primary's house model as a ``HouseStepper`` when it has one and a usable fit (v4, or the radiator /
    underfloor model: the same nine house parameters, equipment off), else None.

    Issue #1505: the operation timeline simulates window plans with the primary's own model, so its window times tell
    the same story as the engine's nat-vent close (a single-node rate taken out of v4 ignores the house's mass).

    Issue #1775 (phase 4a): for the radiator / underfloor model the stepper also carries the emitter-aware fields
    (``HouseStepper``) while its fitted time constant is above ``predictor_emitter.TAU_NEGLIGIBLE_H``; the pre-heat
    lead reads them (``thermal_lead_time``), the operation timeline does not and keeps stepping the room with the
    heating at its instant rate (documented in ``docs/predictor-emitter-spec.md``).

    Issue #1546 (part 2): ``gains`` (``{"heat" | "cool": gain}``) replaces the house's heating / cooling gain with the
    planning source's own, and ``heat_tau_e`` (not None) the after-heat the lead steps: that source's emitter time
    constant (0 for forced air: no emitter fields), whichever engine the main source uses. Both None: unchanged.

    Issue #1986: ``near`` (local hour -> the main zone's expected temperature and share) makes a linked room zone's
    v4 steps include what comes from its main zone; None, or a model without neighbour terms: unchanged."""
    engine = _control_engine(config)
    if not isinstance(engine, _HouseModelEngine) or not control_ready(source, config):
        return None
    return _house_stepper(engine, source, gains=gains, heat_tau_e=heat_tau_e, near=near)


def emitter_stepper(source: Any, config: Mapping[str, Any] | None) -> HouseStepper | None:
    """The radiator / underfloor model's own ``HouseStepper`` (with the emitter fields), whichever engine is the
    primary, or None (not a radiators / underfloor zone, no usable fit, or a time constant too small to matter).

    Issue #1956 (Radiant overshoot control, alpha): the bedtime early stop of a radiator / underfloor zone reads the
    emitter model even when the Standard model plans the zone, because only it knows how long the stored heat lasts."""
    engine = ENGINES.get(ENGINE_EMITTER)
    if not isinstance(engine, _HouseModelEngine) or not is_emitter_system(config) or not usable(engine, source):
        return None
    stepper = _house_stepper(engine, source, gains=None, heat_tau_e=None)
    return stepper if stepper is not None and stepper.step_heat is not None else None


def _house_stepper(
    engine: _HouseModelEngine,
    source: Any,
    *,
    gains: Mapping[str, float] | None,
    heat_tau_e: float | None,
    near: Callable[[float], tuple[float | None, float]] | None = None,
) -> HouseStepper | None:
    """``engine``'s stored house model as a ``HouseStepper`` (see ``control_stepper``); None when it cannot be read."""
    try:
        from . import predictor_emitter, predictor_v4  # noqa: PLC0415

        model = engine.loader()(dict(engine.state_of(source) or {}))
        if model is None:
            return None
        values = {k: float(model.house[k]) for k in predictor_v4.HOUSE_KEYS}
        for mode, gain in (gains or {}).items():
            values["q_h" if mode == "heat" else "q_c"] = float(gain)
        house = tuple(values[k] for k in predictor_v4.HOUSE_KEYS)

        # Issue #1986: a linked room zone's model steps with what its main zone is expected to do
        beside = near if near is not None and any(k in model.house for k in predictor_v4.NEAR_HOUSE_KEYS) else None
        full = tuple(predictor_v4.house_vector({**model.house, **values})) if beside is not None else house

        def _step(t: float, mass: float, outdoor: float, win: float, fan: float, hour: float) -> tuple[float, float]:
            hour = real_sun.for_model(hour, model.fit)  # Issue #2134: the sun this model learned
            if beside is None:
                return predictor_v4.free_step(house, t, mass, out=outdoor, win=win, fan=fan, hour=hour)
            return predictor_v4.free_step(full, t, mass, out=outdoor, win=win, fan=fan, hour=hour, near=beside(hour))

        heat_gain, cool_gain = max(house[7], 0.0), max(house[8], 0.0)
        own_tau = float(model.house["tau_e"]) if engine.emitter_aware else 0.0
        tau_e = own_tau if heat_tau_e is None else float(heat_tau_e)
        if tau_e > predictor_emitter.TAU_NEGLIGIBLE_H:

            def _step_heat(
                t: float, mass: float, e: float, u: float, outdoor: float, win: float, fan: float, hour: float
            ) -> tuple[float, float, float]:
                return predictor_emitter.step_heat(
                    house, tau_e, t, mass, e, u, out=outdoor, win=win, fan=fan, hour=real_sun.for_model(hour, model.fit)
                )

            def _coast(
                t: float, mass: float, e: float, outdoor: float, win: float, fan: float, hour: float
            ) -> tuple[float, float]:
                at = real_sun.for_model(hour, model.fit)
                return predictor_emitter.coast(house, tau_e, t, mass, e, out=outdoor, win=win, fan=fan, hour=at)

            return HouseStepper(
                step=_step,
                heat_gain=heat_gain,
                cool_gain=cool_gain,
                step_heat=_step_heat,
                coast=_coast,
                e_start=0.0,
            )
        return HouseStepper(step=_step, heat_gain=heat_gain, cool_gain=cool_gain)
    except Exception:  # noqa: BLE001 - the timeline falls back to the rate simulation
        _LOGGER.debug("control_stepper failed", exc_info=True)
        return None


def control_model(source: Any, config: Mapping[str, Any] | None, base: Any) -> Any:
    """The thermal-model dict the rate decisions read this moment (the primary's; never the shadow's).

    ``base`` is the v3 model the learning engine holds. v3 primary: ``base`` unchanged. Usable primary: ``base`` with
    the engine's scalars laid over it. Otherwise (still learning, failing, not control-capable): ``base`` with the
    rate and confidence scalars blanked (``CONTROL_BLANK_MODEL``): what a home that has not finished learning reads.
    """
    engine = _control_engine(config)
    if engine.id == ENGINE_V3:
        return base  # v3's own model, the very object the learning engine holds (identity: nothing changes for v3)
    if control_ready(source, config):
        try:
            return cast("ControlEngine", engine).control_model(engine.state_of(source), base)
        except Exception:  # noqa: BLE001 - a broken engine reads as "not learned": the defaults, never a crash
            _LOGGER.debug("prediction engine %s: control_model failed", engine.id, exc_info=True)
    return {**dict(base or {}), **CONTROL_BLANK_MODEL}


def control_path(source: Any, config: Mapping[str, Any] | None, now: datetime) -> Path | None:
    """The primary's forward path for the CA-read line this cycle, or ``None`` (no usable fit / nothing computed)."""
    engine = _control_engine(config)
    if not control_ready(source, config):
        return None
    try:
        pts = primary_path(cast("ControlEngine", engine).control_path(source, now))
    except Exception:  # noqa: BLE001
        _LOGGER.debug("prediction engine %s: control_path failed", engine.id, exc_info=True)
        return None
    return pts or None


def resample_path(
    points: Sequence[tuple[datetime, float]],
    grid: Sequence[datetime],
    anchor: tuple[datetime, float] | None = None,
) -> list[dict[str, Any]]:
    """An engine's path on the grid a decision expects: ``[{"ts": iso, "temp": deg F}]`` (v3's hourly + 30-minute grid).

    Linear interpolation between the engine's points (15-minute for v4). ``anchor`` = (now, the live CA reading) closes
    the gap before the first point. A grid time outside ``[first, last]`` of the path is left out (no extrapolation: a
    decision sees "no data" rather than an invented value), so v4's 24 h horizon ends the list.
    """
    pts = sorted(points, key=lambda p: p[0])
    if anchor is not None and (not pts or anchor[0] < pts[0][0]):
        pts.insert(0, anchor)
    if not pts:
        return []
    tz = pts[0][0].tzinfo
    xs = [p[0].timestamp() for p in pts]
    out: list[dict[str, Any]] = []
    for g in grid:
        t = g if g.tzinfo is not None else g.replace(tzinfo=tz)
        x = t.timestamp()
        if x < xs[0] - 1e-6 or x > xs[-1] + 1e-6:
            continue
        if len(xs) == 1:
            v = pts[0][1]
        else:
            j = min(max(bisect.bisect_right(xs, x) - 1, 0), len(xs) - 2)
            x0, x1 = xs[j], xs[j + 1]
            v = pts[j][1] if x1 <= x0 else pts[j][1] + (pts[j + 1][1] - pts[j][1]) * (x - x0) / (x1 - x0)
        out.append({"ts": g.isoformat(), "temp": round(float(v), 1)})
    return out


def emitter_coast_from_state(
    model_dict: Mapping[str, Any],
    *,
    reading_f: float,
    mass_f: float | None,
    emitter_f: float,
    elapsed_min: float,
    on_min: float,
    outdoor_f: float,
    hour: float,
) -> tuple[float, float] | None:
    """Issue #1956: ``(minutes, peak_f)`` the radiator / underfloor model expects if the heating stopped now, from its
    stored emitter state ``elapsed_min`` ago advanced with the ``on_min`` heating minutes since. None without a model
    or with a time constant too small to matter. The one place outside the model that reads it for the limiter."""
    from . import emitter_limiter, predictor_emitter, predictor_v4  # noqa: PLC0415

    model = predictor_emitter.from_dict(dict(model_dict))
    if model is None:
        return None
    tau = float(model.house["tau_e"])
    if tau <= predictor_emitter.TAU_NEGLIGIBLE_H:
        return None
    emitter = emitter_limiter.live_emitter_f(
        float(emitter_f),
        q_h=float(model.house["q_h"]),
        tau_e_h=tau,
        heating_since_state_min=on_min,
        off_since_state_min=elapsed_min - on_min,
    )
    house = tuple(float(model.house[k]) for k in predictor_v4.HOUSE_KEYS)
    minutes, peak = predictor_emitter.coast(
        house,
        tau,
        float(reading_f),
        float(mass_f) if mass_f is not None else float(reading_f),
        emitter,
        out=float(outdoor_f),
        win=0.0,
        fan=0.0,
        hour=real_sun.for_model(hour, model.fit),
    )
    return float(minutes), float(peak)
