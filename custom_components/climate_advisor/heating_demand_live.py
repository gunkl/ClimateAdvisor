"""Heating demand, live: gathers what ``heating_demand`` needs from one zone's coordinator (Issue #1987).

Read only and cheap (in-memory state, no file, no fit), so the sensor may ask on the event loop. The house model is the
radiator / underfloor model for those zones and the Standard model for forced air, whichever engine plans the zone. The
target is ``active_thresholds_for()['heat']``: the same number the Heat Threshold sensor shows, so a pre-heat, a
setback, a time-of-use period, Away and Radiant overshoot control are followed without a rule of their own here.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from . import heater_power, real_sun, v4_shadow
from . import heating_demand as hd
from . import prediction_engines as pe
from . import zone_capability as zc
from .current_hold import active_thresholds_for

_LOGGER = logging.getLogger(__name__)


def zone_can_heat(coordinator: Any) -> bool:
    """False only when the zone's thermostat says it cannot heat; a thermostat that says nothing yet (starting up,
    unavailable) counts as able to, so an outage never takes the sensor away."""
    service = coordinator.equipment.service()
    if not isinstance(service, zc.ZoneService) or service.reason(zc.FAMILY_HEAT) != zc.REASON_EQUIPMENT:
        return True
    return coordinator.v4.thermostat_modes_unknown() is True


def _model(coordinator: Any) -> tuple[Mapping[str, Any] | None, str | None]:
    """``(stored model, None)`` or ``(None, why it cannot be used)``."""
    config = coordinator.config
    emitter = pe.is_emitter_system(config)
    # The radiator / underfloor model is refitted for every such zone; the Standard model only while it is chosen.
    if not emitter and not pe.is_running(config, pe.ENGINE_V4):
        return None, hd.REASON_MODEL_OFF
    engine = pe.ENGINES[pe.ENGINE_EMITTER if emitter else pe.ENGINE_V4]
    stored = getattr(engine, "stored_state_of", engine.state_of)(coordinator)
    if not isinstance(stored, Mapping) or not pe.usable(engine, coordinator):
        return None, hd.REASON_NO_MODEL
    # Issue #2149: the demand stays a share of the heater's highest setting, whichever one it runs at now
    top = heater_power.reference_w(stored, heater_power.TOP_KEY)
    return heater_power.rebased(stored, top, v4_shadow.heat_gain_bounds()), None


def _answer(coordinator: Any, now: datetime, last: int | None) -> hd.HeatingDemand:
    service = coordinator.equipment.service()
    if not service.serves(zc.FAMILY_HEAT) and not service.released(zc.FAMILY_HEAT):
        return hd.HeatingDemand(0, hd.REASON_HEATING_OFF)
    state, why = _model(coordinator)
    if state is None:
        return hd.HeatingDemand(None, why or hd.REASON_NO_MODEL)
    house = state["house"]
    check = state.get(hd.CHECK_KEY)
    error = check.get("error_pts") if isinstance(check, Mapping) else None
    why = hd.not_learned_reason(house, check)
    if why is not None:
        return hd.HeatingDemand(None, why, error)
    if coordinator.openings.any_settled_open():
        return hd.HeatingDemand(last, hd.REASON_HELD_WINDOW, error)
    if coordinator.fireplace.burning:
        return hd.HeatingDemand(last, hd.REASON_HELD_FIRE, error)
    target = active_thresholds_for(coordinator, now)["heat"]
    indoor, outdoor = coordinator.readings.indoor_temp(), coordinator._last_outdoor_temp
    if target is None or indoor is None or outdoor is None:
        return hd.HeatingDemand(None, hd.REASON_NO_READING, error)
    percent = hd.demand_percent(
        house,
        target=float(target),
        indoor=float(indoor),
        outdoor=float(outdoor),
        hour=real_sun.for_model(real_sun.with_sun(now.hour + now.minute / 60.0, now), state.get("fit")),
    )
    return hd.HeatingDemand(round(percent), hd.REASON_OK, error)


def heating_demand_now(coordinator: Any, last: int | None = None, now: datetime | None = None) -> hd.HeatingDemand:
    """The zone's heating demand now. ``last`` is the last number shown, kept while a window is open or a fire burns.
    Never raises: a fault leaves the sensor empty."""
    try:
        return _answer(coordinator, now or dt_util.now(), last)
    except Exception:  # noqa: BLE001 - a display read never breaks the state write
        _LOGGER.debug("heating demand unavailable", exc_info=True)
        return hd.HeatingDemand(None, hd.REASON_NO_READING)
