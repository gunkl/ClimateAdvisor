"""What the zone says: Status, "For you", the next step, and the reasons (Issues #321, #527, #1341).

Occupant view: Status says what happens now and why, "For you" what you can do for your comfort, "Next automation" what
Climate Advisor does next. Each card answers its own question only.

Read only: nothing here decides or commands anything. The other parts supply the code and values of their own sentence;
this part owns the wording that belongs to no single feature and the rank (the first match wins). The plan's window
steps are worded in ``timeline_surfaces.py``, the fan's cards in ``fan_live.py``.
"""

from __future__ import annotations

import copy
import hashlib
import logging
from collections.abc import Mapping
from datetime import datetime, time
from typing import TYPE_CHECKING, Any, Final, cast

from homeassistant.util import dt as dt_util

from . import emitter_limiter as el
from . import i18n
from .automation import AutomationEngine
from .classifier import DayClassification
from .comfort_band import resolve_active_band
from .comfort_periods import comfort_setting
from .const import (
    ATTR_AI_STATUS,
    ATTR_AUTOMATION_STATUS,
    ATTR_COMPLIANCE_SCORE,
    ATTR_CONTACT_STATUS,
    ATTR_DAY_TYPE,
    ATTR_EFFECTIVE_TARGET_TEMP,
    ATTR_FAN_OVERRIDE_SINCE,
    ATTR_FAN_RUNNING,
    ATTR_FAN_RUNTIME,
    ATTR_FAN_STATUS,
    ATTR_FORECAST_HIGH,
    ATTR_FORECAST_HIGH_TOMORROW,
    ATTR_FORECAST_LOW,
    ATTR_FORECAST_LOW_TOMORROW,
    ATTR_HVAC_ACTION,
    ATTR_HVAC_FAN_STATUS,
    ATTR_HVAC_RUNTIME_TODAY,
    ATTR_INDOOR_TEMP,
    ATTR_LAST_ACTION_REASON,
    ATTR_LAST_ACTION_TIME,
    ATTR_LEARNING_SUGGESTION_MSGS,
    ATTR_LEARNING_SUGGESTIONS,
    ATTR_NEXT_ACTION,
    ATTR_NEXT_AUTOMATION_ACTION,
    ATTR_NEXT_AUTOMATION_TIME,
    ATTR_OCCUPANCY_MODE,
    ATTR_OUTDOOR_TEMP,
    ATTR_THERMOSTAT_FAN_ONLY_RUNTIME_TODAY,
    ATTR_TREND,
    ATTR_TREND_MAGNITUDE,
    ATTR_WHF_STATUS,
    CONF_FAN_MODE,
    DAY_TYPE_COLD,
    DAY_TYPE_HOT,
    DEFAULT_COMFORT_COOL,
    ECONOMIZER_EVENING_START_HOUR,
    ECONOMIZER_TEMP_DELTA,
    FAN_MODE_DISABLED,
    HVAC_CMD_FAIL_BANNER_MIN_AGE_MIN,
    OCCUPANCY_AWAY,
    OCCUPANCY_GUEST,
    OCCUPANCY_VACATION,
)
from .current_hold import hold_after_msg, hold_sentence_msg, linked_sentence_msg
from .hvac_action import hvac_mode_word
from .nat_vent_plan import resolve_window_pair, resolve_with_fallback
from .schedule_times import (
    CONF_SLEEP_TIME,
    CONF_WAKE_TIME,
    _in_sleep_window,
    next_schedule_event,
    schedule_time,
    sleep_plan,
)
from .status_text import CodedText, code_of, msg_of
from .temperature import read_state_temp_f
from .time_utils import instant_after, seconds_since
from .timeline_surfaces import (
    CardLive,
    advises_opening,
    next_automation_candidates,
    tou_bank_end_label,
    window_card_text,
)
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .briefing_live import BriefingLive
    from .comfort_stall_live import ComfortStallLive
    from .coordinator import ClimateAdvisorCoordinator, _ThermostatNow
    from .early_start_live import EarlyStartLive
    from .humidity_facts import HumidAirVerdict
    from .watch_live import WatchLive

_LOGGER = logging.getLogger(__name__)

# Issue #625: short, Fan(WHF)-card-style cause labels for AutomationEngine._last_grace_trigger,
# shown on the Status card's grace branch instead of a free-text _last_action_reason sentence
# (which duplicated the Fan (WHF) card for fan-triggered grace periods, and was blank/stale
# for manual thermostat overrides, which never populate _last_action_reason at all). An
# unmapped/unknown trigger falls back to no cause segment rather than leaking a raw internal
# string like "sensor_closed_resume" onto the UI.
# Issue #1341: the values are catalog keys (status area), rendered in the viewer's language.
_GRACE_TRIGGER_LABELS: Final[dict[str, str]] = {
    "fan_manual_override": "status.grace_cause.fan_manual_override",
    "fan_off": "status.grace_cause.fan_off",
    "dashboard_resume": "status.grace_cause.dashboard_resume",
    "physical_drift_correction": "status.grace_cause.physical_drift_correction",
    "override_confirmed": "status.grace_cause.override_confirmed",
    "sensor_closed_resume": "status.grace_cause.sensor_closed_resume",
    "nat_vent_exit_resume": "status.grace_cause.nat_vent_exit_resume",
}

# Registered exceptions to the Status Card Ontology's "Next Automation must not
# contain time-of-day phrasing" rule (CLAUDE.md, Issue #527). The nat_vent_cutoff
# grant (Issue #534/#847-followup) is retired as of Issue #849: that candidate told
# the occupant to close/reopen windows, an action CA cannot execute (no window
# actuator) — the candidate itself was removed rather than reworded, so the
# exception it needed no longer applies. The mechanism stays available here for a
# future candidate that is a genuinely automation-executed action and needs a
# time-disambiguation exception — see tests/test_status_card_ontology.py, which
# structurally enforces that every clock-time-bearing candidate in
# next_automation_action() is either exception-tagged and listed here, or
# doesn't exist. Do not add an entry here without also adding the matching
# `# ontology-exception: <slug>` comment directly above the candidate, and vice versa
# — the test checks both directions.
_ONTOLOGY_TIME_EXCEPTIONS: Final[set[str]] = set()

# Next User Action flavor text for occupancy modes where there's nothing for the
# occupant to do (Issue #527). Date-seeded rotation (see _pick_daily_line()) picks
# one line per calendar day so the dashboard doesn't flicker between refreshes.
_AWAY_ACTION_MESSAGES: tuple[i18n.Msg, ...] = (
    i18n.Msg("status.next_action_away_1"),
    i18n.Msg("status.next_action_away_2"),
    i18n.Msg("status.next_action_away_3"),
    i18n.Msg("status.next_action_away_4"),
    i18n.Msg("status.next_action_away_5"),
    i18n.Msg("status.next_action_away_6"),
    i18n.Msg("status.next_action_away_7"),
    i18n.Msg("status.next_action_away_8"),
    i18n.Msg("status.next_action_away_9"),
    i18n.Msg("status.next_action_away_10"),
)
# Issue #1369: no "deep" here -- with the #1347 separate vacation setpoints a vacation band can be
# as mild as (or milder than) away, so these lines only claim what is always true.
_VACATION_ACTION_MESSAGES: tuple[i18n.Msg, ...] = (
    i18n.Msg("status.next_action_vacation_1"),
    i18n.Msg("status.next_action_vacation_2"),
    i18n.Msg("status.next_action_vacation_3"),
    i18n.Msg("status.next_action_vacation_4"),
    i18n.Msg("status.next_action_vacation_5"),
    i18n.Msg("status.next_action_vacation_6"),
    i18n.Msg("status.next_action_vacation_7"),
    i18n.Msg("status.next_action_vacation_8"),
    i18n.Msg("status.next_action_vacation_9"),
    i18n.Msg("status.next_action_vacation_10"),
)

# Issue #1341: automation-status code -> catalog key (one literal per key, so the key audit sees every use).
_AUTO_STATUS_KEYS: Final[dict[str, str]] = {
    "disabled": "status.auto.disabled",
    "fireplace_away": "status.auto.fireplace_away",  # Issue #1545
    "starting_weather": "status.auto.starting_weather",
    "starting_init": "status.auto.starting_init",
    "windows_planned": "status.auto.windows_planned",
    "nat_vent": "status.auto.nat_vent",
    "nat_vent_soft_start": "status.auto.nat_vent_soft_start",
    "paused_away": "status.auto.paused_away",
    "paused_vacation": "status.auto.paused_vacation",
    "paused_door_window": "status.auto.paused_door_window",
    "override_pending": "status.auto.override_pending",
    "override_stuck": "status.auto.override_stuck",
    "resumed_door_window": "status.auto.resumed_door_window",
    "grace_period": "status.auto.grace_period",
    "tou_precondition": "status.auto.tou_precondition",
    "arrival": "status.auto.arrival",  # Issue #1981
    "early_start": "status.auto.early_start",  # Issues #2004 / #2008
    "tou_high_cost": "status.auto.tou_high_cost",
    "tou_high_cost_idle": "status.auto.tou_high_cost_idle",
    "tou_high_cost_lower": "status.auto.tou_high_cost_lower",  # Issue #1984
    "tou_high_cost_off": "status.auto.tou_high_cost_off",  # Issue #1984 (part C)
    "tou_high_cost_arrival": "status.auto.tou_high_cost_arrival",  # Issue #1984: someone came home
    "active_vacation": "status.auto.active_vacation",
    "active_away": "status.auto.active_away",
    "active_guest": "status.auto.active_guest",
    "tou_skipped": "status.auto.tou_skipped",  # Issues #1558/#1565
    "active": "status.auto.active",
}


def _pick_daily_line(pool: tuple[Any, ...], salt: str) -> Any:
    """Deterministically pick one line from ``pool`` per calendar day.

    Stable across repeated calls within the same day (no flicker on the ~30-min
    update cycle); changes the next day. ``salt`` distinguishes independent pools
    (e.g. "away" vs "vacation") so they don't rotate in lockstep.
    """
    today = dt_util.now().date().isoformat()
    index = int(hashlib.sha256(f"{today}:{salt}".encode()).hexdigest(), 16) % len(pool)
    return pool[index]


def clock_time(value: datetime | time) -> i18n.Time:
    """A wall-clock ``i18n.Time`` param for a datetime (shown in local time) or a bare ``time`` (today's date)."""
    if isinstance(value, datetime):
        return i18n.Time(dt_util.as_local(value))
    now = dt_util.now()
    return i18n.Time(datetime.combine(now.date(), value, tzinfo=now.tzinfo))


def _clock_text(value: datetime | time) -> CodedText:
    """A clock time as status text (``status.clock``): the English text is ``3:45 PM``; ``msg`` follows the language."""
    return CodedText("clock", i18n.Msg("status.clock", t=clock_time(value)))


def _label_text(label: i18n.Msg | str) -> CodedText:
    """An automation-candidate label (a catalog message, or plain text the timeline still produces) as status text."""
    msg = msg_of(label)  # a bare Msg, or a CardText from the timeline that carries one (it must not lose it)
    if msg is not None:
        return CodedText(msg.key.rsplit(".", 1)[-1], msg)
    return CodedText("timeline_step", None, text=str(label))


def _with_hvac_mode(c: DayClassification, mode: str) -> DayClassification:
    """Issue #1544: ``c`` with its day mode replaced, for display. A shallow copy, never ``dataclasses.replace()``:
    DayClassification re-derives its recommendations (hvac_mode included) in ``__post_init__``."""
    out = copy.copy(c)
    out.hvac_mode = mode
    return out


def armed_family_label(ae: Any) -> str | None:
    """Issue #1066: "heating"/"cooling"/None from the thermostat's actual mode (not the FSM flag)."""
    try:
        fam = ae.heat_or_cool.current_thermostat_family(dt_util.now())
    except Exception:  # noqa: BLE001 - diagnostics must never break the debug view
        return None
    value = getattr(fam, "value", None)
    return value if isinstance(value, str) else None


def comfort_hold_msg(ae: Any, now: datetime, unit: str = "fahrenheit") -> i18n.Msg | None:
    """Issue #1073: plain-language settling-guard hold ("holding cooling: ..."), None when not holding.

    Built from ``HeatOrCool.last_comfort_hold``. "until" is the ABSOLUTE time the recency window
    lapses (the ran timestamp + window, stored as ``until_ts`` when the hold starts/refreshes); it falls
    back to now + (window - ran) only for a record without ``until_ts``. Temperatures are shown in the
    user's display unit (``unit``) and the text carries no entity identifiers.
    """
    try:
        hold = ae.heat_or_cool.last_comfort_hold
        if not isinstance(hold, dict):
            return None
        candidate = hold.get("candidate_family")
        # Any: the all(isinstance(...)) check below is what makes these numbers
        depth: Any = hold.get("depth_f")
        tolerance: Any = hold.get("tolerance_f")
        ran: Any = hold.get("opposite_ran_min_ago")
        window: Any = hold.get("window_min")
        if not isinstance(candidate, str) or not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in (depth, tolerance, ran, window)
        ):
            return None
        side = "floor" if candidate == "heating" else "ceiling"
        until_dt: datetime | None = None
        until_raw = hold.get("until_ts")
        if isinstance(until_raw, str):
            try:
                until_dt = datetime.fromisoformat(until_raw)
            except ValueError:
                until_dt = None
        if until_dt is None:
            until_dt = instant_after(max(0.0, float(window) - float(ran)) * 60.0, now=now)
        if hold.get("zone") == "margin":
            where: i18n.Msg = i18n.Msg("status.comfort_hold.where_margin", side=side)
        else:
            where = i18n.Msg("status.comfort_hold.where_past", depth=i18n.TempDelta(float(depth), unit, 1), side=side)
        return i18n.Msg(
            "status.comfort_hold.holding",
            candidate="heating" if candidate == "heating" else "cooling",
            where=where,
            tolerance=i18n.TempDelta(float(tolerance), unit, 1),
            ran=int(round(ran)),
            until=clock_time(until_dt),
        )
    except Exception:  # noqa: BLE001 - diagnostics must never break the debug view
        return None


def comfort_hold_label(ae: Any, now: datetime, unit: str = "fahrenheit") -> str | None:
    """The settling-guard hold sentence in English (see ``comfort_hold_msg``), None when not holding."""
    msg = comfort_hold_msg(ae, now, unit)
    return i18n.render_en(msg) if msg is not None else None


def _msg_wire(msg: Any) -> dict | None:
    """``Msg.to_wire()`` of a row's message, or None (a row without one, or an older row type; Issue #1341)."""
    return msg.to_wire() if isinstance(msg, i18n.Msg) else None


def _invariant_rows(violations: Any) -> list[dict[str, Any]]:
    """Status-payload rows for the invariant violations, with the ``detail_msg`` wire sibling (Issue #1341)."""
    return [
        {"invariant": v.name, "detail": v.detail, "detail_msg": _msg_wire(getattr(v, "detail_msg", None))}
        for v in violations
    ]


def _entity_health_rows(issues: Any) -> list[dict[str, Any]]:
    """Status-payload rows for the entity-health issues, with ``friendly_name_msg`` / ``detail_msg`` siblings."""
    return [
        {
            "config_key": i.config_key,
            "entity_id": i.entity_id,
            "friendly_name": i.friendly_name,
            "friendly_name_msg": _msg_wire(getattr(i, "friendly_name_msg", None)),
            "criticality": i.criticality,
            "status": i.status,
            "detail": i.detail,  # Issue #1181: what Climate Advisor is doing about it
            "detail_msg": _msg_wire(getattr(i, "detail_msg", None)),
        }
        for i in issues
    ]


class StatusHost(ZoneHost):
    """What only this part asks of its zone. All of it is read, except the published card values (``show``)."""

    @property
    def automation_enabled(self) -> bool:
        """Automation is switched on (off: Climate Advisor only watches)."""
        return self._c._automation_enabled

    @property
    def language(self) -> str:
        """The language of Home Assistant itself, for text that is not rendered by the dashboard."""
        return i18n.hass_language(getattr(self._c, "hass", None))

    # ---- start-up ----

    @property
    def settling_until(self) -> str | None:
        """When the zone has settled after a restart (ISO), at the latest."""
        return self._c._startup_coalesce_expiry

    @property
    def startup_wait_over(self) -> bool:
        """The settling time has passed; what is still missing is the weather."""
        return self._c._startup_timer_fired

    # ---- the plan ----

    def plan(self, *, live: bool = True) -> Any:
        """The plan of the day as the cards read it, None without one (``TimelineLive.shown``)."""
        return self._c.timeline.shown(live=live)

    @property
    def pre_cool_target(self) -> float | None:
        """What tonight's overnight pre-cool cools to."""
        return self._c.pre_cool.target

    @property
    def pre_cool_status(self) -> Any:
        """The overnight pre-cool's own status line, None without one."""
        return self._c.pre_cool.status

    def outdoor_direction_ok(
        self, outdoor: float | None, indoor: float | None, heat: float, cool: float, *, humid: HumidAirVerdict | None
    ) -> bool:
        """Whether the outdoor air moves the house the right way, within these comfort edges."""
        return self._c._outdoor_direction_ok(outdoor, indoor, heat, cool, humid=humid)

    def linked_note(self) -> tuple[str, dict[str, Any]] | None:
        """What this zone does for the zones it is linked with."""
        return self._c.target_band.linked_note()

    @property
    def early(self) -> EarlyStartLive:
        return self._c.early

    @property
    def comfort_stall(self) -> ComfortStallLive:
        return self._c.comfort_stall

    # ---- doors and windows ----

    @property
    def door_window_sensors(self) -> list[str]:
        """The monitored door and window sensors, groups resolved."""
        return self._c.openings.sensors

    @property
    def door_window_delays(self) -> Mapping[str, Any]:
        """The sensors that opened and wait for their delay."""
        return self._c.openings.open_timers

    def sensor_open(self, entity: str) -> bool:
        return self._c.openings.is_open(entity)

    def sensor_unreadable(self, entity: str) -> bool:
        """The sensor gives no reading now."""
        return self._c.openings.real_reading(self._c.hass.states.get(entity)) is None

    def sensor_holds_open(self, entity: str) -> bool:
        """Whether an unreadable sensor counts as open, because its last reading was."""
        return self._c.openings.holds_open(entity)

    def sensor_last_readings(self) -> Mapping[str, str]:
        return self._c.openings.last_readings

    # ---- the published values ----

    @property
    def published(self) -> bool:
        """The zone's entities have values (the first planning cycle is done)."""
        return bool(getattr(self._c, "data", None))

    def shown_outdoor_temp(self) -> Any:
        """The outdoor temperature the entities show."""
        return self._c.data.get(ATTR_OUTDOOR_TEMP)

    def show(self, fields: dict[str, Any]) -> None:
        """Replace these values of the zone's entities; ``update_entities`` makes them visible."""
        self._c.data.update(fields)

    def effective_target(
        self, *, hvac_mode: str | None, target_temp: float | None, fan_status: Any
    ) -> tuple[float | None, str | None]:
        """What the house aims for now, and which source says so."""
        return self._c.target_band.effective_target_now(
            hvac_mode=hvac_mode, target_temp=target_temp, fan_status=fan_status
        )

    @property
    def briefing(self) -> BriefingLive:
        return self._c.briefing

    @property
    def watch(self) -> WatchLive:
        return self._c.watch

    def blower_balance(self) -> dict[str, Any] | None:
        """Whether the fan runs to even out the rooms, and why; None while that is not set up."""
        return self._c._blower_balance_attribute()

    def learning_status(self) -> dict[str, Any]:
        """The Thermal learning switch and why learning is excluded now."""
        return self._c.learning_pause.status()

    def ai_status(self) -> str:
        """What the AI service last did, or "disabled" without one."""
        client = self._c.ai_client
        return client.get_status()["status"] if client else "disabled"

    def coast_view(self) -> dict[str, Any] | None:
        """How the thermostat coasts on the radiators' stored heat now; None while it does not."""
        return el.coast_view_of(self._c)


class StatusLive(ZonePart):
    """What one zone says on its cards. It keeps no state: every call reads the zone as it is. Event loop only."""

    host: StatusHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = StatusHost(coordinator)

    # ---- Status ----

    def automation_status(self) -> CodedText:
        """Compute the current automation status (English text + stable ``code`` + translatable ``msg``).

        Issue #1205: the occupant's fan requests that outlive the running grace (the fan-off hold, a fan run) are
        named on the card even when no grace runs at all (the grace branch already adds them via
        ``_grace_detail()``).
        """
        core_status: object = self._automation_status_core()  # object: a test double may return a plain string
        if not isinstance(core_status, CodedText):  # a plain string (a test double): no code, no message
            status = CodedText("unknown", None, text=str(core_status))
            if status == "disabled" or status.startswith("starting"):
                return status
        else:
            status = core_status
            if status.code == "disabled" or status.code.startswith("starting"):
                return status
        ae = self.host.engine
        trigger = getattr(ae, "_last_grace_trigger", None) if getattr(ae, "_grace_active", False) is True else ""
        extra = self.host.fan.occupant_requests_text(ae, trigger if isinstance(trigger, str) else "")
        # The grace branches already carry the fan-request detail (``_grace_detail``); never name it twice.
        if not extra or status.fan_detail_included:
            return status
        if status.msg is None:
            return CodedText(status.code, None, text=f"{status}{extra}")
        return CodedText(
            status.code,
            # a non-empty detail is the CodedText ``fan.occupant_requests_text`` builds (its other result is "")
            i18n.Msg("status.auto.with_fan_requests", base=status.msg, requests=cast(CodedText, extra).msg or ""),
        )

    def _automation_status_core(self) -> CodedText:
        """The status before the separate-fan-request detail is added (a ``CodedText``; codes in ``status.auto.*``)."""

        def _status(code: str, **params: Any) -> CodedText:
            return CodedText(code, i18n.Msg(_AUTO_STATUS_KEYS[code], **params))

        if not self.host.automation_enabled:
            return _status("disabled")
        # Bug 1 (Issue #321): Surface startup coalescing window in status
        if self.host.settling:
            # Issue #396: the coalesce check only runs once weather data is available
            # (it lives inside `if forecast:` in _async_update_data()) — if the 5-min
            # timer has already fired but classification still isn't set, the real
            # blocker is the weather entity, not coalescing itself. Without this
            # distinction the status card says "waiting for coalescing" indefinitely
            # with no clue that the actual cause is a weather integration that hasn't
            # come back after restart.
            if self.host.startup_wait_over and self.host.classification is None:
                return _status("starting_weather")
            return _status("starting_init")
        # Check if windows are open during a planned window period (not a pause)
        if self.host.engine._is_within_planned_window_period() and self.host.any_sensor_open():
            return _status("windows_planned")
        if self.host.engine.natural_vent.active:
            # Issue #415: no numeric target here. This string is cached for up to
            # update_interval (30 min), but api.py recomputes target_band.nat_vent_cycling_band()
            # live on every dashboard poll for the cycling-band line — so a number embedded
            # here can silently drift from the live band across a sleep-window boundary
            # (e.g. cached "71°F" vs. live "64°F–66°F"). The live band is the only place
            # this temperature is shown now; don't reintroduce it here.
            # Issue #540: soft-start is a distinct sub-mode (purge/comfort at parity, not
            # bulk free-cooling) — surfaced here per the Status Card Ontology, since this
            # is the one card where mechanism state belongs.
            if self.host.engine.natural_vent.soft_start:
                return _status("nat_vent_soft_start")
            return _status("nat_vent")
        if self.host.engine.is_paused_by_door:
            # Issue #1095: a grace period can be active while door/window-paused (e.g. a
            # fan-off grace holding nat-vent back). This branch used to return first and
            # never mention it, so the one thing blocking free cooling was invisible on the
            # Status card. Same compact "label — duration (ends HH:MM)" shape as the grace
            # branch below; `is True` because tests stub the engine as a bare MagicMock.
            _pae = self.host.engine
            _grace_on = _pae._grace_active is True
            _grace_note: i18n.Msg | str = (
                i18n.Msg(
                    "status.auto.grace_note",
                    source=str(_pae._last_resume_source or "automation"),
                    detail=msg_of(self._grace_detail(_pae)) or "",
                )
                if _grace_on
                else ""
            )
            if self.host.occupancy_mode == OCCUPANCY_AWAY:
                _paused = _status("paused_away", grace=_grace_note)
            elif self.host.occupancy_mode == OCCUPANCY_VACATION:
                _paused = _status("paused_vacation", grace=_grace_note)
            else:
                _paused = _status("paused_door_window", grace=_grace_note)
            _paused.fan_detail_included = _grace_on
            return _paused
        # Issue #1985: a thermostat completely off while nobody is home never starts, so it outranks the outage lines
        if self.host.engine.full_off_now():
            _full_off = self.host.away_off.status_line()
            if _full_off is not None:
                return _full_off
        # Issue #1983: the thermostat in use stopped responding and the other one is held (the wait, or the choice)
        _outage = self.host.sources.outage_status()
        if _outage is not None:
            return _outage
        # Issue #1985: a thermostat set to Off while nobody is home (held at a safe temperature, or off)
        if self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            _away_off = self.host.away_off.status_line()
            if _away_off is not None:
                return _away_off
        if self.host.engine._override_confirm_pending:
            return _status("override_pending")
        # Bug 2 (Issue #321): detect stuck grace before the normal grace-active path
        _ae2 = self.host.engine
        if _ae2._manual_override_active and not _ae2._grace_active and _ae2._grace_end_time is not None:
            _se = dt_util.parse_datetime(_ae2._grace_end_time)
            if _se is not None and dt_util.now() > _se:
                return _status("override_stuck")
        if self.host.engine._grace_active:
            if self.host.engine._resumed_from_pause:
                # Issue #1095: was a bare string with no timing; the resume starts a real
                # grace whose end time the occupant needs. The cause is already in the
                # wording, so only the duration/end clause is appended (same #860 rule).
                if self.host.engine.fan_owner.remote_timer_hours is not None:
                    return _status("resumed_door_window", remaining="")
                return _status(
                    "resumed_door_window",
                    remaining=msg_of(self._grace_remaining(self.host.engine)) or "",
                )
            source = str(self.host.engine._last_resume_source or "automation")
            # Issue #625: previously appended the full _last_action_reason sentence here
            # (Issue #620) — for fan-triggered grace periods that duplicated what the Fan
            # (WHF) card already says, and for manual thermostat overrides
            # (_confirm_override() never calls _record_action()) it was blank or a stale
            # leftover from an unrelated earlier action. Use the short _GRACE_TRIGGER_LABELS
            # lookup instead — same compact "cause — duration (ends HH:MM)" shape the Fan
            # (WHF) card already uses. Full detail remains on the Debug tab
            # (_last_action_reason), unaffected by this change.
            # Issue #1095: the label + #860 duration rule below now live in
            # _grace_detail() so the door/window-paused branch above shares them.
            # Issue #860: when a Fan (WHF)/(HVAC) remote timer is active
            # (fan_owner.remote_timer_hours is not None), that card already displays this
            # grace's original duration + expiry ("remote timer: Xh (ends HH:MM)") —
            # sourced from the original RF-remote token. Status's own duration clause is
            # derived from a DIFFERENT field (_grace_duration_seconds, the
            # remaining-from-arm value), which legitimately diverges from the remote-timer
            # token after an HA-restart re-arm (Issue #677: the restart reconcile sets
            # remaining-time into _grace_duration_seconds for real timer scheduling but
            # leaves fan_owner.remote_timer_hours as the original token for session-identity
            # matching, per Issue #530) — showing both produced two different numbers for
            # what the occupant understands as one timer. Omit Status's clause entirely
            # whenever the Fan card already owns this information; the Fan card becomes
            # the sole source for original setting + expiry in that case. This is a
            # data-driven condition (not a hardcoded trigger-name allowlist) so any future
            # grace-trigger cause that happens to co-occur with an active remote timer is
            # automatically handled correctly with no further maintenance.
            _grace = _status(
                "grace_period",
                source=source,
                detail=msg_of(self._grace_detail(self.host.engine)) or "",
            )
            _grace.fan_detail_included = True
            return _grace
        # Issue #1545: a fireplace burns — heating is held at the Away range (the same sentence every surface quotes);
        # nobody home: the setback applies and cooling and the fans stay off while it burns.
        if self.host.fireplace.burning:
            _fire_hold = self.host.current_hold()
            if _fire_hold is not None and _fire_hold.fireplace:
                _fire_msg = hold_sentence_msg(
                    _fire_hold, self.host.config.get("temp_unit", "fahrenheit"), lowercase=True
                )
                if _fire_msg is not None:
                    return CodedText("fireplace_hold", _fire_msg)
            elif self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
                return _status("fireplace_away")
        # Issue #786: TOU scheduler pre-conditioning — a mechanism reason, per the Status
        # Card Ontology this is the one card it belongs on. Same compact "short label —
        # duration (ends HH:MM)" shape _grace_remaining() already established.
        # Issue #1544: a bank the zone cannot run (a lockout, the season, missing equipment) is suppressed (phase 1),
        # so Status never says "pre-cooling" / "pre-heating" for it; the band in force is what the branches below say.
        if self.host.tou.bank_owns_setpoint():
            # Issue #1404: the same sentence every surface quotes (current_hold()): what the house is pre-cooled /
            # pre-heated to, until when, and the band it goes back to. A bank that something defers (an unconfirmed
            # change, the whole-house fan) is not claimed: the branches below say what is in force. When the hold
            # cannot be resolved the earlier short wording stays.
            _hold = self.host.current_hold()
            if _hold is not None:
                _sentence = hold_sentence_msg(_hold, self.host.config.get("temp_unit", "fahrenheit"), lowercase=True)
                if _sentence is not None:
                    return CodedText("tou_hold", _sentence)
            else:
                return _status("tou_precondition", **self.host.tou.bank_status_params())
        _linked = self._linked_status()
        if _linked is not None:
            return _linked
        if (_early := self.host.early.status_params()) is not None:
            return _status("early_start", **_early)
        if (_arrival := self.host.arrival.status_params()) is not None:
            return _status("arrival", **_arrival)
        # Investigation D / Phase 3d: the high-cost period itself (not just the lead time before it), also when the
        # day's plan neither heats nor cools: it says that the schedule was looked at and does not apply.
        if (_high_cost := self.host.tou.high_cost_status()) is not None:
            return _status(_high_cost[0], **_high_cost[1])
        if self.host.occupancy_mode == OCCUPANCY_VACATION:
            return _status("active_vacation")
        if self.host.occupancy_mode == OCCUPANCY_AWAY:
            return _status("active_away")
        if self.host.occupancy_mode == OCCUPANCY_GUEST:
            return _status("active_guest")
        # Issues #1558/#1565 (lowest priority): a high-cost window whose schedules were all skipped, and why.
        if (_skipped := self.host.tou.skipped_status_params()) is not None:
            return _status("tou_skipped", **_skipped)
        return _status("active")

    def _grace_detail(self, ae: AutomationEngine) -> str | CodedText:
        """Status-card grace detail: ' — <cause>' plus ' — <duration> (ends HH:MM)' (Issues #625/#860/#1095).

        Single definition used by every Status string that mentions a grace period.
        Issue #860: when a Fan remote timer is active (`fan_owner.remote_timer_hours` set) the
        Fan card owns the duration/expiry, so only the cause label is returned here.
        """
        _trigger = getattr(ae, "_last_grace_trigger", None) or ""
        _label_key = _GRACE_TRIGGER_LABELS.get(_trigger, "")
        _cause = i18n.Msg("status.part.cause", cause=i18n.Msg(_label_key)) if _label_key else ""
        _fan = msg_of(self.host.fan.occupant_requests_text(ae, _trigger))
        _remaining = "" if ae.fan_owner.remote_timer_hours is not None else msg_of(self._grace_remaining(ae))
        if not _cause and _fan is None and not _remaining:
            return ""
        return CodedText(
            "grace_detail",
            i18n.Msg(
                "status.part.grace_detail",
                cause=_cause,
                fan=_fan if _fan is not None else "",
                remaining=_remaining or "",
            ),
        )

    def _grace_remaining(self, ae: AutomationEngine) -> str | CodedText:
        """Format grace duration + end time as ' — 30 min (ends H:MM AM)', matching the
        Fan (WHF) card's 'remote timer: Xh (ends HH:MM)' style (Issue #625).

        Returns "" if the timestamp/duration is missing, unparseable, or already in the
        past — never raises (Issue #498: dashboard showed grace was active but never said
        when it would end, the single most useful piece of information during an override).

        Issue #860: as of the caller's fan-remote-timer check in `automation_status()`,
        this is only invoked when `fan_owner.remote_timer_hours is None` — whenever a Fan
        (WHF)/(HVAC) remote timer is active, that card already owns and displays the
        duration + expiry (from the original RF-remote token), and Status's own duration
        source (`_grace_duration_seconds`, a remaining-from-arm value) can legitimately
        diverge from it after an HA-restart re-arm (Issue #677/#530), producing two
        different numbers for what the occupant understands as one timer.
        """
        end_iso = getattr(ae, "_grace_end_time", None)
        duration_s = getattr(ae, "_grace_duration_seconds", None)
        # isinstance guards: tests frequently stub the automation engine as a bare
        # MagicMock() without setting these attributes — an unset MagicMock attribute is
        # truthy, so `if not end_iso` alone wouldn't catch it. Treat anything that isn't a
        # real string/number as "no data", matching the existing defensive pattern used for
        # mocked dt_util elsewhere in this codebase (never raise on test doubles).
        if not isinstance(end_iso, str) or not end_iso:
            return ""
        if not isinstance(duration_s, (int, float)) or isinstance(duration_s, bool):
            return ""
        end_dt = dt_util.parse_datetime(end_iso)
        if not isinstance(end_dt, datetime):
            return ""
        now_raw: object = dt_util.now()  # object: tests stub the clock
        if not isinstance(now_raw, datetime):
            return ""
        now = now_raw
        remaining_s = (end_dt - now).total_seconds()
        if remaining_s <= 0:
            return ""
        return CodedText(
            "grace_remaining",
            i18n.Msg("status.part.remaining", dur=i18n.Duration(duration_s), t=clock_time(end_dt)),
        )

    def _linked_status(self) -> CodedText | None:
        """The Status line while this zone holds back for a linked zone, or heats in its place (Issue #1986)."""
        note = self.host.linked_note()
        return CodedText("linked_zones", linked_sentence_msg(note, lowercase=True)) if note is not None else None

    def hvac_control_issues(self) -> list[dict[str, Any]]:
        """Open "thermostat is not following commands" episodes for the Status card (Issue #1049, change 7).

        Occupant outcome: Status used to read "active" while a thermostat that ignored the
        mode request left the house cold. Each entry mirrors the ``invariant_violations``
        shape (``{issue, detail}``); the detail is diagnostic, not an instruction. Entries
        exist only while the engine's episode is open, so they clear on recovery.
        """
        ae: AutomationEngine | None = self.host.engine  # None on a partially built coordinator (tests)
        if ae is None:
            return []
        now = dt_util.now()

        def _minutes_since(since: Any) -> int | None:
            if isinstance(since, datetime):
                return max(0, int(seconds_since(since, now=now) // 60))
            return None

        def _entry(issue: str, msg: i18n.Msg) -> dict[str, Any]:
            # ``detail`` is the English record text; ``detail_msg`` is the translatable form (Issue #1341).
            return {"issue": issue, "detail": i18n.render_en(msg), "detail_msg": msg.to_wire()}

        issues: list[dict[str, Any]] = []
        rec = getattr(ae, "_hvac_write_record", None)
        requested = getattr(rec, "episode_reason", None)
        state = self.host.hass.states.get(ae.climate_entity)
        live = getattr(state, "state", None)
        # Never show a self-contradicting entry: hidden while the occupant owns the thermostat
        # and whenever the thermostat already reports the mode the entry is about. Shared by
        # mode_not_obeyed and (Issue #1121) command_failing.
        user_owns = bool(ae._manual_change_protected())

        def _contradicted(mode: str) -> bool:
            # Issue #1756: a heat-only "auto" that holds the setpoint CA sent is not a contradiction either
            return user_owns or live == mode or ae.live_mode_aligned_via_setpoint(mode) is True

        if isinstance(requested, str) and requested and not _contradicted(requested):
            mins = _minutes_since(getattr(rec, "mismatch_since", None))
            if mins is not None:
                msg = i18n.Msg(
                    "notify.control_mode_not_obeyed_for",
                    requested=hvac_mode_word(requested),
                    live=hvac_mode_word(live),
                    minutes=mins,
                )
            else:
                msg = i18n.Msg(
                    "notify.control_mode_not_obeyed", requested=hvac_mode_word(requested), live=hvac_mode_word(live)
                )
            issues.append(_entry("mode_not_obeyed", msg))
        failed_mode = getattr(ae, "_hvac_cmd_fail_mode", None)
        if getattr(ae, "_hvac_cmd_fail_announced", None) and isinstance(failed_mode, str) and failed_mode:
            # Issue #1121: held until the episode is >= HVAC_CMD_FAIL_BANNER_MIN_AGE_MIN old
            # (one brief error the next command fixes never shows), and hidden when it would
            # contradict the thermostat. The ERROR log and the incident are not held.
            mins = _minutes_since(getattr(ae, "_hvac_cmd_fail_since", None))
            if mins is not None and mins >= HVAC_CMD_FAIL_BANNER_MIN_AGE_MIN and not _contradicted(failed_mode):
                issues.append(
                    _entry(
                        "command_failing",
                        i18n.Msg("notify.control_command_failing", mode=hvac_mode_word(failed_mode), minutes=mins),
                    )
                )
        # Issue #1048 change 9: the comfort stall entry. Hidden while a mode-not-obeyed
        # episode is open -- that entry already says why the equipment is not running.
        stall = self.host.comfort_stall.status
        if isinstance(stall, dict) and stall and not any(i["issue"] == "mode_not_obeyed" for i in issues):
            issues.append(dict(stall))
        return issues

    def contact_status(self) -> CodedText:
        """Compute the contact sensor summary (English text + ``code`` + ``msg``).

        Issue #1181: a sensor that cannot be read is never summarised as closed -- it is called out with
        what Climate Advisor is doing about it ("held open" when its last real reading was open).
        Codes: ``no_sensors``, ``all_closed``, ``counts`` (open and/or not-responding counts in the message).
        """
        if not self.host.door_window_sensors:
            return CodedText("no_sensors", i18n.Msg("status.contact.no_sensors"))
        open_count = sum(1 for s in self.host.door_window_sensors if self.host.sensor_open(s))
        dark = [s for s in self.host.door_window_sensors if self.host.sensor_unreadable(s)]
        if open_count == 0 and not dark:
            return CodedText("all_closed", i18n.Msg("status.contact.all_closed"))
        parts: list[i18n.Msg] = [i18n.Msg("status.contact.open", n=open_count)] if open_count else []
        if dark:
            held = sum(1 for s in dark if self.host.sensor_holds_open(s))
            if held:
                parts.append(i18n.Msg("status.contact.dark_held", n=len(dark), held=held))
            else:
                parts.append(i18n.Msg("status.contact.dark", n=len(dark)))
        msg = parts[0] if len(parts) == 1 else i18n.Msg("status.contact.join", a=parts[0], b=parts[1])
        return CodedText("counts", msg)

    def contact_details(self) -> list[dict[str, Any]]:
        """Return per-sensor details for contact status attributes.

        Issue #1181: ``unreadable`` / ``last_reading`` / ``treated_as`` say what a dark sensor reads as.
        """
        details = []
        for sensor_id in self.host.door_window_sensors:
            friendly = sensor_id.split(".")[-1].replace("_", " ").title()
            unreadable = self.host.sensor_unreadable(sensor_id)
            details.append(
                {
                    "entity_id": sensor_id,
                    "friendly_name": friendly,
                    "open": self.host.sensor_open(sensor_id),
                    "unreadable": unreadable,
                    "last_reading": self.host.sensor_last_readings().get(sensor_id),
                    "treated_as": "open" if self.host.sensor_holds_open(sensor_id) else "closed",
                }
            )
        return details

    def zone_lockout(self) -> CodedText | None:
        """Issue #1699: the engine's zone lockout Status line (None when no policy lock is active, or no engine)."""
        engine = self.host.engine
        fn = getattr(engine, "zone_lockout_status", None)
        if fn is None:
            return None
        try:
            value = fn()
        except Exception:  # noqa: BLE001 - a status line must never break the update cycle
            _LOGGER.debug("Zone lockout status unavailable", exc_info=True)
            return None
        return value if isinstance(value, CodedText) else None

    def pre_cool_status(self) -> Any:
        """Issue #1544: the pre-cool Status line, without a "scheduled" / "rescheduled" promise while the zone cannot
        cool now (a lockout or the season engaged after the trigger was scheduled; the trigger then skips)."""
        status = self.host.pre_cool_status
        if code_of(status, "") in ("scheduled", "rescheduled") and not self.host.zone_service().cool:
            return None
        return status

    # ---- For you: what the occupant can do ----

    def next_action(
        self,
        c: DayClassification | None,
        *,
        indoor_temp: float | None = None,
        outdoor_temp: float | None = None,
        windows_physically_open: bool = False,
        ae: AutomationEngine | None = None,
    ) -> CodedText:
        """Compute the next recommended human action for display (English text + ``code`` + ``msg``).

        Every window/fan cooling (or heating) suggestion is gated on ONE live direction
        rule, ``_outdoor_direction_ok()`` against the band the thermostat is armed with
        (Issues #428, #1211, #1276) -- the same rule the live windows gate uses -- so this
        display text can never recommend an action that would work against the occupant's
        actual comfort goal (e.g. "open windows" into a house at its floor with the heat on).
        """
        unit = self.host.config.get("temp_unit", "fahrenheit")
        comfort_cool = comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL)
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        fan_enabled = fan_mode != FAN_MODE_DISABLED

        _LOGGER.info(
            "Next-action evaluation: zone=%s day_type=%s indoor=%s outdoor=%s windows_open=%s"
            " nat_vent=%s economizer=%s override=%s grace=%s paused_by_door=%s occupancy=%s",
            self.host.config.get("climate_entity"),
            c.day_type if c else "none",
            f"{indoor_temp:.1f}" if indoor_temp is not None else "?",
            f"{outdoor_temp:.1f}" if outdoor_temp is not None else "?",
            windows_physically_open,
            ae.natural_vent.active if ae else "?",
            ae.window_cooling.session_active if ae else "?",
            ae._manual_override_active if ae else "?",
            ae._grace_active if ae else "?",
            ae.is_paused_by_door if ae else "?",
            self.host.occupancy_mode,
        )

        # Issue #1692: while the humid-air guard blocks, no branch may invite the occupant to open the windows (the
        # same verdict the fan starts and the windows gate read); an open window is told to close (below).
        _humid = self.host.humid_blocks()
        _humid_dp = _humid.outdoor_dp_f if _humid is not None else None
        # Issue #1867: the same while the user's "Outdoor air not suitable" entity is on (worded first).
        _outdoor_air = self.host.outdoor_air_blocked()
        # Issue #1876: open windows would take the bedroom below the sleep floor before morning (bedtime advice).
        _bed = self.host.window_advice.bedtime_advice()
        _bed_wake_f = _bed.projected_wake_f if _bed is not None and _bed.close_before_bed else None
        _bed_room = self.host.window_advice.bedtime_room()

        def _decide(code: str, msg: i18n.Msg | str, *, warn: bool = False, **ctx: Any) -> CodedText:
            # ``msg`` is a catalog message, or plain text another module still produces (the timeline card).
            # A str subclass from another module (timeline_surfaces.CardText) carries its message on ``.msg``: keep it,
            # because the harness's advises_opening (Q6) and the ``_msg`` sibling read the card's message key.
            result = (
                CodedText(code, msg)
                if isinstance(msg, i18n.Msg)
                else CodedText(code, getattr(msg, "msg", None), text=msg)
            )
            if _outdoor_air and (advises_opening(result) or code == "outdoor_not_cooler"):
                # "isn't cooler yet" would blame the temperature; the user's own reason is the one that holds
                ctx = {**ctx, "withdrawn": code}
                code = "keep_closed_outdoor_air"
                result = CodedText(code, i18n.Msg("status.next_action.keep_closed_outdoor_air"))
            elif _bed_wake_f is not None and advises_opening(result):
                ctx = {**ctx, "withdrawn": code, "projected_wake": f"{_bed_wake_f:.2f}"}
                code = "keep_closed_tonight"
                result = CodedText(
                    code, i18n.Msg("status.next_action.keep_closed_tonight", room=_bed_room, temp=_tmp(_bed_wake_f))
                )
            elif _humid_dp is not None and advises_opening(result):
                ctx = {**ctx, "withdrawn": code, "outdoor_dp": f"{_humid_dp:.2f}"}
                code = "keep_closed_humid"
                result = CodedText(code, i18n.Msg("status.next_action.keep_closed_humid", dew_point=_tmp(_humid_dp)))
            ctx_str = " ".join(f"{k}={v}" for k, v in ctx.items())
            (_LOGGER.warning if warn else _LOGGER.info)("Next-action: %s (%s)", result, ctx_str)
            return result

        def _tmp(value: float) -> i18n.Temp:
            return i18n.Temp(value, unit)

        def _close_windows_msg(od: float, id_: float) -> i18n.Msg:
            return i18n.Msg("status.next_action.close_windows_not_helping", outdoor=_tmp(od), indoor=_tmp(id_))

        def _windows_helping_msg(od: float, id_: float) -> i18n.Msg:
            return i18n.Msg("status.next_action.windows_helping", outdoor=_tmp(od), indoor=_tmp(id_))

        if not c:
            return _decide("waiting_forecast", i18n.Msg("status.next_action.waiting_forecast"))

        # Issue #1404: while a time-of-use bank owns the thermostat the house is being pre-cooled / pre-heated on
        # purpose; the occupant's answer is "nothing", and the card says what the house is held to and until when
        # (the same sentence as Status). Judging "too warm / too cold" against the schedule band here would contradict
        # the thermostat. A bank something defers (door/window, override, nat-vent) is not claimed.
        _bank_hold = self.host.current_hold()
        _bank_msg = hold_sentence_msg(_bank_hold, unit, lowercase=True) if _bank_hold is not None else None
        if _bank_msg is not None:
            _code = "fireplace_hold" if getattr(_bank_hold, "fireplace", False) else "tou_hold"  # Issue #1545
            return _decide(_code, i18n.Msg("status.next_action.tou_hold", hold=_bank_msg))

        # Nobody home, but the house is not simply on its Away or Vacation temperatures: say what Status says.
        _not_steady = self._away_exception_action()
        if _not_steady is not None:
            return _decide(*_not_steady)

        # Occupancy guards (Issue #527): these answer "what should I do" with "nothing —
        # you're not here," which is legitimate comfort-relevant guidance, not automation
        # mechanism narration, so they stay ahead of the comfort-guidance branches below.
        if self.host.occupancy_mode == OCCUPANCY_VACATION:
            return _decide("vacation_line", _pick_daily_line(_VACATION_ACTION_MESSAGES, "vacation"))
        if self.host.occupancy_mode == OCCUPANCY_AWAY:
            return _decide("away_line", _pick_daily_line(_AWAY_ACTION_MESSAGES, "away"))

        # Issue #527: automation-mechanism state (override/grace/pause) used to be
        # narrated here directly, pre-empting the comfort guidance below and duplicating
        # what the Status card already says (automation_status()). That guard
        # block was removed — this card answers "what should I do for comfort," which is
        # true independent of whether the automation itself is currently paused/grace/
        # confirming. See docs/08-COMPUTATION-REFERENCE.md §9d for the prior (Issue #495)
        # instance of this exact duplication class, and CLAUDE.md's card-ontology table.

        now = dt_util.now().time()
        # Issue #1136: judge "too warm / too cold" against the band the thermostat is armed
        # with right now (sleep at night, setback away -- the engine's one resolver), not the
        # flat daytime comfort_heat/comfort_cool config values. Issue #1094: the resolver's awake
        # edges are awake_comfort_edges(), so the Prefer savings margin is already included.
        # With an engine the read goes through its _resolved_comfort_band() -- the same call (and the TOU
        # away/vacation expansion the thermostat is armed with, Issue #1080) the restore, override matching
        # and the status API use; without one, the bare resolver.
        if ae is not None:
            _armed = self.host.decide_sync(ae._resolved_comfort_band, c)
        else:
            _armed = resolve_active_band(
                c,
                self.host.config,
                occupancy_mode=self.host.occupancy_mode,
                now=dt_util.now(),
            )
        _armed_heat, _armed_cool = _armed.floor, _armed.ceiling
        # Issues #1211/#1276: ONE direction rule for every branch of this card (the windows-day evening branch
        # used the raw "outdoor cooler than indoor" test and told a house at its floor with the heat on to open
        # up). Stage B of the shared outside-air rule plus the thermostat's swing at a held edge, applied to the
        # band the thermostat is ARMED with (the gate uses the configured band and no held-edge margin, so the two
        # can differ when Prefer savings widens the band or the house sits within a swing of a held edge). The card
        # follows this live direction; the briefing follows the classifier's forecast answer, so the two can
        # legitimately differ for part of a day.
        direction_ok = self.host.outdoor_direction_ok(outdoor_temp, indoor_temp, _armed_heat, _armed_cool, humid=_humid)
        # Air going the wrong way: cooler air into a house the heat is holding (or warmer air into one the AC is).
        heat_side_veto = outdoor_temp is not None and indoor_temp is not None and outdoor_temp < indoor_temp
        if _outdoor_air and windows_physically_open:
            # Issue #1867: the user says the outdoor air is not suitable and it is coming in through the open windows.
            return _decide("close_windows_outdoor_air", i18n.Msg("status.next_action.close_windows_outdoor_air"))
        if _humid_dp is not None and windows_physically_open:
            # Issue #1692: humid air is coming in through the open windows; the thermostat stays off while they are
            # open, so closing them is the occupant's move (the close-the-windows notice says the same).
            return _decide(
                "close_windows_humid",
                i18n.Msg("status.next_action.close_windows_humid", dew_point=_tmp(_humid_dp)),
                outdoor_dp=f"{_humid_dp:.2f}",
            )

        if (
            _bed_wake_f is not None
            and windows_physically_open
            and not _in_sleep_window(dt_util.now(), self.host.config)
        ):
            # Issue #1876: advice only -- Climate Advisor cannot close windows. One sentence with the notice; before
            # bed only (review A-F1: inside the night the card never says "before bed").
            return _decide(
                "close_windows_before_bed",
                i18n.Msg("status.next_action.close_windows_before_bed", room=_bed_room, temp=_tmp(_bed_wake_f)),
                projected_wake=f"{_bed_wake_f:.2f}",
            )

        # Issue #817: prefer the ODE-adjusted cutoff (self.host.window_advice.plan, the same
        # value the briefing/TLDR table and the Next Automation card read) over the
        # static classifier close time — this card previously always used the static
        # hour, which could disagree with what "Today's Strategy" told the occupant.
        # Falls back to c.window_close_time when no plan is cached (e.g. before the
        # first cycle) or it has no cutoff for today.
        _plan = self.host.window_advice.plan
        _effective_close_time = resolve_with_fallback(
            _plan.get("nat_vent_cutoff") if _plan else None, c.window_close_time
        )

        # Issue #1230 R3b: the operation timeline is the plan. A window step it holds for today IS the card (its time is
        # the step's; the live direction rule only turns "open now" into "keep closed" when the reading disagrees).
        # Without a window step the plan has no window advice today, so no branch below may invite the occupant to
        # open up. No timeline at all (a partially built coordinator, the first moments before a classification):
        # the previous computation stays as the degraded path.
        _tl = self.host.plan(live=False)
        timeline_mode = _tl is not None
        if _tl is not None:
            _got = window_card_text(
                _tl,
                dt_util.now(),
                CardLive(
                    unit=unit,
                    indoor=indoor_temp,
                    outdoor=outdoor_temp,
                    windows_open=bool(windows_physically_open),
                    direction_ok=bool(direction_ok),
                    heat_side_veto=bool(heat_side_veto),
                    armed_heat=_armed_heat,
                    armed_cool=_armed_cool,
                    humid_dp_f=_humid_dp,
                ),
            )
            if _got is not None:
                return _decide("window_card", _got[0], step=_got[1].id)

        if c.windows_recommended:
            if not timeline_mode and c.window_open_time and now < c.window_open_time:
                return _decide(
                    "open_windows_at", i18n.Msg("status.next_action.open_windows_at", t=clock_time(c.window_open_time))
                )
            elif not timeline_mode and _effective_close_time and now < _effective_close_time:
                return _decide(
                    "close_windows_by",
                    i18n.Msg("status.next_action.close_windows_by", t=clock_time(_effective_close_time)),
                )
            elif now >= time(ECONOMIZER_EVENING_START_HOUR, 0):
                if windows_physically_open:
                    if outdoor_temp is not None and indoor_temp is not None and not direction_ok:
                        if heat_side_veto:
                            return _decide(
                                "close_windows_hold_heat",
                                i18n.Msg(
                                    "status.next_action.close_windows_hold_heat",
                                    outdoor=_tmp(outdoor_temp),
                                    indoor=_tmp(indoor_temp),
                                ),
                                outdoor=outdoor_temp,
                                indoor=indoor_temp,
                            )
                        return _decide(
                            "close_windows_not_helping",
                            _close_windows_msg(outdoor_temp, indoor_temp),
                            outdoor=outdoor_temp,
                            indoor=indoor_temp,
                        )
                    return _decide("windows_open_all_set", i18n.Msg("status.next_action.windows_open_all_set"))
                if outdoor_temp is not None and indoor_temp is not None:
                    if direction_ok and outdoor_temp < indoor_temp and not timeline_mode:
                        return _decide(
                            "open_windows_cooler",
                            i18n.Msg(
                                "status.next_action.open_windows_cooler",
                                outdoor=_tmp(outdoor_temp),
                                indoor=_tmp(indoor_temp),
                            ),
                            outdoor=outdoor_temp,
                            indoor=indoor_temp,
                        )
                    if heat_side_veto:
                        return _decide(
                            "keep_closed_hold_heat",
                            i18n.Msg(
                                "status.next_action.keep_closed_hold_heat",
                                outdoor=_tmp(outdoor_temp),
                                floor=_tmp(_armed_heat),
                            ),
                            outdoor=outdoor_temp,
                            indoor=indoor_temp,
                        )
                    return _decide(
                        "keep_closed_not_cooler",
                        i18n.Msg(
                            "status.next_action.keep_closed_not_cooler",
                            outdoor=_tmp(outdoor_temp),
                            indoor=_tmp(indoor_temp),
                        ),
                        outdoor=outdoor_temp,
                        indoor=indoor_temp,
                    )
                if not timeline_mode:
                    return _decide("open_windows_maybe", i18n.Msg("status.next_action.open_windows_maybe"))

        if c.day_type == DAY_TYPE_HOT:
            # Issue #876: threshold formula and morning-close/evening-open times now
            # share the same nat_vent_plan-derived values the briefing renders
            # (self.host.window_advice.plan, the single per-cycle computation — see
            # window_advice.compute_plan()), routed through the same
            # resolve_with_fallback() helper, instead of this card independently
            # recomputing `comfort_cool + ECONOMIZER_TEMP_DELTA` and hardcoding the
            # static ECONOMIZER_MORNING_END_HOUR/ECONOMIZER_EVENING_START_HOUR hours a
            # third and fourth time.
            #
            # Issue #878: close/open are now resolved TOGETHER via resolve_window_pair()
            # rather than as two independent resolve_with_fallback() calls — this exact
            # card had the identical unguarded-pairing shape as the briefing incident
            # #878 fixed (a late dynamic close paired with an earlier static-fallback
            # open), just not yet observed live here. resolve_window_pair() drops the
            # open time rather than ever displaying one before the close it pairs with.
            threshold = comfort_cool + ECONOMIZER_TEMP_DELTA
            _hot_plan = self.host.window_advice.plan
            _close_dt = _hot_plan.get("nat_vent_cutoff") if _hot_plan else None
            _close_time, _evening_open_time = resolve_window_pair(
                _close_dt,
                c.window_opportunity_morning_end,
                _hot_plan.get("evening_open_time") if _hot_plan else None,
                c.window_opportunity_evening_start,
            )
            # Issue #878-followup: the ODE crossing scan is forward-only from "now", so
            # when the close condition is already true at compute time, nat_vent_cutoff
            # is just the nearest future grid point — not a real deadline. `now <
            # _close_time` would still read True for the next ~30 min and tell the
            # occupant windows are fine to keep open, when outdoor actually rose past
            # indoor hours earlier (the real, unrecoverable morning crossing). Treat an
            # already-reached cutoff as already past, regardless of the literal comparison.
            _already = _close_dt is not None and bool(_hot_plan and _hot_plan.get("nat_vent_cutoff_already_reached"))
            if (
                not timeline_mode
                and c.window_opportunity_morning
                and _close_time is not None
                and now < _close_time
                and not _already
            ):
                return _decide(
                    "hot_open_until",
                    i18n.Msg("status.next_action.hot_open_until", threshold=_tmp(threshold), t=clock_time(_close_time)),
                )
            elif (
                not timeline_mode
                and c.window_opportunity_evening
                and _evening_open_time is not None
                and now >= _evening_open_time
            ):
                return _decide(
                    "hot_open_from",
                    i18n.Msg("status.next_action.hot_open_from", t=clock_time(_evening_open_time)),
                )
            if ae is not None and (ae.natural_vent.active or ae.window_cooling.session_active):
                return _decide("nothing_to_do", "-")
            return _decide("keep_windows_blinds_closed", i18n.Msg("status.next_action.keep_windows_blinds_closed"))
        elif c.day_type == DAY_TYPE_COLD:
            if windows_physically_open:
                if not self.host.zone_service().heat:
                    # Issue #1544 (mirror): no heater here (cool-only, a heat lockout, the season): keep the warmth in.
                    return _decide("close_up_keep_warmth", i18n.Msg("status.next_action.close_up_keep_warmth"))
                return _decide("close_doors_heater", i18n.Msg("status.next_action.close_doors_heater"))
            return _decide("keep_doors_closed", i18n.Msg("status.next_action.keep_doors_closed"))

        # WARM/MILD/COOL fallback: symmetric cooling-direction and heating-direction
        # checks, both gated on the one live direction rule above (Issues #428, #1211, #1276).
        cooling_needed = indoor_temp is not None and indoor_temp > _armed_cool
        heating_needed = indoor_temp is not None and indoor_temp < _armed_heat

        if cooling_needed:
            indoor_f = cast(float, indoor_temp)  # cooling_needed implies a reading
            if ae is not None and (ae.natural_vent.active or ae.window_cooling.session_active):
                return _decide("nothing_to_do", "-")
            if windows_physically_open:
                if outdoor_temp is not None and not direction_ok:
                    return _decide(
                        "close_windows_not_helping",
                        _close_windows_msg(outdoor_temp, indoor_f),
                        outdoor=outdoor_temp,
                        indoor=indoor_f,
                    )
                if outdoor_temp is not None:
                    return _decide("windows_helping", _windows_helping_msg(outdoor_temp, indoor_f))
                return _decide("windows_open_all_set", i18n.Msg("status.next_action.windows_open_all_set"))
            if outdoor_temp is None:
                return _decide(
                    "indoor_no_outdoor",
                    i18n.Msg("status.next_action.indoor_no_outdoor", indoor=_tmp(indoor_f)),
                    indoor=indoor_f,
                )
            if direction_ok and timeline_mode:
                # Issue #1230 R3b (owner redesign 2026-11-06): air that would help right now, but the plan holds no
                # window period. Say what the occupant can do AND that it is unplanned, never an invitation phrased as
                # plan advice ("Open windows ..." is reserved for a window step the timeline holds; the plan and the
                # briefing still say no window period today). What the AC does next is the Status and Next Automation
                # cards' job.
                return _decide(
                    "opening_would_help",
                    i18n.Msg(
                        "status.next_action.opening_would_help", outdoor=_tmp(outdoor_temp), indoor=_tmp(indoor_f)
                    ),
                    outdoor=outdoor_temp,
                    indoor=indoor_f,
                )
            if direction_ok:
                return _decide(
                    "open_windows_cooler_fan",
                    i18n.Msg(
                        "status.next_action.open_windows_cooler_fan",
                        fan="yes" if fan_enabled else "no",
                        outdoor=_tmp(outdoor_temp),
                        indoor=_tmp(indoor_f),
                    ),
                    outdoor=outdoor_temp,
                    indoor=indoor_f,
                )
            return _decide(
                "outdoor_not_cooler",
                i18n.Msg("status.next_action.outdoor_not_cooler", outdoor=_tmp(outdoor_temp), indoor=_tmp(indoor_f)),
                outdoor=outdoor_temp,
                indoor=indoor_f,
            )

        if heating_needed:
            indoor_f = cast(float, indoor_temp)  # heating_needed implies a reading
            if windows_physically_open:
                if not self.host.zone_service().heat:
                    # Issue #1544 (mirror): there is no heater to enable; closing up keeps what warmth the house has.
                    return _decide("close_up_keep_warmth", i18n.Msg("status.next_action.close_up_keep_warmth"))
                return _decide("close_windows_heater", i18n.Msg("status.next_action.close_windows_heater"))
            if outdoor_temp is not None and direction_ok and not timeline_mode:
                return _decide(
                    "open_briefly_warmer",
                    i18n.Msg(
                        "status.next_action.open_briefly_warmer", outdoor=_tmp(outdoor_temp), indoor=_tmp(indoor_f)
                    ),
                    outdoor=outdoor_temp,
                    indoor=indoor_f,
                )
            return _decide(
                "keep_closed_hold_heat_indoor",
                i18n.Msg("status.next_action.keep_closed_hold_heat_indoor", indoor=_tmp(indoor_f)),
                indoor=indoor_f,
            )

        return _decide("comfortable", i18n.Msg("status.next_action.comfortable"))

    def _away_exception_action(self) -> tuple[str, i18n.Msg] | None:
        """ "For you" while nobody is home and the house is not on its Away or Vacation temperatures, else None: every
        thermostat completely off (Issue #1985: it is not "holding steady"), or an arrival being prepared (#1981)."""
        if self.host.occupancy_mode not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            return None
        off = self.host.away_off.status_line()
        if (
            off is not None
            and off.msg is not None
            and off.code in ("away_full_off", "away_restart_off", "away_restart_on")
        ):
            return off.code, i18n.Msg("status.next_action.tou_hold", hold=off.msg)
        if off is not None and off.msg is not None and off.code == "away_full_off_outage":
            return off.code, off.msg  # not "nothing needs you": a thermostat stopped responding
        ready = self.host.arrival.status_params()
        if ready is None:
            return None
        return "arrival", i18n.Msg("status.next_action.tou_hold", hold=i18n.Msg(_AUTO_STATUS_KEYS["arrival"], **ready))

    # ---- what Climate Advisor does next ----

    def next_automation_action(self, c: DayClassification | None) -> tuple[CodedText, CodedText]:
        """Compute the next scheduled automation action and its time.

        Returns:
            Tuple of (action_description, execution_time_str), each a ``CodedText`` (English text, ``code``, ``msg``).
        """
        # Bug 1 (Issue #321): Surface coalescing as the next imminent action
        if self.host.settling and self.host.settling_until:
            # Format as a local-time label like the other branches below; the field's
            # contract is a display-ready label, never a raw ISO timestamp (Issue #324).
            coalesce_dt = dt_util.parse_datetime(self.host.settling_until)
            time_text = _clock_text(coalesce_dt) if coalesce_dt else CodedText("none", None, text="")
            return (CodedText("startup_coalescing", i18n.Msg("status.next_automation.startup_coalescing")), time_text)

        if not c:
            return (
                CodedText("waiting_classification", i18n.Msg("status.next_automation.waiting_classification")),
                CodedText("none", None, text=""),
            )

        now = dt_util.now()
        today = now.date()

        # Issue #527: this function used to short-circuit here whenever automation was
        # paused by an open door/window, in a debounce window, or in a grace period,
        # returning mechanism text ("Waiting — HVAC paused...", "Grace period active...")
        # instead of the real next plan step. That duplicated what the Status card
        # already says (automation_status()) and hid the actual answer to "what
        # will the automation do next" — which is unaffected by those mechanism states;
        # it's simply deferred until they clear. Always fall through to the real
        # schedule-candidate list below. See docs/08-COMPUTATION-REFERENCE.md §9d and
        # CLAUDE.md's card-ontology table.
        ae = self.host.engine
        _LOGGER.info(
            "Next-automation evaluation: day_type=%s hvac_mode=%s paused_by_door=%s grace_active=%s"
            " debounce_pending=%s startup_coalesce_active=%s",
            c.day_type,
            c.hvac_mode,
            ae.is_paused_by_door,
            ae._grace_active,
            bool(self.host.door_window_delays),
            self.host.settling,
        )

        # Issue #1230 R3b: the operation timeline holds every automation-executed step (wake/bedtime band, briefing,
        # pre-cool / TOU, ceiling-guard AC start, the nat-vent start prediction). The card is its earliest one still
        # ahead; the label wording and the ontology guard live in timeline_surfaces. No timeline (a partially built
        # coordinator, before the first classification): the previous computation below stays as the degraded path.
        # Issue #1404: while a time-of-use bank owns the thermostat, the next thing CA does is end it at the high-cost
        # period's start and go back to the schedule band (current_hold(), the same answer as Status). Not a timeline
        # step (the plan's step list is unchanged); a card candidate like the timeline's own.
        _bank_cand: list[tuple[datetime, i18n.Msg | str]] = []
        _bank_hold = self.host.current_hold(now)
        if _bank_hold is not None and _bank_hold.bank is not None and _bank_hold.bank.ends > now:
            _bank_cand.append(
                (
                    _bank_hold.bank.ends,
                    # the message itself (not its English text), so the card renders in the viewer's language
                    tou_bank_end_label(
                        hold_after_msg(_bank_hold, self.host.config.get("temp_unit", "fahrenheit")) or ""
                    ),
                )
            )

        # Issue #1983: the thermostat in use stopped responding; under Right away the other one takes over when the
        # wait ends (a real step Climate Advisor takes; the deadline is the wait's own timer, not a literal time).
        _takeover = self.host.sources.takeover_at(now)
        if _takeover is not None:
            _bank_cand.append(
                (_takeover[0], i18n.Msg("status.next_automation.heat_source_takeover", other=_takeover[1]))
            )

        # Issue #2119: everyone left; the Away temperatures (or Off) start when the delay after leaving is over.
        _leaving = self.host.away_off.coming()
        if _leaving is not None:
            _bank_cand.append(_leaving)

        _tl = self.host.plan()
        if _tl is not None:
            timeline_candidates: list[tuple[datetime, i18n.Msg | str]] = list(_bank_cand)
            _unit_na = self.host.config.get("temp_unit", "fahrenheit")
            for _step_dt, _step_label, _step in next_automation_candidates(_tl, now, _unit_na):
                timeline_candidates.append((_step_dt, _step_label))
            timeline_candidates.sort(key=lambda e: e[0])
            if not timeline_candidates:
                _LOGGER.info("Next-automation: No more actions today")
                return (
                    CodedText("no_more_actions", i18n.Msg("status.next_automation.no_more_actions")),
                    CodedText("none", None, text=""),
                )
            _next_dt, _next_desc = timeline_candidates[0]
            _next_time = _clock_text(_next_dt)
            _LOGGER.info("Next-automation (timeline): %s at %s", _label_text(_next_desc), _next_time)
            return (_label_text(_next_desc), _next_time)

        # Issue #1544 (degraded path): name only the families the zone serves -- the day mode as the zone runs it,
        # no pre-cool or "AC holds the ceiling" without cooling (the timeline path above is masked the same way).
        _svc = self.host.zone_service()
        if not _svc.full:
            c = _with_hvac_mode(c, _svc.shown_mode(c.hvac_mode) or c.hvac_mode)

        # Build list of upcoming scheduled events as (datetime, description).
        # Using full datetimes (not time objects) so cross-midnight events like
        # pre-cool (e.g. 2:30 AM tomorrow) compare correctly against now.
        wake_time = schedule_time(self.host.config, CONF_WAKE_TIME, "06:30:00")
        sleep_time = schedule_time(self.host.config, CONF_SLEEP_TIME, "22:30:00")
        briefing_time = self.host.config.get("briefing_time", "06:00:00")

        def _parse_time(t: str) -> time:
            parts = t.split(":")
            return time(int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 0)

        def _to_dt(t: time) -> datetime:
            return datetime.combine(today, t, tzinfo=now.tzinfo)

        candidates: list[tuple[datetime, i18n.Msg | str]] = list(_bank_cand)

        bt_dt = _to_dt(_parse_time(briefing_time))
        if bt_dt > now:
            candidates.append((bt_dt, i18n.Msg("status.next_automation.send_briefing")))

        dated = sleep_plan(self.host.config) is not None  # Issue #2008: the coming times may be on another day
        wt_dt = _to_dt(_parse_time(wake_time))
        if dated:
            wt_dt = next_schedule_event(self.host.config, CONF_WAKE_TIME, now) or now
        if wt_dt > now:
            if c.hvac_mode in ("heat", "cool"):
                candidates.append((wt_dt, i18n.Msg("status.next_automation.wake_restore", mode=c.hvac_mode)))
            else:
                candidates.append((wt_dt, i18n.Msg("status.next_automation.wake_check")))

        st_dt = _to_dt(_parse_time(sleep_time))
        if dated:
            st_dt = next_schedule_event(self.host.config, CONF_SLEEP_TIME, now) or now
        if st_dt > now:
            unit = self.host.config.get("temp_unit", "fahrenheit")
            if c.hvac_mode in ("heat", "cool"):
                # Use the raw configured sleep temp — matches what handle_bedtime() actually
                # sends to the thermostat via select_comfort_band(in_sleep_window=True).
                # The warming-trend modifier surfaces separately as the Pre-cool candidate below.
                from .const import CONF_SLEEP_COOL, CONF_SLEEP_HEAT, DEFAULT_SLEEP_COOL, DEFAULT_SLEEP_HEAT

                bedtime_target = float(
                    self.host.config.get(CONF_SLEEP_HEAT, DEFAULT_SLEEP_HEAT)
                    if c.hvac_mode == "heat"
                    else self.host.config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL)
                )
                mode_label = "heat" if c.hvac_mode == "heat" else "cool"
                candidates.append(
                    (
                        st_dt,
                        i18n.Msg(
                            "status.next_automation.bedtime_setback",
                            mode=mode_label,
                            target=i18n.Temp(bedtime_target, unit),
                        ),
                    )
                )
            else:
                candidates.append((st_dt, i18n.Msg("status.next_automation.bedtime_check")))

        # Pre-cool is scheduled for early tomorrow morning — its trigger_dt crosses
        # midnight, so only full-datetime comparison handles it correctly.
        if (
            _svc.cool
            and self.host.pre_cool_at
            and self.host.pre_cool_at > now
            and self.host.pre_cool_target is not None
        ):
            unit = self.host.config.get("temp_unit", "fahrenheit")
            pc_desc = i18n.Msg(
                "status.next_automation.pre_cool_ceiling", target=i18n.Temp(self.host.pre_cool_target, unit)
            )
            candidates.append((self.host.pre_cool_at, pc_desc))

        # Issue #528: predictions.last_predicted_indoor is always set in __init__() in
        # production, but several test files build a coordinator via object.__new__()
        # without running __init__() — getattr() keeps those minimal stubs working
        # rather than requiring every one of them to know about this new attribute.
        # Only needed by the nat-vent-start-prediction block below now (Issue #817
        # moved the WARM/MILD-day events block off this and onto self.host.window_advice.plan).
        _predicted_indoor = self.host.predicted_indoor()

        # WARM/MILD-day forecast-derived events (Issue #528) — the same nat_vent_plan
        # already computed for the briefing. Issue #817: this used to independently
        # re-derive its own copy via a second compute_nat_vent_plan() call with its own
        # locally-rebuilt inputs — now reads the coordinator's single per-cycle
        # self.host.window_advice.plan (window_advice.compute_plan()) instead, so this card
        # can never disagree with the briefing or TLDR table about the same numbers.
        # Issue #849: nat_vent_cutoff and recovery_time candidates were removed — both
        # told the occupant to close/reopen windows, an action CA cannot execute (no
        # window actuator). ceiling_breach_time is the only automation-executed action
        # in this plan (the AC actually turns on) and is kept.
        _warm_events = self.host.window_advice.plan
        if (
            _svc.cool
            and c.windows_recommended
            and _warm_events
            and _warm_events["ceiling_breach_time"]
            and _warm_events["ceiling_breach_time"] > now
        ):
            candidates.append(
                (_warm_events["ceiling_breach_time"], i18n.Msg("status.next_automation.ac_holds_ceiling"))
            )

        # Nat-vent/WHF start prediction (Issue #528). Uses the real activation gate
        # (decide_nat_vent_gate(), the same pure function automation.py's
        # natural_vent.check_natural_vent_conditions() calls) — not target_band.nat_vent_cycling_band(),
        # which describes the fan's cycling band once ALREADY active, a different
        # threshold entirely (see docs/08-COMPUTATION-REFERENCE.md's #528 note).
        # Gated on a door/window already being open, mirroring
        # natural_vent.check_natural_vent_conditions()'s own precondition — nat-vent cannot start
        # with everything closed, so this never promises a time that depends on the
        # occupant opening a window first.
        #
        # Issue #1095: an active grace period blocks that engine precondition's idle-open
        # re-entry (Issue #620), so the scan starts at the grace END time rather than now —
        # the card defers the prediction instead of announcing a start the engine will not
        # honour (it used to keep rolling forward each cycle). Per the Status Card Ontology
        # mechanism state is "deferred, not different"; the grace itself is on the Status
        # card. If the end time is unknowable the candidate is withheld. `is True`: tests stub
        # the engine as a bare MagicMock whose unset attributes are truthy.
        # Issue #1876: _idle_on = fan_starts_at
        _nat_vent_dt, _idle_on = self.host.window_advice.predict_nat_vent_start(now, c)
        if _nat_vent_dt:
            candidates.append(
                (
                    _nat_vent_dt,
                    i18n.Msg("status.next_automation.natural_ventilation")
                    if _idle_on is None
                    else i18n.Msg(
                        "status.next_automation.natural_ventilation_idle",
                        temp=i18n.Temp(float(_idle_on), self.host.config.get("temp_unit", "fahrenheit")),
                    ),
                )
            )

        # Phase 3e (Issue #786 follow-up): TOU pre-conditioning start. Per CLAUDE.md's
        # Status Card Ontology, "Next Automation" answers "what will the automation do
        # next" — TOU pre-conditioning is exactly that shape and was previously entirely
        # absent here (confirmed zero references). Guarded the same way the existing
        # pre-cool-ceiling candidate is (precondition_start is not None and
        # precondition_start > now) — this alone correctly excludes the case where
        # pre-conditioning has already started (once phase == PRECONDITIONING,
        # precondition_start <= now by the resolver's own definition), so no separate
        # phase check is needed. Pure consumer of Phase 2's already-cached
        # self.host.tou.phase — zero new resolution logic, same DRY shape as the
        # Status-card wiring above.
        _tou_next = self.host.tou.phase
        if (
            _tou_next is not None
            and _svc.serves(getattr(_tou_next, "mode", None))
            and _tou_next.precondition_start is not None
            and _tou_next.precondition_start > now
            and _tou_next.target is not None
        ):
            _tou_unit = self.host.config.get("temp_unit", "fahrenheit")
            candidates.append(
                (
                    _tou_next.precondition_start,
                    i18n.Msg(
                        "status.next_automation.tou_precondition",
                        mode=_tou_next.mode,
                        target=i18n.Temp(_tou_next.target, _tou_unit),
                    ),
                )
            )

        if not candidates:
            _LOGGER.info("Next-automation: No more actions today")
            return (
                CodedText("no_more_actions", i18n.Msg("status.next_automation.no_more_actions")),
                CodedText("none", None, text=""),
            )

        candidates.sort(key=lambda e: e[0])
        next_dt, next_desc = candidates[0]
        time_text = _clock_text(next_dt)
        _LOGGER.info("Next-automation: %s at %s", _label_text(next_desc), time_text)
        return (_label_text(next_desc), time_text)

    # ---- the reasons on the Debug tab ----

    def last_action_reason_text(self, ae: Any) -> str | None:
        """``last_action_reason`` in the backend language (the English record when no message was kept, Issue #1341)."""
        msg = getattr(ae, "_last_action_reason_msg", None)
        if isinstance(msg, i18n.Msg):
            return i18n.render(msg, self.host.language)
        reason: str | None = ae._last_action_reason
        return reason

    @staticmethod
    def last_action_reason_wire(ae: Any) -> dict | None:
        msg = getattr(ae, "_last_action_reason_msg", None)
        return msg.to_wire() if isinstance(msg, i18n.Msg) else None

    def comfort_hold_text(self, ae: Any, now: datetime, unit: str) -> str | None:
        """The hold sentence in the backend language (the Debug state's ``comfort_family_hold``)."""
        msg = comfort_hold_msg(ae, now, unit)
        return i18n.render(msg, self.host.language) if msg is not None else None

    def comfort_hold_wire(self, ae: Any, now: datetime, unit: str) -> dict | None:
        msg = comfort_hold_msg(ae, now, unit)
        return msg.to_wire() if msg is not None else None

    # ---- the cards follow at once, between planning cycles ----

    def cycle_values(
        self,
        c: DayClassification | None,
        thermostat: _ThermostatNow,
        *,
        fan_status: str,
        suggestions: list[str],
        suggestion_msgs: list[i18n.Msg],
        compliance: dict[str, Any],
        invariant_violations: list[Any],
        hvac_control_issues: list[dict[str, Any]],
        entity_health_issues: list[Any],
        hvac_runtime_today: float,
        thermostat_fan_only_runtime_today: float,
        indoor_temp: float | None,
        sleep_sensor_active: bool,
        outdoor_temp: float | None,
    ) -> dict[str, Any]:
        """What the sensors, the dashboard and the assistant read (``coordinator.data``)."""
        next_auto = self.next_automation_action(c)
        fan_running = self.host.engine.fan_owner.active

        # Issue #998: always-populated "what is the house aiming for right now"
        # value — see target_band.effective_target_now()'s docstring for the 3-tier
        # priority (HVAC setpoint -> fan cycling target -> passive comfort-band
        # edge). fan_status is already computed above for the HVAC-off/
        # hvac_action contradiction check — reused here rather than recomputed.
        # The "source" tier ("hvac"/"whf"/"passive") is discarded here — it is
        # not exposed as a sensor (Issue #1001) and has no other consumer.
        _effective_target_temp, _ = self.host.effective_target(
            hvac_mode=thermostat.hvac_mode,
            target_temp=thermostat.target_temp_f,
            fan_status=fan_status,
        )

        result = {
            ATTR_DAY_TYPE: c.day_type if c else "unknown",
            ATTR_TREND: c.trend_direction if c else "unknown",
            ATTR_TREND_MAGNITUDE: c.trend_magnitude if c else 0,
            **self.host.briefing.sensor_data(),
            ATTR_NEXT_ACTION: self.next_action(
                c,
                indoor_temp=indoor_temp,
                outdoor_temp=outdoor_temp,
                windows_physically_open=self.host.any_sensor_open(),
                ae=self.host.engine,
            ),
            ATTR_AUTOMATION_STATUS: self.automation_status(),
            ATTR_LEARNING_SUGGESTIONS: suggestions,
            ATTR_LEARNING_SUGGESTION_MSGS: suggestion_msgs,
            ATTR_COMPLIANCE_SCORE: compliance.get("comfort_score", 1.0),
            ATTR_NEXT_AUTOMATION_ACTION: next_auto[0],
            ATTR_NEXT_AUTOMATION_TIME: next_auto[1],
            ATTR_OCCUPANCY_MODE: self.host.occupancy_mode,
            ATTR_LAST_ACTION_TIME: self.host.engine._last_action_time,
            ATTR_LAST_ACTION_REASON: self.host.engine._last_action_reason,
            ATTR_FAN_STATUS: self.host.fan.status(),
            ATTR_WHF_STATUS: self.host.fan.with_blind_note(self.host.fan.whf_status(), card="whf"),
            ATTR_HVAC_FAN_STATUS: self.host.fan.with_blind_note(self.host.fan.hvac_status(), card="hvac"),
            ATTR_FAN_RUNTIME: self.host.engine.fan_owner.get_fan_runtime_minutes(),
            ATTR_FAN_OVERRIDE_SINCE: self.host.engine.fan_owner.override_time,
            "blower_balance": self.host.blower_balance(),  # Issue #1587 step 4: the Fan Status attribute
            ATTR_FAN_RUNNING: fan_running,
            ATTR_HVAC_ACTION: thermostat.hvac_action,
            "invariant_violations": _invariant_rows(invariant_violations),
            "promise_summary": self.host.watch.summary(),  # Issue #1128 I8: Debug tab, null when none missed
            "hvac_control_issues": hvac_control_issues,
            "entity_health_issues": _entity_health_rows(entity_health_issues),
            "hvac_mode": thermostat.hvac_mode,
            "target_temp": thermostat.target_temp,
            "target_temp_low": thermostat.target_temp_low,
            "target_temp_high": thermostat.target_temp_high,
            ATTR_HVAC_RUNTIME_TODAY: hvac_runtime_today,
            ATTR_THERMOSTAT_FAN_ONLY_RUNTIME_TODAY: thermostat_fan_only_runtime_today,
            ATTR_CONTACT_STATUS: self.contact_status(),
            ATTR_AI_STATUS: self.host.ai_status(),
            ATTR_INDOOR_TEMP: indoor_temp,
            ATTR_EFFECTIVE_TARGET_TEMP: _effective_target_temp,
            "coast_adjusted": el.coast_adjusted_attr(self.host.coast_view()),  # Issue #1956: None unless acting
            "sleep_indoor_sensor_active": sleep_sensor_active,
            "thermostat_recalibration": self.host.recalibration.status(),
            "thermal_learning": self.host.learning_status(),  # Issue #1545
            ATTR_OUTDOOR_TEMP: outdoor_temp,
            ATTR_FORECAST_HIGH: c.today_high if c else None,
            ATTR_FORECAST_LOW: c.today_low if c else None,
            ATTR_FORECAST_HIGH_TOMORROW: c.tomorrow_high if c else None,
            ATTR_FORECAST_LOW_TOMORROW: c.tomorrow_low if c else None,
            "pre_cool_status": self.pre_cool_status(),
            # Issue #1699: the Status line while an outdoor lockout or the season setting takes a side away.
            "zone_lockout_status": self.zone_lockout(),
            **self.host.fan.command_fields(),  # Issue #361: WHF command-only mode status fields
        }
        return result

    def refresh_after_override(self) -> None:
        """Re-render the override/grace card fields of the zone's entities and notify the entities (Issue #1264).

        Display only: no automation cycle runs (the ``_apply_outdoor_temp`` pattern). The engine calls it once an
        override or grace ending made off the listener path is complete (a WHF safety stop from its settle timer,
        leaving home, bedtime), so the Status and Fan cards drop the ended grace at once instead of at the next
        unrelated refresh.
        """
        if not self.host.published or not self.host.engine:
            return
        self.host.show({ATTR_AUTOMATION_STATUS: self.automation_status()})
        self.host.show({ATTR_FAN_STATUS: self.host.fan.status()})
        self.host.show({ATTR_WHF_STATUS: self.host.fan.with_blind_note(self.host.fan.whf_status(), card="whf")})
        self.host.show({ATTR_HVAC_FAN_STATUS: self.host.fan.with_blind_note(self.host.fan.hvac_status(), card="hvac")})
        self.host.show({ATTR_FAN_OVERRIDE_SINCE: self.host.engine.fan_owner.override_time})
        self.host.update_entities()

    def refresh_plan_cards(self) -> None:
        """Re-render the Status, Next Action and Next Automation fields after a time-of-use bank opens or ends between
        cycles (the 5-minute bank check, the Away/Vacation period-start timer), Issue #1404.

        Display only (the ``refresh_after_override`` pattern): the thermostat was just told the bank target (or
        the band), so the cached cards say so now instead of at the next 30-minute cycle. The shown briefing follows at
        that cycle (its bank drift trigger, ``briefing.regenerate_if_stale``). Never raises.
        """
        if not self.host.published or not self.host.engine:
            return
        try:
            c = self.host.classification
            self.host.show({ATTR_AUTOMATION_STATUS: self.automation_status()})
            action = self.next_action(
                c,
                indoor_temp=self.host.indoor_temp(),
                outdoor_temp=self.host.shown_outdoor_temp(),
                windows_physically_open=self.host.any_sensor_open(),
                ae=self.host.engine,
            )
            self.host.show({ATTR_NEXT_ACTION: action})
            _action, _at = self.next_automation_action(c)
            self.host.show({ATTR_NEXT_AUTOMATION_ACTION: _action})
            self.host.show({ATTR_NEXT_AUTOMATION_TIME: _at})
        except Exception:  # noqa: BLE001 - a card refresh must never break the bank check
            _LOGGER.debug("time-of-use bank card refresh failed", exc_info=True)
            return
        self.host.update_entities()

    def refresh_after_occupancy(self) -> None:
        """Re-render what depends on who is home after the occupancy (or its "When away" choice) changed, Issue #1985.

        Display only (the ``refresh_plan_cards`` pattern): the thermostat was already told, and the day is not
        planned again. Without it Status, "For you" and the assistant kept the old line until the next 30-minute
        cycle ("completely off while nobody is home" after coming home). Never raises.
        """
        if not self.host.published or not self.host.engine:
            return
        try:
            ae = self.host.engine
            fan = self.host.fan.status()
            state = self.host.hass.states.get(self.host.controlled_thermostat())
            target, _ = self.host.effective_target(
                hvac_mode=state.state if state is not None else None,
                target_temp=read_state_temp_f(state, "temperature", self.host.config.get("temp_unit", "fahrenheit")),
                fan_status=fan,
            )
            self.host.show(
                {
                    ATTR_OCCUPANCY_MODE: self.host.occupancy_mode,
                    ATTR_LAST_ACTION_TIME: ae._last_action_time,
                    ATTR_LAST_ACTION_REASON: ae._last_action_reason,
                    ATTR_FAN_STATUS: fan,
                    ATTR_WHF_STATUS: self.host.fan.with_blind_note(self.host.fan.whf_status(), card="whf"),
                    ATTR_HVAC_FAN_STATUS: self.host.fan.with_blind_note(self.host.fan.hvac_status(), card="hvac"),
                    ATTR_EFFECTIVE_TARGET_TEMP: target,
                }
            )
        except Exception:  # noqa: BLE001 - a card refresh must never break an occupancy change
            _LOGGER.debug("occupancy card refresh failed", exc_info=True)
        self.refresh_plan_cards()
