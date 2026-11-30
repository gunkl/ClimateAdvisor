"""A short per-zone cooldown for actions any household member can trigger and that cost something.

Sending the briefing pushes a real notification and ``dump_diagnostics`` writes about 70 KB to the Home Assistant
log. Both are open to non-administrators (the dashboard button, the service), so a stuck automation or a bored
visitor could flood phones and the log. One claim per zone and action per window stops that; the caller answers a
refused claim with its own translated error naming the seconds left.

The stamps live on a weak map keyed by the zone's coordinator, so they go away with the zone and never outlive it.
"""

from __future__ import annotations

import math
import time
from typing import Any
from weakref import WeakKeyDictionary

# Seconds between two sends of the briefing notification (REST ``send_briefing`` and service ``resend_briefing``).
BRIEFING_COOLDOWN_SECONDS = 60.0
# Seconds between two diagnostic dumps to the log.
DIAGNOSTICS_COOLDOWN_SECONDS = 30.0

ACTION_BRIEFING = "briefing"
ACTION_DIAGNOSTICS = "diagnostics"

_LAST_CLAIM: WeakKeyDictionary[Any, dict[str, float]] = WeakKeyDictionary()


def claim(coordinator: Any, action: str, seconds: float) -> int:
    """Start ``action`` for this zone: 0 when allowed (the window starts now), else the whole seconds left."""
    now = time.monotonic()
    stamps = _LAST_CLAIM.setdefault(coordinator, {})
    last = stamps.get(action)
    if last is not None and 0 <= now - last < seconds:
        return max(1, math.ceil(seconds - (now - last)))
    stamps[action] = now
    return 0


def release(coordinator: Any, action: str) -> None:
    """Forget a claim whose action failed, so a retry is not refused for the rest of the window."""
    _LAST_CLAIM.get(coordinator, {}).pop(action, None)
