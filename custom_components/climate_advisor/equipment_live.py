"""Which of heating and cooling the zone serves, now and today, and why not (Issues #1544, #1699).

Occupant view: a zone that cannot cool now (no cooling equipment, a cool lockout, the Heat-only season) is never
promised cooling by the plan, the briefing or the chart.

Read only: the engine decides what the equipment may do; ``zone_capability`` is the pure half.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from . import zone_capability as zc
from .time_utils import aware_le
from .zone_part import ZonePart

_LOGGER = logging.getLogger(__name__)


class EquipmentLive(ZonePart):
    """What one zone's equipment can do for the house, as every surface tells it."""

    def service(self) -> zc.ZoneService:
        """Issue #1544: the families the plan, briefing, promises and judges may count on (the engine's
        ``zone_service()``). Both when there is no engine or it cannot answer: every surface then behaves as before."""
        engine = self.host.running_engine
        fn = getattr(engine, "zone_service", None)
        if fn is None:
            return zc.FULL_SERVICE
        try:
            value = fn()
        except Exception:  # noqa: BLE001 - a display read must never break the update cycle
            _LOGGER.debug("Zone service unavailable", exc_info=True)
            return zc.FULL_SERVICE
        return value if isinstance(value, zc.ZoneService) else zc.FULL_SERVICE

    def day_service(self, now: datetime | None = None) -> zc.ZoneService:
        """Issue #1544 (review): the zone service for DAY-LEVEL surfaces (the briefing, the day mode it shows, the
        daily record's ``hvac_mode_recommended``).

        Occupant view: in a desert summer with a 60 °F cool lockout, the 06:30 briefing (dawn 57 °F, high 98 °F) must
        not say "no cooling today" while the AC runs all afternoon once the lockout releases. An OUTDOOR lockout is
        projected over the rest of today's hourly forecast with the same hysteresis the engine steps
        (``step_cool_lockout`` / ``step_heat_lockout``); if the forecast releases it today the family counts as served
        for the day. Missing equipment and the season setting are not time-varying and stay as they are; with no
        forecast the momentary answer stands.
        """
        service = self.service()
        if service.full:
            return service
        engine = self.host.running_engine
        thresholds_fn = getattr(engine, "_zone_lockout_thresholds_f", None)
        if thresholds_fn is None:
            return service
        try:
            cool_thr, heat_thr = thresholds_fn()
        except Exception:  # noqa: BLE001 - a display read: keep the momentary answer
            return service
        now = now if now is not None else dt_util.now()
        today = dt_util.as_local(now).date()
        hours = [
            float(t)
            for d, t in self.host.weather.points()
            if isinstance(t, (int, float)) and aware_le(now, d) and dt_util.as_local(d).date() == today
        ]
        served = {"heat": service.heat, "cool": service.cool}
        for family, threshold, step in (
            ("cool", cool_thr, zc.step_cool_lockout),
            ("heat", heat_thr, zc.step_heat_lockout),
        ):
            if served[family] or service.reason(family) != zc.REASON_OUTDOOR_LOCKOUT or threshold is None:
                continue
            engaged = True
            for temp in hours:
                engaged = step(engaged, temp, threshold)
                if not engaged:
                    served[family] = True
                    break
        if served["heat"] == service.heat and served["cool"] == service.cool:
            return service
        return dataclasses.replace(
            service,
            heat=served["heat"],
            cool=served["cool"],
            heat_reason=None if served["heat"] else service.heat_reason,
            cool_reason=None if served["cool"] else service.cool_reason,
        )

    def band_advisory(self) -> dict[str, str] | None:
        """Issue #1544: ``{"family", "reason"}`` of the edge the zone does not serve now (cool first), or None."""
        unserved = self.service().unserved_reason()
        if unserved is None:
            return None
        return {"family": unserved[0], "reason": unserved[1]}

    def capability_snapshot(self) -> dict[str, Any] | None:
        """Issue #1699: the effective heat / cool availability and reasons (diagnostics), or None without an engine."""
        engine = self.host.running_engine
        fn = getattr(engine, "zone_capability_snapshot", None)
        if fn is None:
            return None
        try:
            value = fn()
        except Exception:  # noqa: BLE001 - diagnostics must never raise
            _LOGGER.debug("Zone capability snapshot unavailable", exc_info=True)
            return None
        return value if isinstance(value, dict) else None
