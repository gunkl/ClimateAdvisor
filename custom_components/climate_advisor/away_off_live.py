"""A thermostat set to Off while nobody is home, in the running zone (Issue #1985).

Occupant view: each thermostat can be left at the Away temperatures, turned off and started only past a safe
temperature, or turned off completely while the house is empty. This says on Status which of these holds now, warns
when nothing in the zone protects against freezing or overheating, and lets a thermostat that is off start again once
the room passes a safe temperature. It applies to a zone with one thermostat too. While the delay after leaving runs,
it says when that is over and what starts then: Off, or the Away temperatures (Issue #2119).

The choice itself and its holds are the engine's (``AutomationEngine.away_off_view``, ``step_away_restart``,
``safety_hold``); ``heat_sources_live`` decides which of two thermostats does the job.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from . import i18n
from .arrival_window import arrival_span
from .const import (
    CONF_AWAY_STRATEGY_MAIN,
    CONF_AWAY_STRATEGY_SECOND,
    DEFAULT_AWAY_STRATEGY,
    OCCUPANCY_AWAY,
    OCCUPANCY_VACATION,
    is_unavailable_state,
)
from .current_hold import _hold_band_range_msg, hold_band_label_msg, safety_hold_sentence_msg
from .safety_hold import HOLD_AWAY_OFF, RESTART_UNREAD
from .setpoint_combinations import safety_limits
from .source_router import SOURCE_FAILOVER_CONFIRM_S, SourceView
from .status_text import CodedText
from .time_utils import seconds_since
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator
    from .current_hold import CurrentHold

_LOGGER = logging.getLogger(__name__)


class AwayOffLive(ZonePart):
    """One zone's thermostats that are off while nobody is home: when one starts again, and what Status says."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        #: The check at the end of a missing reading's confirmation time, while it runs.
        self._restart_unsub: Callable[[], None] | None = None

    def stop(self) -> None:
        self._cancel_timer()

    async def async_restart_check(self, why: str) -> bool:
        """Off with a restart past a safe temperature: one step of the choice (``AutomationEngine.step_away_restart``),
        and the thermostats planned again when it starts or stops. Runs with the hold check
        (``sources.async_hold_check``), also in a zone with one thermostat. True when it changed; never raises."""
        ae = getattr(self.host, "engine", None)
        step = getattr(ae, "step_away_restart", None)
        if not callable(step) or self.host.settling:
            return False
        if getattr(self.host, "classification", None) is None:
            return False
        try:
            result = step()
            if not isinstance(result, tuple):  # a stubbed engine
                return False
            state, changed = result
            self._cancel_timer()
            if state is not None and state.unread_since is not None and not state.families:
                left = SOURCE_FAILOVER_CONFIRM_S - seconds_since(state.unread_since, now=dt_util.now())
                self._restart_unsub = self.host.call_later(max(1.0, left), self.host.scoped(self._async_unread))
            if not changed:
                return False
            _LOGGER.info("Off with a restart: planned again (%s, zone=%s)", why, self.host.log_id)
            await self.async_replan(self.host.occupancy_mode)
            self.host.update_entities()
            return True
        except Exception:  # noqa: BLE001 - a safety check must never break a listener
            _LOGGER.warning("Off with a restart: check failed (%s)", why, exc_info=True)
            return False

    def _cancel_timer(self) -> None:
        """Cancel the missing reading's confirmation."""
        if self._restart_unsub is not None:
            self._restart_unsub()
            self._restart_unsub = None

    async def _async_unread(self, _now: Any) -> None:
        """The room temperature has been missing for the confirmation time."""
        self._restart_unsub = None
        await self.host.sources.async_hold_check("reading missing")

    # ---- the choice changes ----

    def apply_choice(self, data: Mapping[str, Any]) -> bool:
        """Make a changed "When away" choice take effect at once (Issue #1985, no reload); False when unchanged.

        While nobody is home (the away timer expired, or Vacation) the occupancy handler re-plans the band (held at
        the safety limits or not) and the thermostats are re-routed, so a thermostat now set to Off is turned off once
        and one set back to Away temperatures takes its job back. Never raises."""
        config = self.host.config
        changed = False
        for key in (CONF_AWAY_STRATEGY_MAIN, CONF_AWAY_STRATEGY_SECOND):
            new = data.get(key)
            if new == config.get(key):
                continue
            changed = True
            if new is None:
                config.pop(key, None)
            else:
                config[key] = new
        if not changed:
            return False
        occ = self.host.occupancy_mode
        ae = self.host.engine
        in_force = occ == OCCUPANCY_VACATION or (
            occ == OCCUPANCY_AWAY and not getattr(ae, "_away_setback_pending", False)
        )
        _LOGGER.info(
            "When away changed: main=%s extra=%s (zone=%s, occupancy=%s, re-planned now=%s)",
            config.get(CONF_AWAY_STRATEGY_MAIN, DEFAULT_AWAY_STRATEGY),
            config.get(CONF_AWAY_STRATEGY_SECOND, DEFAULT_AWAY_STRATEGY),
            self.host.log_id,
            occ,
            in_force,
        )
        if in_force:
            self.host.spawn(self.async_replan(occ))
        self.host.update_entities()
        return True

    async def async_replan(self, occupancy_mode: str) -> None:
        """Re-plan the band and the thermostats for a changed "When away" choice (Issue #1985). Never raises."""
        try:
            await self.host.apply_occupancy(occupancy_mode)
        except Exception:  # noqa: BLE001 - a setting change must never break the update listener
            _LOGGER.warning("When away: re-plan failed", exc_info=True)
        if self.host.sources.router is not None:
            await self.host.sources.async_reroute("when away changed")
        self.host.add_chart_row()  # the chart's band starts or ends here
        self.host.refresh_after_occupancy()

    # ---- which thermostats are off ----

    def restart_choices(self) -> frozenset[str]:
        """The thermostats set to be off for the occupancy now and to restart past a safe temperature."""
        choices = getattr(self.host.engine, "_choice_sets", None)
        sets = choices(self.host.occupancy_mode) if callable(choices) else None
        return sets[1] if isinstance(sets, tuple) else frozenset()

    def restarts(self, entity: str) -> bool:
        """Whether ``entity`` is set to be off while nobody is home and to restart past a safe temperature."""
        return entity in self.restart_choices()

    def held(self, entity: str) -> bool:
        """True while ``entity`` is held off because it is set to Off while nobody is home (and not let through)."""
        router = self.host.sources.router
        if router is None:
            return False
        sync = getattr(self.host.engine, "sync_away_off_holds", None)
        if callable(sync):
            sync()
        return router.hold(entity, HOLD_AWAY_OFF) is not None and entity not in router.lifted()

    def full_off(self, entity: str) -> bool:
        """True while ``entity`` is completely off because nobody is home (never started, Issue #1985)."""
        full = getattr(self.host.engine, "full_off_now", None)
        now = full() if callable(full) else None
        return isinstance(now, frozenset) and entity in now

    def coming(self) -> tuple[datetime, i18n.Msg] | None:
        """While the delay after leaving runs (Issue #2119): when it is over, and what starts then by the "When away"
        choices. For Next Automation and the assistant; None without a wait, and when an arrival window keeps the house
        ready at that moment, so nothing changes then."""
        ends = self.host.away_delay_ends
        if ends is None or arrival_span(self.host.config, ends) is not None:
            return None
        ae = self.host.engine
        off = ae._away_off_set(OCCUPANCY_AWAY)
        router = self.host.sources.router
        others = [e for e in router.sources if e not in off] if router is not None else []
        if not off:
            return ends, i18n.Msg("status.next_automation.away_temperatures")
        if not others:
            return ends, i18n.Msg("status.next_automation.away_off")
        return ends, i18n.Msg(
            "status.next_automation.away_off_sources",
            sources=", ".join(ae._source_name(e) for e in off),
            others=", ".join(ae._source_name(e) for e in others),
        )

    def status_line(self) -> CodedText | None:
        """The Status line while a thermostat is set to Off with nobody home (Issue #1985), else None: the outage
        line (the thermostat in use is out, the Off one starts only past a safe temperature), the hold line (an edge
        held at a safe temperature), or the sources line (which thermostats are off and which keep the band)."""
        ae: Any = getattr(self.host, "engine", None)  # absent while the coordinator is being built
        view_fn = getattr(ae, "away_off_view", None)
        view = view_fn() if callable(view_fn) else None
        if not isinstance(view, dict):
            return None
        unit = self.host.temp_unit
        router = self.host.sources.router
        restart = view.get("restart")
        if view.get("full_off"):
            if restart and restart["why"] is None:
                return self._restart_off_status(view)
            return self._full_off_status(view)
        names_off = [ae._source_name(e) for e in view["sources_off"]]
        if router is not None:
            others = [e for e in router.sources if e not in view["sources_off"]]
            out = [e for e in others if is_unavailable_state(getattr(self.host.hass.states.get(e), "state", None))]
            held = [e for e in view["sources_off"] if self.held(e)]
            if out and held:
                limits = safety_limits(self.host.config)
                return CodedText(
                    "away_off_outage",
                    i18n.Msg(
                        "status.auto.away_off_outage",
                        source=ae._source_name(out[0]),
                        other=ae._source_name(held[0]),
                        side=self.host.sources.outage_side(held[0]),
                        low=i18n.Temp(limits.low_f, unit),
                        high=i18n.Temp(limits.high_f, unit),
                    ),
                )
        hold = self.host.current_hold()
        running = self._restart_running_msg(view, hold)
        if running is not None:
            return CodedText("away_restart_on", running)
        msg = safety_hold_sentence_msg(hold, unit, lowercase=True)
        if msg is not None:
            return CodedText("away_off_hold", msg)
        if router is None or hold is None or hold.bank is not None or hold.fireplace:
            return None
        names_on = [ae._source_name(e) for e in router.sources if e not in view["sources_off"]]
        if not names_on:
            return None
        return CodedText(
            "away_off_sources",
            i18n.Msg(
                "status.hold.away_off_sources_lc",
                sources=", ".join(names_off),
                others=", ".join(names_on),
                label=hold_band_label_msg(hold.band, self.host.occupancy_mode),
                range=_hold_band_range_msg(hold.band, unit),
            ),
        )

    def _full_off_status(self, view: Mapping[str, Any]) -> CodedText:
        """The Status line while a thermostat is completely off with nobody home (Issue #1985). It always names what is
        left without protection (freezing, overheating), and says so when the other thermostat stopped responding."""
        ae = self.host.engine
        router = self.host.sources.router
        full = [e for e in view["full_off"]]
        lost = view.get("unprotected") or []
        gap = "both" if len(lost) == 2 else (lost[0] if lost else "none")
        others = [e for e in router.sources if e not in full] if router is not None else []
        names = ", ".join(ae._source_name(e) for e in full)
        if not others:
            return CodedText("away_full_off", i18n.Msg("status.hold.full_off_all_lc", gap=gap))
        out = [e for e in others if is_unavailable_state(getattr(self.host.hass.states.get(e), "state", None))]
        if out:
            return CodedText(
                "away_full_off_outage",
                i18n.Msg("status.hold.full_off_outage_lc", source=ae._source_name(out[0]), other=names),
            )
        rest = self._others_msg(view, others)
        return CodedText(
            "away_full_off_sources",
            i18n.Msg(
                "status.hold.full_off_sources_lc",
                sources=names,
                has_rest="yes" if rest is not None else "no",
                rest=rest if rest is not None else "",
                gap=gap,
            ),
        )

    def _others_msg(self, view: Mapping[str, Any], others: list[str]) -> i18n.Msg | None:
        """What the thermostats that are not off (``others``) do: held at the safe temperatures, restarted, or keeping
        their band. None while a bank or a fire decides."""
        ae = self.host.engine
        unit = self.host.temp_unit
        hold = self.host.current_hold()
        rest = self._restart_running_msg(view, hold) or safety_hold_sentence_msg(hold, unit, lowercase=True)
        if rest is None and others and hold is not None and hold.bank is None and not hold.fireplace:
            rest = i18n.Msg(
                "status.hold.full_off_others_lc",
                others=", ".join(ae._source_name(e) for e in others),
                label=hold_band_label_msg(hold.band, self.host.occupancy_mode),
                range=_hold_band_range_msg(hold.band, unit),
            )
        return rest

    def _restart_names(self, view: Mapping[str, Any]) -> str:
        """The thermostats with the restart choice, by name; empty in a zone with one thermostat."""
        if self.host.sources.router is None:
            return ""
        return ", ".join(self.host.engine._source_name(e) for e in view["restart"]["sources"])

    def restart_side(self, view: Mapping[str, Any]) -> str:
        """Which way the restart choice can start: ``heat``, ``cool`` or ``both`` (what its thermostats can do)."""
        states = [SourceView.from_state(e, self.host.hass.states.get(e)) for e in view["restart"]["sources"]]
        sides = [f for f in ("heat", "cool") if any(s.can_do(f) for s in states)]
        return sides[0] if len(sides) == 1 else "both"

    def _restart_limits(self) -> dict[str, Any]:
        """``low`` / ``high`` message params: the safe temperatures that restart it."""
        limits = safety_limits(self.host.config)
        unit = self.host.temp_unit
        return {"low": i18n.Temp(limits.low_f, unit), "high": i18n.Temp(limits.high_f, unit)}

    def _restart_off_status(self, view: Mapping[str, Any]) -> CodedText:
        """The Status line while a thermostat is off and restarts past a safe temperature (Issue #1985): what restarts
        it, and what the other thermostat does."""
        ae = self.host.engine
        router = self.host.sources.router
        mine = view["restart"]["sources"]
        limits = self._restart_limits()
        others = [e for e in router.sources if e not in view["full_off"]] if router is not None else []
        out = [e for e in others if is_unavailable_state(getattr(self.host.hass.states.get(e), "state", None))]
        if out:
            return CodedText(
                "away_off_outage",
                i18n.Msg(
                    "status.auto.away_off_outage",
                    source=ae._source_name(out[0]),
                    other=self._restart_names(view),
                    side=self.restart_side(view),
                    **limits,
                ),
            )
        never = [e for e in view["full_off"] if e not in mine]
        rest = (
            i18n.Msg(
                "status.hold.full_off_sources_lc",
                sources=", ".join(ae._source_name(e) for e in never),
                has_rest="no",
                rest="",
                gap="none",
            )
            if never
            else self._others_msg(view, others)
        )
        names = self._restart_names(view)
        return CodedText(
            "away_restart_off_sources" if others else "away_restart_off",
            i18n.Msg(
                "status.hold.restart_off_lc",
                named="yes" if names else "no",
                sources=names,
                side=self.restart_side(view),
                has_rest="yes" if rest is not None else "no",
                rest=rest if rest is not None else "",
                **limits,
            ),
        )

    def _restart_running_msg(self, view: Mapping[str, Any], hold: CurrentHold | None) -> i18n.Msg | None:
        """Why a thermostat that is off while nobody is home runs now (Issue #1985), or None when it does not."""
        restart = view.get("restart")
        safety = hold.safety_hold if hold is not None else None
        if not restart or restart["why"] is None or safety is None or HOLD_AWAY_OFF not in safety.reasons:
            return None
        run = safety.run
        if run is None and restart["why"] != RESTART_UNREAD:
            return None  # a high-cost period or a linked zone holds it at the safe temperature for now
        unit = self.host.temp_unit
        names = self._restart_names(view)
        return i18n.Msg(
            "status.hold.restart_on_lc",
            named="yes" if names else "no",
            sources=names,
            why=restart["why"],
            target=i18n.Temp(run.target_f, unit) if run is not None else "",
            back=i18n.Temp(run.stop_f, unit) if run is not None else "",
            **self._restart_limits(),
        )

    def warnings(self) -> list[i18n.Msg]:
        """What the warning triangle beside the Status line says (Issue #1985): the side (freezing, overheating) nothing
        in the zone protects while a thermostat is completely off, and the side only Home Assistant can restart one for.
        Empty when a thermostat that answers does the job, and while a restarted one runs."""
        never, needs_ha = self.exposure()
        return [
            i18n.Msg(key, side="both" if len(sides) == 2 else sides[0])
            for key, sides in (("status.hold.warn_full_off", never), ("status.hold.warn_restart", needs_ha))
            if sides
        ]

    def exposure(self) -> tuple[list[str], list[str]]:
        """The sides (``heat``: freezing, ``cool``: overheating) nothing in the zone protects now, and those only Home
        Assistant can restart a thermostat for (Issue #1985): for the warning triangle and the assistant."""
        view = self.host.decide_sync(self.host.engine.away_off_view)
        if not isinstance(view, dict) or not view.get("full_off"):
            return [], []
        router = self.host.sources.router
        sources = router.sources if router is not None else view["full_off"]
        live = {e: SourceView.from_state(e, self.host.hass.states.get(e)) for e in sources}
        restarts = (view.get("restart") or {}).get("sources") or []
        never: list[str] = []
        needs_ha: list[str] = []
        for family in ("heat", "cool"):
            if any(v.available and v.can_do(family) for e, v in live.items() if e not in view["full_off"]):
                continue
            if any(live[e].can_do(family) for e in restarts):
                needs_ha.append(family)
            elif any(live[e].can_do(family) for e in view["full_off"]):
                never.append(family)
        return never, needs_ha
