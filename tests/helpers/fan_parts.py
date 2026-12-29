"""Give a stand-in coordinator the real fan parts (Issue #2122).

A real coordinator builds them itself (``PartSlot``). A ``MagicMock`` answers ``coord.fan`` with another mock, so a
test that drives the real fan code on a stand-in attaches the parts first, then replaces what it needs to.
"""

from __future__ import annotations

from typing import Any

from custom_components.climate_advisor.fan_live import FanLive
from custom_components.climate_advisor.fan_remote_live import FanRemoteLive
from custom_components.climate_advisor.whf_safety_live import WhfSafetyLive


def attach_fan_parts(coord: Any) -> Any:
    coord.fan = FanLive(coord)
    coord.fan_remote = FanRemoteLive(coord)
    coord.whf_safety = WhfSafetyLive(coord)
    return coord
