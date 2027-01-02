"""Notes when a feature starts and stops acting on the house, in the running zone (Issue #2179).

Occupant view: "Why was the heating lower at 5?" has an answer in Activity (a high-cost period), and Analysis can say
what each feature did this week. Read only: it looks once a minute at what other parts decided and never changes a
decision, a setting or the thermostat.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import feature_watch as fw
from . import linked_group_live
from .comfort_periods import active_period
from .zone_capability import REASON_OUTDOOR_LOCKOUT
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

CHECK_EVERY = timedelta(minutes=1)
_TEST_NOTE = "status.hold.linked_turn"
#: Notes of a zone that runs for another one, not of one that waits.
_STANDS_IN = frozenset({"status.hold.linked_standing_in_main", "status.hold.linked_standing_in_room"})


class FeatureWatchHost(ZoneHost):
    """What only this part asks of its zone. All of it is read."""

    def high_cost_until(self, now: datetime) -> datetime | None:
        """When the high-cost period under way ends; None outside one."""
        view = self._c.tou.high_cost_hours_ahead()
        return next((end for start, end in (view["periods"] if view else ()) if start <= now < end), None)

    def linked_note(self) -> tuple[str, dict[str, Any]] | None:
        """What this zone does for the zones it is linked with."""
        runner = linked_group_live.runner_for(self._c)
        return runner.note(self._c) if runner is not None else None

    def events(self) -> list[dict[str, Any]]:
        """The zone's recorded events (the last seven days)."""
        return self._c._event_log


class FeatureWatchLive(ZonePart):
    """Which features act on the house now, and since when."""

    state_key = "feature_watch"  # additive in the zone's state file: older versions ignore it
    host: FeatureWatchHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = FeatureWatchHost(coordinator)
        self.acting: dict[str, fw.Spell] = {}
        self._watching_since: datetime | None = None
        self._unsub: Callable[[], None] | None = None
        self._failed: set[str] = set()

    # ---- life cycle ----

    def restore(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        saved = raw.get("acting")
        for name, item in saved.items() if isinstance(saved, dict) else ():
            spell = fw.Spell.from_dict(item)
            if name in fw.WATCHED and spell is not None:
                self.acting[name] = spell
        since = raw.get("watching_since")
        self._watching_since = dt_util.parse_datetime(since) if isinstance(since, str) else None

    def to_state(self) -> Any:
        if self._watching_since is None:
            return None
        return {
            "watching_since": self._watching_since.isoformat(),
            "acting": {name: spell.to_dict() for name, spell in self.acting.items()},
        }

    async def async_start(self) -> None:
        self.stop()
        self._unsub = async_track_time_interval(self.host.hass, self.host.scoped_sync(self._tick), CHECK_EVERY)

    def stop(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    # ---- looking ----

    @callback
    def _tick(self, _now: datetime) -> None:
        if not self.host.settling:  # right after a start nothing has been decided yet
            self.check()

    def check(self) -> None:
        """Compare what acts now with a minute ago and record what changed."""
        now = dt_util.now()
        if self._watching_since is None:
            self._watching_since = now
        found = self._read(now)
        if not any(name in found and (found[name] is None) == (name in self.acting) for name in fw.WATCHED):
            return
        ran = self._ran_min()  # only on a change: asking brings today's count up to date
        for name in fw.WATCHED:
            if name not in found:
                continue  # it could not be read: keep what was known
            facts, before = found[name], self.acting.get(name)
            if facts is not None and before is None:
                self.acting[name] = fw.Spell(now, ran, facts)
                if name not in fw.ANNOUNCED_ELSEWHERE:
                    self.host.emit_event("feature_started", {"feature": name, **facts})
            elif facts is None and before is not None:
                del self.acting[name]
                self.host.emit_event("feature_ended", fw.ended_payload(name, before, now, ran))
        _LOGGER.debug("Features acting now: %s", sorted(self.acting))
        self.host.spawn(self.host.save_state())

    def _ran_min(self) -> float | None:
        try:
            return float(self.host.hvac_minutes_today())
        except Exception:  # noqa: BLE001 - only the week's numbers miss it
            return None

    def _read(self, now: datetime) -> dict[str, dict[str, Any] | None]:
        """Each watched feature's facts while it acts, None while it does not; one that cannot be read is left out."""
        out: dict[str, dict[str, Any] | None] = {}
        for read in (
            self._high_cost,
            self._comfort_period,
            self._start_early,
            self._away_off,
            self._linked,
            self._outdoor_limits,
            self._refusing,
        ):
            try:
                out |= read(now)
                self._failed.discard(read.__name__)
            except Exception:  # noqa: BLE001 - a note for the record must never break the zone
                if read.__name__ not in self._failed:  # once, not every minute
                    self._failed.add(read.__name__)
                    _LOGGER.debug("Feature watch: %s unavailable", read.__name__, exc_info=True)
        return out

    def _high_cost(self, now: datetime) -> dict[str, dict[str, Any] | None]:
        until = self.host.high_cost_until(now)
        return {fw.HIGH_COST: None if until is None else {"until": until.isoformat()}}

    def _comfort_period(self, _now: datetime) -> dict[str, dict[str, Any] | None]:
        period = active_period(self.host.config)  # its name can be personal: only the temperatures are recorded
        return {fw.COMFORT_PERIOD: None if period is None else {"heat_f": period.heat, "cool_f": period.cool}}

    def _start_early(self, _now: datetime) -> dict[str, dict[str, Any] | None]:
        early = self.host.early
        start = early.running if early is not None else None
        if start is None:
            return {fw.START_EARLY: None}
        ready = start.target.ready_at.isoformat()
        return {fw.START_EARLY: {"mode": start.mode, "target": start.goal, "ready_at": ready}}

    def _away_off(self, _now: datetime) -> dict[str, dict[str, Any] | None]:
        view = self.host.engine.away_off_view()
        return {fw.AWAY_OFF: None if view is None else {"sources": list(view["sources_off"])}}

    def _linked(self, _now: datetime) -> dict[str, dict[str, Any] | None]:
        note = self.host.linked_note()
        key = note[0] if note is not None and note[0] not in _STANDS_IN else None
        return {
            fw.LINKED_TEST: {} if key == _TEST_NOTE else None,
            fw.LINKED_WAIT: {} if key is not None and key != _TEST_NOTE else None,
        }

    def _outdoor_limits(self, _now: datetime) -> dict[str, dict[str, Any] | None]:
        service = self.host.zone_service()
        return {
            fw.NO_HEAT: {} if service.heat_reason == REASON_OUTDOOR_LOCKOUT else None,
            fw.NO_COOL: {} if service.cool_reason == REASON_OUTDOOR_LOCKOUT else None,
        }

    def _refusing(self, now: datetime) -> dict[str, dict[str, Any] | None]:
        return {fw.REFUSING: None if self.host.engine.refused_for_s(now) is None else {}}

    # ---- what the pages ask ----

    def week(self) -> dict[str, Any]:
        """Analysis, *What your features did*: the rows, and since when it has been watching."""
        since = self._watching_since
        return {
            "since": since.isoformat() if since is not None else None,
            "rows": fw.week_summary(self.host.events(), self.acting, dt_util.now()),
        }
