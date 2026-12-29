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
    "_recognise_own_command",
    "_async_judge_mode_change",
    "_mode_override_candidates",
    "_async_follow_blower",
    "_note_blower_edge",
    "_clear_fan_flag_after_off",
    "_async_chart_thermostat_change",
    "_thermostat_fan_turned_off",
    "_async_judge_setpoint_change",
    "_changed_setpoint",
    "_is_occupant_setpoint",
    "_setpoint_change_ignored",
    "_record_observed_setpoint",
    "_count_setpoint_override",
    "_register_setpoint_override",
    "_judge_fan_mode_change",
    "_register_fan_mode_change",
)


def bind_thermostat_listener(coord: Any, coordinator_class: type) -> None:
    for name in ("_async_thermostat_changed", *THERMOSTAT_STEPS):
        setattr(coord, name, types.MethodType(getattr(coordinator_class, name), coord))
