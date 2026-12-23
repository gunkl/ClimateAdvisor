"""How hard the heating really works, for a device that modulates (Issue #1987, alpha).

Occupant view: a boiler or heat pump that runs for hours at a third of its power looks, on the thermostat, exactly like
one running flat out, so Climate Advisor learns a heater that is far too weak. With "Heating Output" naming an entity
that reads 0 to 100, every chart row written while the main thermostat heats says how hard it worked, and the nightly
fits (the standard model and the radiator / underfloor model) count that share instead of "all of it".

Chart row column ``heat_out``: a 0..1 share, or ``null`` when the entity could not be read (that time is left out of
the fits, never counted as full power). No setting, not heating, or the extra thermostat's row: no column, so rows and
fits are unchanged. ``predictor_v4.samples_from_chart_log`` is the one reader. Pure: no Home Assistant import, no I/O.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .const import CONF_HEATING_OUTPUT_ENTITY
from .ventilation import level_scale

HEATING = "heating"
#: A new chart row is written (on the 5-minute tick) when the output moved at least this far since the last row.
ROW_MIN_CHANGE = 0.1


def output_entity(config: Mapping[str, Any] | None) -> str | None:
    """The zone's Heating Output entity, or None when the setting is not used."""
    value = config.get(CONF_HEATING_OUTPUT_ENTITY) if isinstance(config, Mapping) else None
    return value if isinstance(value, str) and value else None


def row_column(
    get_state: Callable[[str], Any], config: Mapping[str, Any] | None, *, action: str, source: str | None
) -> dict[str, float | None]:
    """``{"heat_out": share or None}`` for a chart row, or ``{}`` when the row carries no column.

    ``action`` / ``source`` are the row's own: the heating action it records and the thermostat it describes. The
    output belongs to the main thermostat, so a row of the extra one never carries it."""
    entity = output_entity(config)
    if entity is None or config is None or action != HEATING or source != config.get("climate_entity"):
        return {}
    share = level_scale(get_state(entity))
    return {"heat_out": None if share is None else round(share, 3)}


def needs_row(last_row: Mapping[str, Any] | None, column: Mapping[str, float | None]) -> bool:
    """True when the output now differs enough from what the last chart row says (or became readable / unreadable)."""
    if "heat_out" not in column:
        return False
    if last_row is None or "heat_out" not in last_row:
        return True
    now, before = column["heat_out"], last_row["heat_out"]
    if now is None or not isinstance(before, int | float):
        return (now is None) != (not isinstance(before, int | float))
    return abs(now - before) >= ROW_MIN_CHANGE - 1e-9
