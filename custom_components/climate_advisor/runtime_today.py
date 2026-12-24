"""Today's heating, cooling and fan hours of a zone, for the home's own energy and cost sums (Issue #2066).

Climate Advisor doesn't calculate costs (docs/scope-and-extensions.md, "Costing"): it shares how long the equipment
ran and Home Assistant's own tools do the rest. Heating and cooling are the reported runs today's record already holds
(#1240, #1546); the fan's minutes are counted here, into ``DailyRecord.fan_runtime_minutes``:

* a zone with a whole-house fan: the minutes that fan ran;
* any other zone: the minutes the thermostat's blower ran without heating or cooling (its share of a heating or cooling
  run belongs to that run).

The day is the record's: it ends at 23:59, when the record is stored. Read-only for the rest of the zone: nothing
decides from these numbers.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import (
    CONF_FAN_ENTITY,
    CONF_FAN_MODE,
    CONF_FAN_STATE_ENTITY,
    FAN_MODE_BOTH,
    FAN_MODE_WHOLE_HOUSE,
)
from .fan_mode_resolver import is_thermostat_fan_physically_active
from .hvac_action import is_hvac_compressor_active
from .time_utils import seconds_since

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

KEY_HEATING: Final = "heating_runtime_today"
KEY_COOLING: Final = "cooling_runtime_today"
KEY_FAN: Final = "fan_runtime_today"
RUNTIME_KEYS: Final = (KEY_HEATING, KEY_COOLING, KEY_FAN)

_MODE: Final = {KEY_HEATING: "heat", KEY_COOLING: "cool"}
_FIELD: Final = {
    KEY_HEATING: "hvac_heat_runtime_minutes",
    KEY_COOLING: "hvac_cool_runtime_minutes",
    KEY_FAN: "fan_runtime_minutes",
}
# A fan command is only believed once its entity had time to follow (30 s, Issue #510): look again after that.
RECHECK_S: Final = 35.0
# The day's record is stored, and a new day starts, at 23:59 (``_async_end_of_day``).
_DAY_END: Final = (23, 59)


def runtime_day(now: datetime) -> str:
    """The day a reading at ``now`` counts for: from 23:59 it is the next one."""
    local = dt_util.as_local(now)
    if (local.hour, local.minute) >= _DAY_END:
        local += timedelta(days=1)
    return local.date().isoformat()


class RuntimeToday:
    """A zone's hours so far today. The sensor platform creates it; the coordinator asks it to count the fan's minutes
    before it stores the day's record (23:59, a reload, Home Assistant stopping)."""

    def __init__(self, hass: HomeAssistant, coordinator: ClimateAdvisorCoordinator) -> None:
        self._hass = hass
        self._coordinator = coordinator
        self._fan_since: datetime | None = None
        self._listeners: list[Callable[[], None]] = []
        self._cancel_recheck: CALLBACK_TYPE | None = None

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Follow the zone's equipment between updates; returns what stops it."""
        config = self._coordinator.config
        entities = {
            self._coordinator._control_climate_entity(),
            config.get(CONF_FAN_ENTITY),
            config.get(CONF_FAN_STATE_ENTITY),
        }
        unsub = async_track_state_change_event(
            self._hass, sorted(e for e in entities if isinstance(e, str) and e), self._equipment_changed
        )
        self.step_fan()

        @callback
        def _stop() -> None:
            unsub()
            if self._cancel_recheck is not None:
                self._cancel_recheck()
                self._cancel_recheck = None

        return _stop

    @callback
    def async_add_listener(self, refresh: Callable[[], None]) -> CALLBACK_TYPE:
        """Call ``refresh`` when the equipment changed; returns its remover."""
        self._listeners.append(refresh)
        return lambda: self._listeners.remove(refresh)

    @callback
    def _equipment_changed(self, _event: Any) -> None:
        self._refresh()
        if self._cancel_recheck is None:
            self._cancel_recheck = async_call_later(self._hass, RECHECK_S, self._recheck)

    @callback
    def _recheck(self, _now: datetime) -> None:
        self._cancel_recheck = None
        self._refresh()

    def _refresh(self) -> None:
        self.step_fan()
        for refresh in list(self._listeners):
            refresh()

    def _fan_running(self) -> bool:
        """The whole-house fan runs, or (a zone without one) the blower runs without heating or cooling."""
        coordinator = self._coordinator
        if coordinator.config.get(CONF_FAN_MODE) in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return coordinator._fan_physically_running()
        entity = coordinator._control_climate_entity()
        state = self._hass.states.get(entity) if entity else None
        if state is None:
            return False
        action = str(state.attributes.get("hvac_action") or "").lower()
        if is_hvac_compressor_active(action):
            return False
        if state.state == "fan_only" and not action:
            return True
        # A fan set to On runs while the thermostat reports idle, so the shared blower rule decides (Issue #968).
        fan_mode = str(state.attributes.get("fan_mode") or "")
        return (
            is_thermostat_fan_physically_active(fan_mode, action, profile=coordinator._fan_profile())
            or coordinator._fan_physically_running()
        )

    @callback
    def step_fan(self) -> None:
        """Add the fan's minutes since the last look to today's record, then look again."""
        now = dt_util.now()
        record = self._coordinator._today_record
        if self._fan_since is not None and record is not None:
            record.fan_runtime_minutes += max(0.0, seconds_since(self._fan_since, now=now) / 60.0)
            self._fan_since = now
        if not self._fan_running():
            self._fan_since = None
        elif self._fan_since is None:
            self._fan_since = now

    def hours(self, key: str) -> float | None:
        """Hours so far today. None for heating and cooling while the thermostat has never reported a run: unknown,
        never a 0 that reads as "nothing ran" (owner decision 2026-11-13)."""
        coordinator = self._coordinator
        record = coordinator._today_record
        minutes = float(getattr(record, _FIELD[key])) if record is not None else 0.0
        if key == KEY_FAN:
            since = self._fan_since
        else:
            if not coordinator._thermostat_has_reported_runs():
                return None
            since = coordinator._hvac_on_since if coordinator._hvac_session_mode == _MODE[key] else None
        if since is not None:
            minutes += max(0.0, seconds_since(since, now=dt_util.now()) / 60.0)
        return round(minutes / 60.0, 3)
