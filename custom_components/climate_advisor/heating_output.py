"""How hard the heating really works, for a device that modulates (Issue #1987, alpha).

Occupant view: a boiler or heat pump that runs for hours at a third of its power looks, on the thermostat, exactly like
one running flat out, so Climate Advisor learns a heater that is far too weak. With "Heating Output" naming an entity
that reads 0 to 100, every chart row written while the main thermostat heats says how hard it worked, and the nightly
fits (the standard model and the radiator / underfloor model) count that share instead of "all of it".

Chart row column ``heat_out``: a 0..1 share, or ``null`` when the entity could not be read (that time is left out of
the fits, never counted as full power). No setting, not heating, or the extra thermostat's row: no column, so rows and
fits are unchanged. ``predictor_v4.samples_from_chart_log`` is the one reader.

Issue #2149 (alpha): the entity may also be a power sensor (recognised by its unit), for an electric heater with more
than one setting. The row then carries ``heat_w``, the watts themselves, instead; ``heater_power`` makes sense of them.
No I/O.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Any

from . import heater_power
from .const import CONF_HEATING_OUTPUT_ENTITY
from .ventilation import level_scale

HEATING = "heating"
#: A new chart row is written (on the 5-minute tick) when the output moved at least this far since the last row.
ROW_MIN_CHANGE = 0.1


def output_entity(config: Mapping[str, Any] | None) -> str | None:
    """The zone's Heating Output entity, or None when the setting is not used."""
    value = config.get(CONF_HEATING_OUTPUT_ENTITY) if isinstance(config, Mapping) else None
    return value if isinstance(value, str) and value else None


def _watts(state: Any) -> tuple[bool, float | None]:
    """``(the entity reads a power, its watts or None while it cannot be read)``."""
    unit = (getattr(state, "attributes", None) or {}).get("unit_of_measurement")
    if not isinstance(unit, str) or unit == "%":
        return False, None
    from homeassistant.util.unit_conversion import PowerConverter  # noqa: PLC0415 - only for an entity with a unit

    if unit not in PowerConverter.VALID_UNITS:
        return False, None
    try:
        value = float(state.state)
    except TypeError, ValueError:
        return True, None
    if not math.isfinite(value):
        return True, None
    return True, round(max(0.0, PowerConverter.convert(value, unit, "W")), 1)


def reads_power(state: Any) -> bool:
    """Whether an entity's state is a power (W, kW) and not a 0 to 100 output."""
    return _watts(state)[0]


def row_column(
    get_state: Callable[[str], Any], config: Mapping[str, Any] | None, *, action: str, source: str | None
) -> dict[str, float | None]:
    """``{"heat_out": share or None}`` for a chart row (``{"heat_w": watts or None}`` with a power sensor), or ``{}``
    when the row carries no column.

    ``action`` / ``source`` are the row's own: the heating action it records and the thermostat it describes. The
    output belongs to the main thermostat, so a row of the extra one never carries it."""
    entity = output_entity(config)
    if entity is None or config is None or action != HEATING or source != config.get("climate_entity"):
        return {}
    state = get_state(entity)
    is_power, watts = _watts(state)
    if is_power:
        return {heater_power.WATTS_COLUMN: watts}
    share = level_scale(state)
    return {"heat_out": None if share is None else round(share, 3)}


def needs_row(last_row: Mapping[str, Any] | None, column: Mapping[str, float | None]) -> bool:
    """True when the output now differs enough from what the last chart row says (or became readable / unreadable)."""
    if not column:
        return False
    ((name, now),) = column.items()
    if last_row is None or name not in last_row:
        return True
    before = last_row[name]
    if now is None or not isinstance(before, int | float):
        return (now is None) != (not isinstance(before, int | float))
    # watts have no "full": the change counts against the larger of the two
    full = max(now, before) if name == heater_power.WATTS_COLUMN else 1.0
    return now != before and abs(now - before) >= ROW_MIN_CHANGE * full - 1e-9
