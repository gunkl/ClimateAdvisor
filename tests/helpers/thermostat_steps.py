"""Give a stand-in coordinator the real steps of the thermostat listener (Issue #2122).

``_async_thermostat_changed`` calls its steps by name. A ``MagicMock`` answers such a call with another mock, so a test
that binds the real listener onto a stand-in binds the steps too.
"""

from __future__ import annotations

import types
from typing import Any

THERMOSTAT_STEPS = (
    "_take_in_thermostat_event",
    "_log_change_provenance",
    "_async_track_equipment",
    "_async_follow_temperature",
    "_async_follow_blower",
    "_note_blower_edge",
    "_clear_fan_flag_after_off",
    "_async_chart_thermostat_change",
)


def bind_thermostat_listener(coord: Any, coordinator_class: type) -> None:
    for name in ("_async_thermostat_changed", *THERMOSTAT_STEPS):
        setattr(coord, name, types.MethodType(getattr(coordinator_class, name), coord))
