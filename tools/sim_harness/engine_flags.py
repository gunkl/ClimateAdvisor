"""Read an engine flag by the name recordings use. No Home Assistant import, no stubs: the runner seam reads it."""

from __future__ import annotations

from typing import Any

# Flags that live with their owner; recordings and scenarios keep the names they were made with.
_OWNED_FLAGS = {
    "_fan_active": ("fan_owner", "active"),
    "_fan_override_active": ("fan_owner", "override_active"),
    "_fan_manual_origin_unclosed": ("fan_owner", "fan_manual_origin_unclosed"),
    "_economizer_active": ("window_cooling", "running"),
    "_economizer_phase": ("window_cooling", "phase"),
    "_natural_vent_active": ("natural_vent", "active"),
    "_nat_vent_soft_start": ("natural_vent", "soft_start"),
    "_nat_vent_outdoor_exit_time": ("natural_vent", "outdoor_exit_time"),
}


def engine_flag(engine: Any, name: str, default: Any = None) -> Any:
    """An engine flag by the name recordings use."""
    if name in _OWNED_FLAGS:
        owner, flag = _OWNED_FLAGS[name]
        return getattr(getattr(engine, owner, None), flag, default)
    return getattr(engine, name, default)
