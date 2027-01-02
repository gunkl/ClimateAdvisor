"""What Climate Advisor learned from a heater's power sensor, and how it uses it: the Debug page's group (Issue #2149).

Occupant view: "I chose my plug's power sensor; what did it learn from it?" The settings it found, how fast the home
warms at each, which one the forecast counts on, and what the heating that taught it was. Read only; no decision reads
it. The plug's reading of this moment is not part of it: Home Assistant shows that already.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.util import dt as dt_util

from . import heater_power as hp
from . import heating_output, v4_shadow
from . import prediction_engines as pe
from .temperature import UNIT_SYMBOL, display_delta

#: Before anything is learned the recorded heating is read straight from the chart log, this far back.
_LEARNING_DAYS = 7


def _engine(coordinator: Any) -> tuple[Any, bool]:
    """``(the engine whose model learned the heater, whether the decisions read that engine)``: the main one, or while
    that is the older v3 (it does not read power) the house model that learns beside it."""
    config = coordinator.config
    main = pe.ENGINES.get(pe.primary_id(config))
    if main is not None and hasattr(main, "stored_state_of"):
        return main, True
    return pe.ENGINES[pe.ENGINE_EMITTER if pe.is_emitter_system(config) else pe.ENGINE_V4], False


def view(coordinator: Any) -> dict[str, Any] | None:
    """The group's values, temperatures in the zone's unit; None for a zone without a power sensor as Heating Output."""
    entity = heating_output.output_entity(coordinator.config)
    if entity is None:
        return None
    engine, in_use = _engine(coordinator)
    model = engine.stored_state_of(coordinator)
    ref = hp.reference_w(model)
    learning = _learning(coordinator, entity) if ref is None else None
    if ref is None and learning is None:
        return None
    if not in_use and not pe.is_running(coordinator.config, engine.id):
        return {"state": "not_running", "engine": engine.label}
    if ref is None:
        return learning
    unit = str(coordinator.config.get("temp_unit", "fahrenheit"))

    def speed(watts: float) -> float | None:
        """Degrees an hour the home gains from the heater at ``watts``, as every plan reads it."""
        rate = engine.control_model(hp.rebased(model, watts, v4_shadow.heat_gain_bounds()), {}).get("k_active_heat")
        return display_delta(float(rate), unit, 2) if isinstance(rate, int | float) else None

    top = hp.reference_w(model, hp.TOP_KEY) or ref
    now = coordinator.chart.heater_watts(ref) or ref
    found = model["fit"].get(hp.SEEN_KEY)
    found = found if isinstance(found, Mapping) else None
    listed = [(w, h) for w, h in found["settings"]] if found else [(w, None) for w in sorted({ref, top})]
    return {
        "state": "learned",
        "engine": engine.label,
        "in_use": in_use,
        "learned_at": model.get("fitted_at"),
        "unit": UNIT_SYMBOL.get(unit, UNIT_SYMBOL["fahrenheit"]),
        "usual_w": ref,
        "highest_w": top,
        "settings": [{"watts": w, "hours": h, "per_hour": speed(w)} for w, h in listed],
        "counts_on": {"watts": now, "times_usual": round(now / ref, 2), "per_hour": speed(now)},
        "recorded": {k: v for k, v in found.items() if k != "settings"} if found else None,
    }


def _learning(coordinator: Any, entity: str) -> dict[str, Any] | None:
    """Nothing learned in watts yet: how much heating with a reading there is, and how much it takes."""
    now = dt_util.now().timestamp()
    log = coordinator.chart.log
    rows = (log.rows_between(now - _LEARNING_DAYS * 86400.0, now + 1.0) or []) if log is not None else []
    found = hp.seen(hp.timed_rows(rows))
    if found is None and not heating_output.reads_power(coordinator.hass.states.get(entity)):
        return None  # a 0 to 100 output: nothing here is learned in watts
    return {"state": "learning", "recorded": found, "needs_hours": hp.MIN_LEVEL_S / 3600}
