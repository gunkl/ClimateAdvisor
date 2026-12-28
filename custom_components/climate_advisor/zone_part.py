"""Zone parts: how one feature plugs into the coordinator.

The coordinator runs the zone (startup, the planning cycle, shutdown). Each feature is a part: one class in its own
module that owns that feature's rules, state and timers, and reaches the zone only through ``ZoneHost``.

Adding a feature takes a module with a ``ZonePart`` subclass, a ``PartSlot`` on the coordinator class and its name in
the coordinator's ``ZONE_PARTS``. The coordinator then restores, starts, updates, saves and stops it with the others.
How to write one and how to move an older feature out: ``docs/zone-parts-spec.md``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, overload

from .automation import _refuse_if_shut_down
from .engine_inputs import decide, decide_sync

if TYPE_CHECKING:
    import asyncio

    from homeassistant.core import HomeAssistant, State

    from .automation import AutomationEngine
    from .classifier import DayClassification
    from .coordinator import ClimateAdvisorCoordinator
    from .early_start_live import EarlyStartLive
    from .safety_hold import SafetyHold
    from .scheduler import TouPeak

_LOGGER = logging.getLogger(__name__)


class ZoneHost:
    """What a part may ask of its zone. Every read is live: nothing is copied or cached here.

    Extend it only with something a part really needs, under a name that says what it is for the home. A part never
    gets the coordinator itself, and never changes a value another part or the coordinator owns.
    """

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        self._c = coordinator

    # ---- the zone ----

    @property
    def hass(self) -> HomeAssistant:
        return self._c.hass

    @property
    def config(self) -> dict[str, Any]:
        return self._c.config

    @property
    def engine(self) -> AutomationEngine:
        return self._c.automation_engine

    @property
    def occupancy_mode(self) -> str:
        return self._c._occupancy_mode

    @property
    def classification(self) -> DayClassification | None:
        return self._c._current_classification

    @property
    def entry_id(self) -> str:
        return self._c._entry_id

    @property
    def title(self) -> str:
        """The zone's name, for notices and Activity."""
        return self._c._indoor_zone_title()

    @property
    def log_id(self) -> str:
        """What log lines call the zone."""
        return self._c._zone_log_id()

    def indoor_temp(self) -> float | None:
        return self._c._get_indoor_temp()

    @property
    def outdoor_temp(self) -> float | None:
        """The last outdoor temperature read."""
        return self._c._last_outdoor_temp

    def thermostat_state(self) -> State | None:
        """The state of the thermostat Climate Advisor controls now."""
        return self._c.hass.states.get(self._c._control_climate_entity())

    def thermostat_step(self) -> Any:
        """The thermostat's temperature step (its own unit), None when it tells none."""
        return self._c._thermostat_target_temp_step()

    def hvac_minutes_today(self) -> float:
        """How long heating or cooling ran today, the run under way included."""
        self._c._flush_hvac_runtime()
        record = self._c._today_record
        return record.hvac_runtime_minutes if record else 0.0

    def main_sensor_f(self) -> float | None:
        """The main sensor's own reading, never the bedroom sensor's."""
        return self._c._get_indoor_temp_with_provenance().primary_value

    def outdoor_at(self, when: datetime) -> float | None:
        return self._c._outdoor_forecast_at(when)

    def any_sensor_open(self) -> bool:
        """Whether a monitored door or window is open now."""
        return self._c._any_sensor_open()

    @property
    def away_delay_running(self) -> bool:
        """Everybody just left and the away temperatures are not in force yet."""
        return self._c._occupancy_away_timer_cancel is not None

    # ---- the plan ----

    @property
    def pending_schedule_times(self) -> Mapping[str, str]:
        """Wake-up and bedtime changes that wait for their next event."""
        return self._c._pending_schedule_times

    @property
    def pre_cool_at(self) -> datetime | None:
        """When tonight's overnight pre-cool starts."""
        return self._c._pre_cool_trigger_dt

    @property
    def early(self) -> EarlyStartLive | None:
        return self._c.early

    def hold_at(self) -> Callable[[datetime, str], SafetyHold | None]:
        return self._c._hold_at()

    def safety_hold_now(self, now: datetime) -> SafetyHold | None:
        """The hold at the safe temperatures in force now ("When away: Off", or a linked zone's turn)."""
        return self._c._engine_safety_hold_now(now)

    def learned_model(self) -> dict[str, Any] | None:
        """The learned rates that lead times may use now."""
        return self._c.control_thermal_model(self._c._thermal_model)

    def house_stepper(self) -> Any:
        return self._c.control_house_stepper()

    # ---- high-cost periods ----

    def peak_at(self, at: datetime | None = None) -> TouPeak:
        return self._c.tou.peak_at(at)

    def peak_windows(self, now: datetime, horizon: timedelta) -> tuple[TouPeak, ...]:
        return self._c.tou.peak_windows(now, horizon)

    def peak_holds(self, mode: str) -> bool:
        """Whether a period set to Lower or Off holds the ``mode`` edge now."""
        return self._c.tou.peak_holds(mode)

    def bank_allowed(self, mode: str | None) -> bool:
        """Whether the zone may pre-heat or pre-cool on this side now (no lockout, season or missing equipment)."""
        return self._c.tou.bank_allowed(mode)

    def resolve_schedules(self) -> None:
        self._c.tou.resolve()

    # ---- doing something ----

    def starting_up(self, what: str) -> bool:
        """True (and logged) while the zone settles after a restart: the first write then reads the band itself."""
        return self._c._suppress_during_startup_coalescing(what)

    @property
    def settling(self) -> bool:
        """The zone settles after a restart (``starting_up`` without the log line)."""
        return bool(getattr(self._c, "_startup_coalesce_active", False))

    def refuse_if_shut_down(self, action: str) -> bool:
        """True (and logged) when the zone is shut down or Home Assistant stops. Ask it before every service call."""
        from .coordinator import _coordinator_label

        return _refuse_if_shut_down(self._c, action, label=_coordinator_label)

    async def decide(self, method: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
        """Call an engine decision method with the zone's facts passed in (``engine_inputs.decide``)."""
        return await decide(self._c, method, *args, **kwargs)

    def decide_sync(self, method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return decide_sync(self._c, method, *args, **kwargs)

    async def apply_band(self) -> None:
        """Tell the thermostat the temperatures in force now, as the next planning cycle would."""
        await self._c._reapply_classification_after_tou_change()

    async def apply_occupancy(self, mode: str) -> None:
        await self._c._run_occupancy_handler(mode)

    def refresh_cards(self) -> None:
        """Status and the next steps follow now. Nothing is written to the thermostat."""
        self._c._push_tou_bank_card_status()

    def update_entities(self) -> None:
        """The zone's entities show their values again; nothing is planned."""
        self._c.async_update_listeners()

    def add_chart_row(self) -> None:
        """The band changes now: the chart's history gets a row at this minute."""
        self._c._append_occupancy_chart_row(None)

    def chart_entry_at(self, band: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
        """The hour of a chart band that is in force at ``now``."""
        from .coordinator import _band_entry_at

        return _band_entry_at(band, now)

    def close_learning_windows(self, why: str) -> None:
        """Nothing learned before now is completed with what happens from now on."""
        self._c._learning_close_windows(why)

    def spawn(self, coro: Coroutine[Any, Any, Any], *, background: bool = False) -> asyncio.Task[Any]:
        """Start a task that an unload waits for; ``background``: one that an unload may cancel."""
        return self._c._spawn(coro, background=background)

    def scoped(self, callback: Callable[..., Any]) -> Callable[..., Any]:
        """Wrap every async timer or listener callback in this: it refuses to run once the zone is shut down."""
        return self._c._zone_scoped(callback)

    def scoped_sync(self, callback: Callable[..., Any]) -> Callable[..., Any]:
        """``scoped`` for a callback that is not async."""
        return self._c._zone_scoped_sync(callback)

    def call_later(self, delay_s: float, callback: Callable[..., Any]) -> Callable[[], None]:
        """Run ``callback`` (wrapped in ``scoped``) after a delay; a zone that is shutting down arms nothing."""
        from .coordinator import _call_later

        return _call_later(self._c, delay_s, callback)

    def call_at(self, when: datetime, callback: Callable[..., Any]) -> Callable[[], None]:
        """The same at a point in time."""
        from .coordinator import _track_point_in_time

        return _track_point_in_time(self._c, callback, when)

    def emit_event(self, event: str, payload: dict[str, Any]) -> None:
        self._c._emit_event(event, payload)

    async def save_state(self) -> None:
        await self._c._async_save_state()

    async def request_refresh(self) -> None:
        await self._c.async_request_refresh()


class ZonePart:
    """One feature of one zone. Implement only the steps the feature needs; the coordinator calls them all.

    ``update`` and ``stop`` must leave the zone working when the feature cannot: they are also guarded by the caller.
    """

    state_key: ClassVar[str | None] = None  # the feature's key in the zone's saved state (permanent once released)

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        self.host = ZoneHost(coordinator)

    def restore(self, raw: Any) -> None:
        """Take over what ``to_state`` saved (None when there is nothing). Runs before ``async_start``."""

    def to_state(self) -> Any:
        """What must survive a restart, as JSON; nothing is saved when it is empty."""
        return None

    def load(self, state: Mapping[str, Any]) -> None:
        """Read this part's saved state. Override it with ``save`` only for a feature that already has several keys."""
        if self.state_key is not None:
            self.restore(state.get(self.state_key))

    def save(self) -> dict[str, Any]:
        if self.state_key is None:
            return {}
        saved = self.to_state()
        return {self.state_key: saved} if saved else {}

    async def async_start(self) -> None:
        """Subscribe to entities and arm timers, once per load."""

    def apply_setting(self, data: Mapping[str, Any]) -> None:
        """Settings were saved without a reload: take over this feature's own."""

    def update(self) -> None:
        """Plan again, once per planning cycle, before the zone's temperatures are worked out."""

    def stop(self) -> None:
        """The zone is unloaded: cancel every timer and listener."""


class PartSlot[P: ZonePart]:
    """A part's place on the coordinator class. It is built on first use, so a coordinator that a test builds without
    ``__init__`` has its parts too."""

    def __init__(self, cls: type[P]) -> None:
        self._cls = cls
        self._name = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self._name = name

    @overload
    def __get__(self, obj: None, owner: type) -> PartSlot[P]: ...
    @overload
    def __get__(self, obj: ClimateAdvisorCoordinator, owner: type) -> P: ...
    def __get__(self, obj: ClimateAdvisorCoordinator | None, owner: type) -> PartSlot[P] | P:
        if obj is None:
            return self
        part = obj.__dict__[self._name] = self._cls(obj)
        return part


def zone_parts(coordinator: ClimateAdvisorCoordinator) -> Iterator[ZonePart]:
    """The zone's parts, in the order of ``ZONE_PARTS`` (none for a stand-in that a test builds)."""
    for name in getattr(type(coordinator), "ZONE_PARTS", ()):
        part = getattr(coordinator, name, None)
        if isinstance(part, ZonePart):
            yield part


def load_parts(coordinator: ClimateAdvisorCoordinator, state: Mapping[str, Any]) -> None:
    """Each part takes over its own saved state; one that cannot be read is dropped and the zone loads the rest."""
    for part in zone_parts(coordinator):
        try:
            part.load(state)
        except Exception:  # noqa: BLE001 - a damaged file never stops a zone from loading
            _LOGGER.warning("Saved state: %s cannot be read and is dropped", type(part).__name__, exc_info=True)


def save_parts(coordinator: ClimateAdvisorCoordinator) -> dict[str, Any]:
    return {key: value for part in zone_parts(coordinator) for key, value in part.save().items()}


async def async_start_parts(coordinator: ClimateAdvisorCoordinator) -> None:
    for part in zone_parts(coordinator):
        await part.async_start()


def update_parts(coordinator: ClimateAdvisorCoordinator) -> None:
    for part in zone_parts(coordinator):
        try:
            part.update()
        except Exception:
            _LOGGER.exception("%s could not be updated; the zone goes on without it", type(part).__name__)


def stop_parts(coordinator: ClimateAdvisorCoordinator) -> None:
    """Every part is stopped, whatever happens to the others: a timer left behind keeps a replaced zone alive."""
    for part in zone_parts(coordinator):
        try:
            part.stop()
        except Exception:
            _LOGGER.exception("%s could not be stopped", type(part).__name__)
