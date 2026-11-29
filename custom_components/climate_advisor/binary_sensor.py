"""Binary sensor platform for Climate Advisor: Windows recommended (Issue #1749).

Occupant view: Home Assistant can only read Climate Advisor's window advice as text (Your Next Action, the briefing,
the dashboard's Next 24 hours). This sensor is the same advice as a state an automation can use: ``on`` when the plan
says the windows should be open now, ``off`` when they should be closed or kept closed (humid air, warming outside, too
cool, no window period), unavailable while there is no plan yet (startup before the first plan, no forecast).

It reads the one plan the other surfaces read (``coordinator.windows_recommendation()`` ->
``timeline_surfaces.windows_recommendation``: the chart strip's "Win plan" row, with the Next Action card's live rule on
top); nothing is planned or decided here, and it is the plan's recommendation, not the door/window contact sensors'
state (Contact Sensors says what is open; this says what the plan wants).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time

from .coordinator import ClimateAdvisorCoordinator
from .entity import ClimateAdvisorEntity
from .timeline_surfaces import WindowsRecommendation
from .zone_registry import ClimateAdvisorConfigEntry

# Coordinator-driven: entities never poll on their own, so no limit on parallel updates (quality scale, #1637).
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ClimateAdvisorConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Climate Advisor binary sensors from a config entry."""
    coordinator: ClimateAdvisorCoordinator = entry.runtime_data
    async_add_entities([ClimateAdvisorWindowsRecommendedBinarySensor(coordinator, entry)])


class ClimateAdvisorWindowsRecommendedBinarySensor(ClimateAdvisorEntity, BinarySensorEntity):
    """``on`` while the plan says the windows should be open now (Issue #1749).

    Attributes: ``next_open`` / ``next_close`` (ISO timestamps or None: the plan's next window-open and window-close
    steps), ``reason`` (a stable code, see ``timeline_surfaces.WINDOWS_REASONS``; translated by Home Assistant from
    ``state_attributes.reason``) and ``planned_today`` (a window period starts later today).
    """

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor (unique id ``<entry_id>_windows_recommended``, name from strings.json)."""
        super().__init__(coordinator, entry, "windows_recommended")
        self._boundary_cancel: Callable[[], None] | None = None
        self._shown: tuple[Any, ...] | None = None

    def _answer(self) -> WindowsRecommendation | None:
        """The plan's answer now, or None while there is no plan."""
        return self.coordinator.windows_recommendation()

    @property
    def available(self) -> bool:
        """Unavailable until the first plan exists (startup, no forecast), and while an update failed."""
        return bool(super().available) and self._answer() is not None

    @property
    def is_on(self) -> bool | None:
        """True when the plan says the windows should be open now; None (unknown) without a plan."""
        answer = self._answer()
        return None if answer is None else answer.on

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The plan's next open and close, the reason code and whether a period is planned later today."""
        answer = self._answer()
        if answer is None:
            return {}
        return {
            "next_open": answer.next_open.isoformat() if answer.next_open is not None else None,
            "next_close": answer.next_close.isoformat() if answer.next_close is not None else None,
            "reason": answer.reason,
            "planned_today": answer.planned_today,
        }

    # --- Fresh between cycles ---------------------------------------------------------------------------------------
    # The cycle writes the state with every other entity. Between cycles two things move the answer: the plan's own
    # steps (a window step can fall at any minute, 7:14 PM) and the live readings the card judges them against. One
    # timer at the next open or close step moves the state on time; the coordinator's 5-minute tick and its
    # out-of-cycle planning steps ask the entity to re-read, and it writes only when its answer changed.

    def _signature(self) -> tuple[Any, ...] | None:
        """What the entity shows now, to tell a changed answer from an unchanged one."""
        answer = self._answer()
        return (
            None
            if answer is None
            else (answer.on, answer.reason, answer.next_open, answer.next_close, answer.planned_today)
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """The cycle's write: also remember what was shown and arm the timer for the plan's next step."""
        self._shown = self._signature()
        super()._handle_coordinator_update()
        self._arm_boundary()

    @callback
    def _refresh(self) -> None:
        """Re-read the answer between cycles and write only when it changed."""
        signature = self._signature()
        if signature != self._shown:
            self._shown = signature
            self.async_write_ha_state()
        self._arm_boundary()

    async def async_added_to_hass(self) -> None:
        """Follow the coordinator's between-cycle refreshes and arm the first timer (the cycle may have run)."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_windows_recommendation_listener(self._refresh))
        self._shown = self._signature()
        self._arm_boundary()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel the boundary timer when the zone unloads."""
        self._cancel_boundary()
        await super().async_will_remove_from_hass()

    def _cancel_boundary(self) -> None:
        if self._boundary_cancel is not None:
            self._boundary_cancel()
            self._boundary_cancel = None

    def _arm_boundary(self) -> None:
        self._cancel_boundary()
        answer = self._answer()
        if answer is None:
            return
        times = [t for t in (answer.next_open, answer.next_close) if t is not None]
        if times:
            self._boundary_cancel = async_track_point_in_time(self.hass, self._boundary_reached, min(times))

    @callback
    def _boundary_reached(self, _now: Any) -> None:
        """The plan's next open or close step is due: re-read, write the flip and arm the next timer."""
        self._boundary_cancel = None
        self._refresh()
