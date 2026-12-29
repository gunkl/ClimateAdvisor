"""The sun in the running zone: its sunlight source, and what the dashboard says about the sun (Issue #2134).

Occupant view: with a sensor that lists the coming hours of sunlight, a bright day and a grey day no longer look the
same to the indoor forecast. The forecast uses it only once it has proven to describe this home better, so a poor source
changes nothing. "Your house" shows today's sunrise and sunset, how sunny the day is expected to be, and which sun the
forecast uses. Without a source, or while it cannot be read, everything works as before.

The values go to ``real_sun`` (the models) and into the chart rows (what the nightly fit learns from).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import real_sun
from .const import CONF_SUNLIGHT_FORECAST_ENTITY
from .sunlight_forecast import hours_from_attributes
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class SunlightForecastLive(ZonePart):
    """One zone's sunlight source. A zone learns from its own rows, so each zone that should use one names it."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self._watts: dict[int, float] = {}  # hour (epoch / 3600) -> W/m2: the last hours and the coming ones
        self._unsub: Callable[[], None] | None = None
        self._readable: bool | None = None

    @property
    def _entity(self) -> str | None:
        entity = self.host.config.get(CONF_SUNLIGHT_FORECAST_ENTITY)
        return entity if isinstance(entity, str) and entity else None

    async def async_start(self) -> None:
        entity = self._entity
        if entity is None:
            return
        # the hours before the restart: a sensor lists what is ahead, and a room feels the sun of hours ago
        for row in self.host.chart_rows()[-40:]:
            at, value = dt_util.parse_datetime(str(row.get("ts"))), row.get("sunlight")
            if at is not None and isinstance(value, int | float):
                self._watts[int(at.timestamp() // 3600)] = float(value)
        self._read()
        self._unsub = async_track_state_change_event(self.host.hass, [entity], self.host.scoped_sync(self._on_change))

    def update(self) -> None:
        if self._unsub is not None:
            self._read()

    def stop(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        real_sun.drop_sunlight(self.host.entry_id)

    @callback
    def _on_change(self, _event: Event[Any]) -> None:
        self._read()

    def _read(self) -> None:
        """Take over what the sensor lists now. While it cannot be read, the hours it listed before stay."""
        entity = self._entity
        if entity is None:
            return
        state = self.host.hass.states.get(entity)
        now = dt_util.now()
        listed = hours_from_attributes(state.attributes, now.tzinfo or dt_util.UTC) if state is not None else None
        if listed is None and (state is None or state.state in ("unavailable", "unknown")):
            pass  # not loaded yet, or its service cannot be reached now: the hours it listed stay, nothing to put right
        elif (listed is not None) != self._readable:
            self._readable = listed is not None
            if listed is not None:
                _LOGGER.info("Sunlight forecast: %d hours read from %s", len(listed), entity)
            else:
                _LOGGER.warning(
                    "Sunlight forecast: %s lists no sunlight that can be read (it needs the attribute 'forecast', or"
                    " 'time' and 'shortwave_radiation', in W/m2); the forecast goes on without it",
                    entity,
                )
        oldest = int(now.timestamp() // 3600) - real_sun.MAX_LAG_H - 1
        self._watts = {h: v for h, v in {**self._watts, **(listed or {})}.items() if h >= oldest}
        real_sun.set_sunlight(self.host.entry_id, self._watts)

    def chart_column(self, now: datetime) -> dict[str, float]:
        """The chart row's ``sunlight``: W/m2 the source gives for the current hour; nothing without a source."""
        value = self._watts.get(int(now.timestamp() // 3600)) if self._entity is not None else None
        return {} if value is None else {"sunlight": round(value, 1)}

    def view(self) -> dict[str, Any] | None:
        """What "Your house" says about the sun: today's sunrise and sunset, the share of a clear day expected (None
        without a source), which sun the forecast's model uses, and how much closer it came than a fixed one."""
        if not real_sun.home_known():
            return None
        now = dt_util.now()
        day = real_sun.day_length(now.replace(hour=12, minute=0, second=0, microsecond=0))
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        share = None
        if self._entity is not None:
            share = real_sun.sky_share(now.timestamp(), (midnight + timedelta(days=1)).timestamp() - 1.0)
        fit = (self.host.forecast_model() or {}).get("fit")
        uses = real_sun.sun_of(fit)
        gain = real_sun.gains(fit).get(uses)
        return {
            "sunrise": day[0].isoformat() if day else None,
            "sunset": day[1].isoformat() if day else None,
            "expected_share": None if share is None else round(share, 2),
            "uses": uses if isinstance(fit, Mapping) else None,
            "closer_pct": gain if gain is not None and gain > 0 else None,
            "compared": bool(real_sun.gains(fit)),
        }
