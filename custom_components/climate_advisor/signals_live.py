"""The "recommended" answers a zone gives to the home's own automations (Issues #1749, #1914, #1940).

Occupant view: open the windows now, run the outdoor-air ventilation now, run the whole-house fan now. Climate Advisor
only says so; shades, dampers and extra fans are the home's own automations to run.

Read only: the plan and the engine have already decided; the pure halves (``timeline_surfaces``,
``ventilation_signal``, ``whf_signal``) apply what holds at this moment.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from .comfort_band import resolve_active_band
from .const import CONF_FAN_MODE, FAN_MODE_WHOLE_HOUSE
from .timeline_surfaces import CardLive, WindowsRecommendation
from .timeline_surfaces import windows_recommendation as plan_windows_recommendation
from .ventilation_signal import VentilationRecommendation
from .ventilation_signal import ventilation_recommendation as plan_ventilation_recommendation
from .whf_signal import WhfSignal, decide_whf_signal
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator
    from .humidity_facts import HumidAirVerdict
    from .outdoor_air_live import OutdoorAirLive
    from .readings_live import ReadingsLive
    from .timeline_live import TimelineLive

_LOGGER = logging.getLogger(__name__)


class SignalsHost(ZoneHost):
    """What only this part asks of its zone. All of it is read."""

    @property
    def readings(self) -> ReadingsLive:
        return self._c.readings

    @property
    def timeline(self) -> TimelineLive:
        return self._c.timeline

    @property
    def outdoor_air(self) -> OutdoorAirLive:
        return self._c.outdoor_air

    @property
    def outdoor_now(self) -> float | None:
        """The last outdoor reading."""
        return self._c._last_outdoor_temp

    def windows_opened_today(self) -> bool:
        """Today a window was opened and has not been closed since."""
        return self._c._economizer_windows_open()

    def outdoor_direction_ok(
        self, outdoor: float | None, indoor: float | None, heat: float, cool: float, *, humid: HumidAirVerdict | None
    ) -> bool:
        """Whether the outdoor air moves the house the right way, within these comfort edges."""
        return self._c._outdoor_direction_ok(outdoor, indoor, heat, cool, humid=humid)


class SignalsLive(ZonePart):
    """What one zone recommends now, and who wants to hear when that may have changed."""

    host: SignalsHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = SignalsHost(coordinator)
        # Issue #1749: the entities' refresh callbacks (the tick and the planning steps call them)
        self._listeners: list[Callable[[], None]] = []

    def card_live(self) -> CardLive | None:
        """The live readings the Next Action card applies on top of the plan (None when they cannot be read).

        One builder for the plan list's veto and the Windows recommended sensor, so they read the same moment."""
        c = self.host.classification
        if c is None:
            return None
        indoor = self.host.readings.indoor_temp()
        outdoor = self.host.outdoor_now
        ae = self.host.engine
        armed = self.host.decide_sync(ae._resolved_comfort_band, c) if ae is not None else None
        if armed is None:
            armed = resolve_active_band(c, self.host.config, occupancy_mode=self.host.occupancy_mode, now=dt_util.now())
        humid = self.host.outdoor_air.humid_blocks()
        return CardLive(
            unit=self.host.config.get("temp_unit", "fahrenheit"),
            indoor=indoor,
            outdoor=outdoor,
            windows_open=bool(self.host.any_sensor_open()),
            direction_ok=bool(self.host.outdoor_direction_ok(outdoor, indoor, armed.floor, armed.ceiling, humid=humid)),
            heat_side_veto=outdoor is not None and indoor is not None and outdoor < indoor,
            armed_heat=armed.floor,
            armed_cool=armed.ceiling,
            humid_dp_f=humid.outdoor_dp_f if humid is not None else None,
            outdoor_air_blocked=self.host.outdoor_air.blocked(),  # Issue #1867
        )

    def windows_recommendation(self) -> WindowsRecommendation | None:
        """The Windows recommended sensor's answer (Issue #1749), or None while there is no plan (unavailable).

        Read-only, from the one plan every surface reads (``TimelineLive.shown``, the latched timeline) and the live
        readings the Next Action card uses (``card_live``): ``timeline_surfaces.windows_recommendation``. Never raises.
        """
        tl = self.host.timeline.shown(live=False)
        if tl is None:
            return None
        try:
            live = self.card_live()
            return None if live is None else plan_windows_recommendation(tl, dt_util.now(), live)
        except Exception:  # noqa: BLE001 - a sensor reads as unavailable rather than fail the state write
            _LOGGER.debug("windows recommendation unavailable", exc_info=True)
            return None

    def ventilation_recommendation(self) -> VentilationRecommendation | None:
        """The Outdoor-air ventilation recommended sensor's answer (Issue #1914), or None while there is no plan
        (unavailable). The plan's periods with the live vetoes the Windows recommended sensor applies (``card_live``).
        Never raises."""
        plan = self.host.outdoor_air.current_ventilation_plan()
        if plan is None:
            return None
        try:
            return plan_ventilation_recommendation(plan, dt_util.now(), self.card_live())
        except Exception:  # noqa: BLE001 - a sensor reads as unavailable rather than fail the state write
            _LOGGER.debug("ventilation recommendation unavailable", exc_info=True)
            return None

    def whole_house_fan_recommendation(self) -> WhfSignal | None:
        """The "Whole-house fan recommended" signal (Issue #1940); None when it does not apply (no engine, a fan mode
        other than the whole-house fan) or cannot be read (the entity is unavailable then). Asked with the
        zone's facts (``decide_sync``), like every engine decision."""
        ae = self.host.running_engine
        if ae is None or self.host.config.get(CONF_FAN_MODE) != FAN_MODE_WHOLE_HOUSE:
            return None
        try:
            facts = self.host.decide_sync(
                ae.natural_vent.whole_house_fan_signal_facts,
                economizer_windows_open=self.host.windows_opened_today(),
                current_hour=dt_util.now().hour,
            )
            return decide_whf_signal(facts) if facts is not None else None
        except Exception:  # noqa: BLE001 - a display signal never breaks the entity
            _LOGGER.debug("whole-house fan recommended signal unavailable", exc_info=True)
            return None

    def async_add_listener(self, refresh: Callable[[], None]) -> Callable[[], None]:
        """Register an entity's refresh for the Windows recommended answer (Issue #1749); returns its remover. The
        other between-cycle signals ride the same list (Outdoor-air ventilation, #1914; Whole-house fan, #1940).

        The entity decides whether the answer changed against what it last wrote, so nothing here keeps a copy
        of it that a second writer (the entity's own timer) could leave stale."""
        listeners = self._listeners
        listeners.append(refresh)

        def _remove() -> None:
            if refresh in listeners:
                listeners.remove(refresh)

        return _remove

    def push(self) -> None:
        """Ask the Windows recommended entities to re-read the answer between cycles (Issue #1749).

        The cycle's own listener update covers its result; this covers a plan that changed, a live reading that moved
        or a period that began or ended in between (the 5-minute tick, the occupancy and briefing planning steps).
        Each entity writes only when its answer changed. Never raises."""
        for refresh in list(self._listeners):
            try:
                refresh()
            except Exception:  # noqa: BLE001 - a display refresh must never break the tick
                _LOGGER.debug("windows recommendation refresh failed", exc_info=True)
