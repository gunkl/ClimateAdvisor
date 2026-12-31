"""Heat or cool: which side of the comfort range the thermostat guards right now (Issues #1066, #1073, #821).

Occupant view: on a spring day the house may need heat at breakfast and cooling after lunch. This part chooses the side
from the room's temperature and what ran last, does not flip back and forth while the house settles, and checks again
on every temperature reading. It never sets a temperature: the engine writes the edge of the side chosen here.

The rules are in ``comfort_family_decision`` and ``comfort_family_fsm`` (pure). This part owns what they need to
remember: when each side last ran or was asked for, the side chosen last, and the log of the times it held off a change.
Spec: ``docs/comfort-edge-selection-spec.md``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .comfort_family_decision import COMFORT_MIN_ARMING_MARGIN_F, _native_family
from .comfort_family_fsm import (
    ComfortFamilyDwellState,
    ComfortFamilyEvent,
    ComfortFamilyEventKind,
    ComfortFamilyFsmInputs,
    ComfortFamilyState,
    ComfortFamilyTransition,
)
from .comfort_family_fsm import transition as _comfort_family_fsm_transition
from .const import (
    COMFORT_DEADBAND_COLD_MAX_F,
    COMFORT_DEADBAND_COLD_MIN_F,
    COMFORT_DEADBAND_COOL_MAX_F,
    COMFORT_DEADBAND_COOL_MIN_F,
    COMFORT_DEADBAND_HOT_MAX_F,
    COMFORT_DEADBAND_HOT_MIN_F,
    COMFORT_DEADBAND_MILD_MAX_F,
    COMFORT_DEADBAND_MILD_MIN_F,
    COMFORT_DEADBAND_WARM_MAX_F,
    COMFORT_DEADBAND_WARM_MIN_F,
    COMFORT_HOLD_LOG_CAP,
    COMFORT_MODE_SWITCH_MIN_INTERVAL_S,
    COMFORT_REACTIVE_RETRY_S,
    COMFORT_RECENT_COMMAND_WINDOW_S,
    CONF_COMFORT_DEADBAND_COLD_F,
    CONF_COMFORT_DEADBAND_COOL_F,
    CONF_COMFORT_DEADBAND_HOT_F,
    CONF_COMFORT_DEADBAND_MILD_F,
    CONF_COMFORT_DEADBAND_WARM_F,
    CONF_COMFORT_FAMILY_RECENCY_WINDOW_MIN,
    CONF_COMFORT_MODE_SWITCH_MIN_INTERVAL_S,
    DAY_TYPE_COLD,
    DAY_TYPE_COOL,
    DAY_TYPE_HOT,
    DAY_TYPE_MILD,
    DAY_TYPE_WARM,
    DEFAULT_COMFORT_DEADBAND_COLD_F,
    DEFAULT_COMFORT_DEADBAND_COOL_F,
    DEFAULT_COMFORT_DEADBAND_HOT_F,
    DEFAULT_COMFORT_DEADBAND_MILD_F,
    DEFAULT_COMFORT_DEADBAND_WARM_F,
    DEFAULT_COMFORT_FAMILY_RECENCY_WINDOW_MIN,
    OCCUPANCY_AWAY,
    OCCUPANCY_VACATION,
    OUTDOOR_SENSOR_STALE_HOURS,
)
from .engine_part import EngineHost, EnginePart
from .hvac_command_result import HvacCommandResult
from .record_text import _R
from .time_utils import instant_after, seconds_since

if TYPE_CHECKING:
    from .automation import AutomationEngine, ThermostatCapabilities
    from .classifier import DayClassification
    from .comfort_band import ComfortBand
    from .engine_inputs import EngineFacts

_LOGGER = logging.getLogger(__name__)

# Issue #1371: "pre_cool" is deliberate too -- the spec (comfort-edge-selection-spec section 2) has always said a
# pre-cool counts as "cool ran" (R3), but its writes were labelled "selector" and the guard never saw them.
_DELIBERATE_MODE_REASONS: frozenset[str] = frozenset({"user", "tou", "ode_guard", "pre_cool"})
# Issues #1416/#1417: the side(s) a deliberate command of each reason stands for, for the "ran" record a deliberate
# write leaves even when it does not change the mode (``_note_deliberate_command``). Pre-cool and the ceiling guard
# are cool commands: a heat write the selector makes inside a pre-cool pass is not the pre-cool. A TOU bank stands
# for whichever side it banked. ``user`` is absent on purpose: an occupant's MODE change is in the ring buffer
# already, and a setpoint-only change says nothing about a side having run (raising the cool setpoint asks for LESS
# cooling), so it counts only when the equipment is seen running
# (test_setpoint_only_override_without_equipment_run_does_not_hold).
_DELIBERATE_COMMAND_SIDES: dict[str, frozenset[str]] = {
    "tou": frozenset({"heat", "cool"}),
    "pre_cool": frozenset({"cool"}),
    "ode_guard": frozenset({"cool"}),
}
# Issue #1073: a settling-guard hold that re-enters within this many seconds of the previous episode's end
# (same candidate) reopens that episode rather than starting a new one.
_COMFORT_HOLD_MERGE_S = 600.0


def _sanitize_comfort_hold(item: Any) -> dict[str, Any] | None:
    """Return a type-validated copy of one persisted hold episode, or None if unusable (Issue #1073)."""
    if not isinstance(item, dict):
        return None

    def _iso(val: Any) -> str | None:
        if not isinstance(val, str):
            return None
        try:
            datetime.fromisoformat(val)
        except ValueError:
            return None
        return val

    start = _iso(item.get("start_ts"))
    if start is None:
        return None
    end_raw = item.get("end_ts")
    end = _iso(end_raw)
    if end_raw is not None and end is None:
        return None
    family = item.get("candidate_family")
    if family not in ("heating", "cooling"):
        return None
    end_reason = item.get("end_reason") if item.get("end_reason") in ("recovered", "switched", "lapsed") else None
    conf = item.get("model_confidence") if item.get("model_confidence") in ("none", "low", "medium", "high") else None
    # Issue #1077: absent (rows persisted before zone was recorded) or unrecognised -> None ("unknown").
    zone = item.get("zone") if item.get("zone") in ("breach", "margin") else None

    def _num(val: Any) -> float | None:
        return None if isinstance(val, bool) or not isinstance(val, int | float) else float(val)

    return {
        "start_ts": start,
        "end_ts": end,
        "end_reason": end_reason if end is not None else None,
        "candidate_family": family,
        "zone": zone,
        "max_depth_f": _num(item.get("max_depth_f")),
        "tolerance_f": _num(item.get("tolerance_f")),
        "model_confidence": conf,
    }


class HeatOrCoolHost(EngineHost):
    """What the choice between heating and cooling asks of the engine."""

    # -- the zone now ----------------------------------------------------------------------------------------------

    @property
    def climate_entity(self) -> str:
        return self._engine.climate_entity

    @property
    def classification(self) -> DayClassification | None:
        return self._engine._current_classification

    @property
    def occupancy_mode(self) -> str:
        return self._engine._occupancy_mode

    def indoor_temp_f(self) -> float | None:
        return self._engine._get_indoor_temp_f()

    @property
    def last_outdoor_temp(self) -> float | None:
        return getattr(self._engine, "_last_outdoor_temp", None)

    @property
    def last_outdoor_temp_at(self) -> datetime | None:
        """When that reading arrived; None when it was set directly."""
        return getattr(self._engine, "_last_outdoor_temp_at", None)

    def thermal_model(self) -> Mapping[str, Any]:
        return self._engine.inputs.thermal_model()

    # -- the comfort range and the thermostat ----------------------------------------------------------------------

    def resolved_comfort_band(self, classification: DayClassification) -> ComfortBand:
        return self._engine._resolved_comfort_band(classification)

    @property
    def last_comfort_band(self) -> ComfortBand | None:
        """The range the thermostat was last armed with; None before the first."""
        return self._engine._last_comfort_band

    def effective_capabilities(
        self, *, floor: float | None, ceiling: float | None, indoor: float | None, day_type: str | None, decide: bool
    ) -> ThermostatCapabilities:
        """What the zone can run now: the thermostat's modes without a side that is locked out."""
        return self._engine._effective_capabilities(
            floor=floor, ceiling=ceiling, indoor=indoor, day_type=day_type, decide=decide
        )

    def live_hvac_action(self) -> str | None:
        """What the zone's equipment is doing now ("heating", "cooling", ...), or None when it does not say."""
        return self._engine._live_hvac_action()

    @property
    def last_commanded_mode(self) -> str | None:
        return getattr(self._engine, "_last_commanded_hvac_mode", None)

    @property
    def last_commanded_time(self) -> datetime | None:
        return getattr(self._engine, "_last_commanded_hvac_time", None)

    @property
    def mode_changes(self) -> Iterable[Mapping[str, Any]]:
        """The log of the thermostat's mode changes, the occupant's own included."""
        return getattr(self._engine, "_comfort_mode_changes", ())

    async def classify_again(
        self, classification: DayClassification, *, predicted_indoor: list[dict] | None, indoor_temp: float
    ) -> None:
        """Run the classification pass again, with the ventilation period it was last given."""
        await self._engine.apply_classification(
            classification,
            predicted_indoor=predicted_indoor,
            indoor_temp=indoor_temp,
            nat_vent_cutoff=self._engine._nat_vent_cutoff,
            nat_vent_cutoff_already_reached=self._engine._nat_vent_cutoff_already_reached,
        )

    # -- who else holds the thermostat -----------------------------------------------------------------------------

    @property
    def fan_active(self) -> bool:
        return self._engine.fan_owner.active

    @property
    def natural_vent_active(self) -> bool:
        return self._engine._natural_vent_active

    def whf_owns_hvac(self) -> bool:
        return self._engine.fan_owner.owns_hvac()

    @property
    def paused_by_door(self) -> bool:
        return self._engine._paused_by_door

    def manual_change_protected(self) -> bool:
        return self._engine._manual_change_protected()

    def tou_precondition_active(self, now: datetime) -> bool:
        return self._engine._tou_precondition_active(now)

    @property
    def tou_precondition_mode(self) -> str | None:
        return getattr(self._engine, "_tou_precondition_mode", None)

    # -- Activity --------------------------------------------------------------------------------------------------

    @property
    def emit_event(self) -> Callable[..., None] | None:
        return getattr(self._engine, "_emit_event_callback", None)

    def recent_duplicate(self, key: str, signature: tuple[Any, ...], *, window_seconds: float) -> bool:
        return self._engine._recent_duplicate(key, signature, window_seconds=window_seconds)

    def decision_facts(self, facts: EngineFacts) -> AbstractContextManager[None]:
        return self._engine.decision_facts(facts)


class HeatOrCool(EnginePart):
    """Which side of the comfort range is guarded: chosen here, remembered here."""

    host: HeatOrCoolHost

    def __init__(self, engine: AutomationEngine) -> None:
        self.host = HeatOrCoolHost(engine)
        # Issue #835: last time the live hvac_action read was heating/cooling — used by
        # the hvac_fan_restrict_mode guard to avoid running the HVAC fan shortly after a
        # cooling cycle (humid climates) or, symmetrically, after a heating cycle.
        # Persisted across restart (see get_serializable_state()/restore_state()) since
        # forgetting a recent cycle on restart would defeat the guard's purpose.
        self._last_hvac_heating_active: str | None = None  # ISO timestamp
        self._last_hvac_cooling_active: str | None = None  # ISO timestamp
        # Issues #1416/#1417: the newest DELIBERATE command per side ("heat"/"cool" -> {"ts": ISO, "reason": ...}):
        # a TOU bank write, an overnight pre-cool write or a ceiling-guard cool write, each one the thermostat
        # accepted. It counts as "that side ran" for the settling guard
        # (_minutes_since_family_ran) even when the mode did not change. Persisted like the stamps above.
        self._deliberate_commands: dict[str, dict[str, str]] = {}
        # Issue #843: same continuously-refreshed-while-active / frozen-once-inactive
        # pattern as the two fields above (Issue #835), extended to fan/nat-vent
        # activity — used by the comfort-family FSM's recency-gated deadband
        # (_minutes_since_heating_ended(), used by the ODE ceiling guard) to tell
        # "opposite family ran recently" from "nothing to protect against". WHF and
        # HVAC-fan-only both set self.host.fan_active, so a single field covers both per
        # Issue #843's design (only actual HVAC heating counts toward the heating
        # side — no fan equivalent, asymmetric by design).
        self._last_fan_active: str | None = None  # ISO timestamp
        self._last_natvent_active: str | None = None  # ISO timestamp
        # Issue #821 (comfort-floor defense): which HVAC "family" is currently active —
        # "heating" or "cooling" (AC actively cooling OR WHF/nat-vent active are both
        # members of the cooling family; only heat is the heating family). Armed
        # whenever CA commands heat, commands active cool, or nat-vent/WHF
        # activates/deactivates — see arm_comfort_family(). Not persisted across
        # restarts — a fresh process has no flapping history to guard against, same as
        # _nat_vent_outdoor_exit_time.
        self._comfort_mode_family: str | None = None
        self._comfort_mode_family_entry_time: datetime | None = None
        # Same-tick guard (folded in from Issue #699's own finding): so a family
        # switch that already committed earlier cannot be immediately reversed by a
        # second evaluation shortly after, even though elapsed wall-clock time alone
        # might read as ~0s in that case.
        #
        # Reset scope, precisely (do not assume "this tick" means literally one
        # coordinator cycle): only reset at the top of apply_classification() — the
        # resolver's own primary call graph — NOT at the top of every method that can
        # call arm_comfort_family() (nat-vent activate/deactivate, _exit_nat_vent(),
        # the away-ceiling exit branches, etc., several of which run outside
        # apply_classification() entirely, e.g. from check_natural_vent_conditions()
        # or handle_door_window_open()). A family change committed from one of those
        # other paths therefore latches this flag until the NEXT apply_classification()
        # call — up to ~30 minutes on the normal coordinator cadence — not "this tick"
        # in the narrow sense the name suggests. This errs safe (over-blocks a
        # same-cycle re-switch attempt rather than under-blocking one), so it was left
        # as-is rather than threaded through every arm_comfort_family() call site
        # during Issue #821's Verification pass — but treat "changed_this_tick" as
        # "changed since the last classification cycle" when reasoning about it, not
        # literally "this tick".
        self._comfort_mode_family_changed_this_tick: bool = False
        # Issue #827: the comfort-family FSM's own cross-call dwell/sustain-confirm
        # bookkeeping (comfort_family_fsm.ComfortFamilyDwellState) — a pure leaf/FSM
        # owns no mutable state itself, so the shell carries it across calls, same
        # convention as _nat_vent_exit_candidate_since above. Replaces the retired
        # _resolve_comfort_family_mode()'s heat-only _comfort_floor_fallback_since
        # field with the FSM's own richer (dwell_since + 3 sustain-confirm
        # candidates) bookkeeping shape. None on cold start — transition() defaults
        # to a fresh ComfortFamilyDwellState() in that case (not persisted across
        # restarts, matching every other FSM's documented convention).
        self._comfort_family_dwell_state: ComfortFamilyDwellState | None = None
        # Issue #1066: last margin the selector applied (a field of the mode-change log), last genuine
        # selector switch (Debug tab).
        self._last_selector_margin: float | None = None
        self._last_comfort_switch: dict[str, Any] | None = None
        # Issue #1073: the settling guard's current hold (None when not holding) and the signature
        # (candidate, current) it was last logged under, so INFO fires once per hold, not per reading.
        self._last_comfort_hold: dict[str, Any] | None = None
        self._comfort_hold_signature: tuple[str, str] | None = None
        # Issue #1073 (S7): capped, persisted log of settling-guard hold episodes (control_quality).
        # ``_comfort_hold_episode`` is the OPEN episode (also the last element of the list).
        self._comfort_holds: list[dict[str, Any]] = []
        self._comfort_hold_episode: dict[str, Any] | None = None
        # Issue #1066 (F2): last selector write attempt (wanted family, when) and last RESOLVED
        # family, for the reactive-retry rate limit and the once-per-realised-switch event.
        self._last_selector_write_attempt: tuple[str, datetime] | None = None
        self._last_resolved_family: str | None = None

    # -- what the engine and the rest of Climate Advisor read ------------------------------------------------------

    @property
    def last_hvac_heating_active(self) -> str | None:
        """When the thermostat was last seen heating (ISO), or None."""
        return self._last_hvac_heating_active

    @property
    def last_hvac_cooling_active(self) -> str | None:
        """When the thermostat was last seen cooling (ISO), or None."""
        return self._last_hvac_cooling_active

    @property
    def last_selector_margin(self) -> float | None:
        """The margin the last choice was made with, for the mode-change log."""
        return self._last_selector_margin

    @property
    def last_resolved_family(self) -> str | None:
        """The side chosen last ("heating" / "cooling"); None since something else changed the thermostat's mode."""
        return self._last_resolved_family

    @property
    def last_comfort_switch(self) -> dict[str, Any] | None:
        """The last change of side (Debug tab)."""
        return self._last_comfort_switch

    @property
    def last_comfort_hold(self) -> dict[str, Any] | None:
        """The change of side being held off now, or None (Debug tab)."""
        return self._last_comfort_hold

    @property
    def comfort_mode_family(self) -> str | None:
        """The side recorded last, by the choice here or by ventilation ("heating" / "cooling")."""
        return self._comfort_mode_family

    def decision_facts(self, facts: EngineFacts) -> AbstractContextManager[None]:
        """The coordinator's facts for a call into this part (``engine_inputs.decide``, Issue #1443)."""
        return self.host.decision_facts(facts)

    # -- what the engine tells this part ---------------------------------------------------------------------------

    def new_classification_pass(self) -> None:
        """A classification pass starts: a change of side counts as this pass's from here on."""
        self._comfort_mode_family_changed_this_tick = False

    def forget_resolved_family(self) -> None:
        """Something other than this choice changed the thermostat's mode: the side chosen last no longer stands."""
        self._last_resolved_family = None

    def note_equipment_ran(self, direction: str, stamp: datetime) -> None:
        """The thermostat reported heating/cooling at ``stamp`` (event grain, #1073 S4): the persisted last-ran."""
        iso = stamp.isoformat()
        if direction == "heat":
            self._last_hvac_heating_active = iso
        else:
            self._last_hvac_cooling_active = iso

    def note_cycle_activity(self, hvac_action: Any, now: datetime) -> None:
        """The 30-min cycle's hvac_action read (#835) plus this engine's own fan/nat-vent flags (#843) at ``now``."""
        iso = now.isoformat()
        _hvac_action_lower = str(hvac_action).lower()
        if _hvac_action_lower == "heating":
            self._last_hvac_heating_active = iso
        elif _hvac_action_lower == "cooling":
            self._last_hvac_cooling_active = iso
        if self.host.fan_active:
            self._last_fan_active = iso
        if self.host.natural_vent_active:
            self._last_natvent_active = iso

    def arm_comfort_family(self, family: str, now: datetime, *, only_if_changed: bool = False) -> None:
        """Issue #821 (Design §4), narrowed by Issue #827: record that ``family``
        ("heating" or "cooling") is the currently-active HVAC family.

        As of Issue #827, the min-dwell anti-flap lockout that used to read
        ``_comfort_mode_family_entry_time``/``_comfort_mode_family_changed_this_tick``
        (``_family_switch_locked_out()``) has moved INTO the comfort-family FSM's own
        ``transition()`` — see ``resolve_comfort_family_via_fsm()``. Nothing reads
        those two bookkeeping fields for a lockout decision anymore. This method is
        now purely a **compatibility writer**: it keeps ``self._comfort_mode_family``
        (and the two legacy timing fields, for any code/tests that still read them)
        in sync for two kinds of caller:
          1. The FSM wiring itself (``resolve_comfort_family_via_fsm()``), on every
             non-locked-out transition — so ``tools/sim_harness/outcomes.py``'s
             ``"comfort_family"`` assertion type keeps reading a live, correct value
             with zero changes to that harness (Design §2 preserved contract).
          2. The 7 out-of-scope callers (nat-vent/WHF activation, ``_exit_nat_vent()``
             and its bypass branches, the away-ceiling exit branches) — independently
             migrated, working parts of the completed strangler-fig epic; untouched
             by this issue.

        ``only_if_changed=True``: skip the ``_comfort_mode_family_entry_time`` reset
        when ``family`` already matches the recorded family and an entry time is
        already set — avoids continuously bumping the (now informational-only) entry
        timestamp on every reassertion cycle. Kept for behavioral continuity with the
        pre-#827 call sites that used it (``_apply_comfort_band()``,
        ``_set_temperature_for_mode()``, both now reached via the FSM wiring).

        Sets the same-tick guard only when the family label genuinely changes (a real
        switch) — see the ``_comfort_mode_family_changed_this_tick`` field's own
        ``__init__`` comment for the full scope note on what "same-tick" means here.
        """
        # getattr-defensive: some unit tests build a partial AutomationEngine via
        # object.__new__() (bypassing __init__) to exercise a single method in
        # isolation — a long-established pattern in this codebase (see CLAUDE.md's
        # "Coordinator methods" testing note). This mirrors coordinator.py's own
        # tolerant getattr reads, for the same reason.
        _prior_family = getattr(self, "_comfort_mode_family", None)
        _prior_entry = getattr(self, "_comfort_mode_family_entry_time", None)
        if only_if_changed and _prior_family == family and _prior_entry is not None:
            return
        if _prior_family is not None and _prior_family != family:
            self._comfort_mode_family_changed_this_tick = True
        self._comfort_mode_family = family
        self._comfort_mode_family_entry_time = now

    # Issue #827: day_type -> (CONF_* key, default, clamp-min, clamp-max) for the
    # comfort-family FSM's against-grain deadband. "Mild" also covers an
    # "off"-classified day (day_type is never literally "off" — see const.py's
    # comment on DAY_TYPE_* — an off day still carries a mild/other day_type), per
    # Design §1's table: "An off-classified day now gets real defense (was zero
    # before) at a conservative tier rather than none."
    _COMFORT_DEADBAND_CONF_BY_DAY_TYPE: dict[str, tuple[str, float, float, float]] = {
        DAY_TYPE_HOT: (
            CONF_COMFORT_DEADBAND_HOT_F,
            DEFAULT_COMFORT_DEADBAND_HOT_F,
            COMFORT_DEADBAND_HOT_MIN_F,
            COMFORT_DEADBAND_HOT_MAX_F,
        ),
        DAY_TYPE_WARM: (
            CONF_COMFORT_DEADBAND_WARM_F,
            DEFAULT_COMFORT_DEADBAND_WARM_F,
            COMFORT_DEADBAND_WARM_MIN_F,
            COMFORT_DEADBAND_WARM_MAX_F,
        ),
        DAY_TYPE_MILD: (
            CONF_COMFORT_DEADBAND_MILD_F,
            DEFAULT_COMFORT_DEADBAND_MILD_F,
            COMFORT_DEADBAND_MILD_MIN_F,
            COMFORT_DEADBAND_MILD_MAX_F,
        ),
        DAY_TYPE_COOL: (
            CONF_COMFORT_DEADBAND_COOL_F,
            DEFAULT_COMFORT_DEADBAND_COOL_F,
            COMFORT_DEADBAND_COOL_MIN_F,
            COMFORT_DEADBAND_COOL_MAX_F,
        ),
        DAY_TYPE_COLD: (
            CONF_COMFORT_DEADBAND_COLD_F,
            DEFAULT_COMFORT_DEADBAND_COLD_F,
            COMFORT_DEADBAND_COLD_MIN_F,
            COMFORT_DEADBAND_COLD_MAX_F,
        ),
    }

    def comfort_deadband_for_day_type(self, day_type: str | None) -> float:
        """Resolve the configured (and clamped) settling tolerance for ``day_type``
        (Issue #1073; the ``comfort_deadband_{hot,warm,mild,cool,cold}_f`` settings).

        Meaning: how far past a comfort edge the house may go, right after the opposite
        mode ran, before the opposite mode is switched on; the day's natural side is never
        delayed (the guard, not this helper, applies that exemption). Defaults to the
        mild/off tier when ``day_type`` is unknown (no classification yet). Also read by
        the comfort-stall detector (``comfort_stall_decision.stall_margins``) as the extra
        distance past the edge before an against-grain stall is declared.
        It is NOT the arming margin: that is the fixed ``COMFORT_MIN_ARMING_MARGIN_F``."""
        # No day type (no classification yet) falls back to the mild tier, as does an unknown one.
        conf_key, default, lo, hi = self._COMFORT_DEADBAND_CONF_BY_DAY_TYPE.get(
            day_type if day_type is not None else DAY_TYPE_MILD, self._COMFORT_DEADBAND_CONF_BY_DAY_TYPE[DAY_TYPE_MILD]
        )
        raw = float(self.host.config.get(conf_key, default))
        return max(lo, min(hi, raw))

    @staticmethod
    def _minutes_since_iso(ts_iso: str | None, *, now: datetime) -> float | None:
        """Issue #843: minutes elapsed since an ISO-formatted timestamp, or
        ``None`` if never recorded / unparseable. Shared conversion for the
        comfort-family FSM's recency-gated deadband — mirrors the tz-normalization
        already used by ``_hvac_fan_restriction_block_reason()``'s local
        ``_recent()`` closure (Issue #835)."""
        if not ts_iso:
            return None
        try:
            ts = datetime.fromisoformat(ts_iso)
        except ValueError, TypeError:
            return None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return (now - ts).total_seconds() / 60.0

    def _minutes_since_heating_ended(self, *, now: datetime) -> float | None:
        """Issue #843: minutes since HVAC-heat activity was last seen active.
        No fan/nat-vent equivalent counts toward heating — asymmetric by
        design (see comfort_family_decision.py's field docs). Issue #1073 (S4): thin
        delegate to the one "last ran" reader, ``minutes_since_equipment_ran()``."""
        return self.minutes_since_equipment_ran("heat", now)

    @staticmethod
    def _direction_key(direction: str) -> str | None:
        """Normalise "heat"/"heating" -> "heat" and "cool"/"cooling" -> "cool"; else None."""
        return {"heat": "heat", "heating": "heat", "cool": "cool", "cooling": "cool"}.get(str(direction).lower())

    def minutes_since_equipment_ran(self, direction: str, now: datetime) -> float | None:
        """Issue #1073 (S4): the ONE "last ran" reader -- minutes since the heating/cooling
        equipment was last seen active (``hvac_action``), or None if never / unknown.

        Source: the engine's persisted ``_last_hvac_heating_active`` / ``_last_hvac_cooling_active``
        ISO stamps, fed at event grain by the coordinator's thermostat listener
        (``day_record.note_equipment_activity``) and at cycle grain by ``_async_update_data``; they survive
        a restart through ``get_serializable_state()``/``restore_state()``. Used by the ODE
        ceiling guard's recency gate and available to the settling guard.
        """
        key = self._direction_key(direction)
        if key is None:
            return None
        # A side that is running RIGHT NOW has "just run": the stamp alone only moves on hvac_action
        # events/cycles, so read the live action too (0.0 min ago).
        if self.host.live_hvac_action() == ("heating" if key == "heat" else "cooling"):
            return 0.0
        attr = "_last_hvac_heating_active" if key == "heat" else "_last_hvac_cooling_active"
        return self._minutes_since_iso(getattr(self, attr, None), now=now)

    def last_mode_change_time(
        self, direction: str | None = None, reasons: frozenset[str] | None = None
    ) -> datetime | None:
        """Timestamp of the newest mode-change ring-buffer entry (optionally only those TO a
        family), or None. The one mode-change clock (Issue #1073, S3); survives restart."""
        key = self._direction_key(direction) if direction is not None else None
        if direction is not None and key is None:
            return None
        newest: datetime | None = None
        for entry in self.host.mode_changes:
            if key is not None and entry.get("to_mode") != key:
                continue
            if reasons is not None and entry.get("reason") not in reasons:
                continue
            try:
                ts = datetime.fromisoformat(entry["ts"])
            except KeyError, ValueError, TypeError:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if newest is None or ts > newest:
                newest = ts
        return newest

    def minutes_since_mode_set(
        self, direction: str, now: datetime, reasons: frozenset[str] | None = None
    ) -> float | None:
        """Issue #1073 (S4): minutes since the thermostat was last changed TO ``direction``
        ("heat"/"cool"; "heating"/"cooling" accepted) by ANY writer incl. the user, read from the
        mode-change ring buffer. None if never. Lets the settling guard treat "commanded or
        user-set recently" as "ran"."""
        ts = self.last_mode_change_time(direction, reasons)
        if ts is None:
            return None
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return (now - ts).total_seconds() / 60.0

    def current_thermostat_family(self, now: datetime) -> ComfortFamilyState | None:
        """Issue #1066: the comfort family the thermostat is actually in right now.

        A mode CA commanded less than ``COMFORT_RECENT_COMMAND_WINDOW_S`` ago wins over the live
        state (the thermostat entity lags the command); otherwise the live ``climate`` state is the memory.
        ``heat``/``cool`` map to a family; ``off``/``heat_cool``/``auto``/unavailable/None
        are "unknown" (None) and the selector falls back to the day's default family.
        """
        mode: str | None = None
        if getattr(self.host, "dry_run", False):
            # Observe-only: nothing is ever written, so neither the commanded mode nor the live
            # state moves. The last RESOLVED family stands in for "what the thermostat would be
            # in", otherwise the selector re-"switches" on every reading (Issue #1066 F2c).
            _resolved = getattr(self, "_last_resolved_family", None)
            if _resolved == "heating":
                return ComfortFamilyState.HEATING
            if _resolved == "cooling":
                return ComfortFamilyState.COOLING
        cmd_mode = self.host.last_commanded_mode
        cmd_time = self.host.last_commanded_time
        if cmd_mode is not None and cmd_time is not None:
            try:
                if abs(seconds_since(cmd_time, now=now)) < COMFORT_RECENT_COMMAND_WINDOW_S:
                    mode = cmd_mode
            except TypeError:  # naive vs aware datetime mix: treat the command as stale
                mode = None
        if mode is None:
            state = self.host.hass.states.get(self.host.climate_entity)
            mode = getattr(state, "state", None) if state is not None else None
        if mode == "heat":
            return ComfortFamilyState.HEATING
        if mode == "cool":
            return ComfortFamilyState.COOLING
        return None

    def note_deliberate_command(self, mode: str | None, reason: str, *, result: HvacCommandResult | None) -> None:
        """Issues #1416/#1417: record a DELIBERATE command for ``mode``'s side ("that side ran").

        Occupant view: on a thermostat that reports no ``hvac_action``, a deliberate write in the mode the thermostat
        was already in left no record that its side ran -- a cool TOU bank ended with heat 68 F on a hot afternoon
        (#1416), and a hot morning after an overnight pre-cool got heat at wake-up (#1417). Mode CHANGES are
        recorded by the mode-change ring buffer; this is the record for the same-mode case, read by
        ``_minutes_since_family_ran`` next to it.

        ``reason`` is a key of ``_DELIBERATE_COMMAND_SIDES`` and the side must be one it stands for (a pre-cool
        or ceiling-guard pass records only cool). A CA write records only when it reached the thermostat
        (``result`` EXECUTED, or UNCONFIRMED: sent, answer unknown -- the ``tou.async_apply_bank`` test); a failed,
        blocked, dry-run or superseded write, or no write (``None``), records nothing.
        """
        side = self._direction_key(mode) if isinstance(mode, str) else None
        if side is None or side not in _DELIBERATE_COMMAND_SIDES.get(reason, frozenset()):
            return
        if result not in (HvacCommandResult.EXECUTED, HvacCommandResult.UNCONFIRMED):
            return
        records = getattr(self, "_deliberate_commands", None)
        if not isinstance(records, dict):
            records = {}
        records[side] = {"ts": dt_util.now().isoformat(), "reason": reason}
        self._deliberate_commands = records

    def minutes_since_deliberate_command(self, direction: str, now: datetime) -> float | None:
        """Issues #1416/#1417: minutes since the newest deliberate command for ``direction`` ("heat"/"cool";
        "heating"/"cooling" accepted), or None if never / unknown."""
        key = self._direction_key(direction)
        records = getattr(self, "_deliberate_commands", None)
        if key is None or not isinstance(records, dict):
            return None
        entry = records.get(key)
        return self._minutes_since_iso(entry.get("ts") if isinstance(entry, dict) else None, now=now)

    @staticmethod
    def _sanitize_deliberate_commands(raw: Any) -> dict[str, dict[str, str]]:
        """Validate a persisted ``_deliberate_commands`` (Issues #1416/#1417): heat/cool keys only, each with an ISO
        ``ts`` and a known deliberate ``reason`` that stands for that side; anything else is dropped."""
        out: dict[str, dict[str, str]] = {}
        if isinstance(raw, dict):
            for side in ("heat", "cool"):
                entry = raw.get(side)
                if not isinstance(entry, dict):
                    continue
                ts = entry.get("ts")
                reason: Any = entry.get("reason")  # restored JSON: any value; the lookup below is as it always was
                if not isinstance(ts, str) or side not in _DELIBERATE_COMMAND_SIDES.get(reason, frozenset()):
                    continue
                try:
                    datetime.fromisoformat(ts)
                except ValueError:
                    continue
                out[side] = {"ts": ts, "reason": reason}
        return out

    def _minutes_since_family_ran(self, family: str, now: datetime) -> float | None:
        """Issue #1073/#1149: minutes since ``family`` ("heating"/"cooling") ran or was DELIBERATELY commanded.

        min() of the equipment clock, the mode-change clock and (Issues #1416/#1417) the deliberate-command
        clock; None = unknown, so the result is None when none is known. Only DELIBERATE commands count (user,
        TOU bank, ODE guard, pre-cool); a selector/restore/default write says nothing about the equipment having
        run (the #1066 09:17 symptom). A deliberate command counts even when it did not change the mode: without
        ``hvac_action`` it is the only record that its side ran.
        The ONE place this fact is computed, for the known-family and the unknown-family settling guard alike.
        """
        _cands = [
            v
            for v in (
                self.minutes_since_equipment_ran(family, now),
                self.minutes_since_mode_set(family, now, _DELIBERATE_MODE_REASONS),
                self.minutes_since_deliberate_command(family, now),
            )
            # A negative value is a future timestamp (clock jump / restore): unknown, not "just ran".
            if v is not None and v >= 0.0
        ]
        return min(_cands) if _cands else None

    def comfort_family_inputs(
        self,
        day_mode: str,
        *,
        floor: float | None,
        ceiling: float | None,
        now: datetime,
        day_type: str | None = None,
        indoor: float | None = None,
    ) -> tuple[ComfortFamilyFsmInputs, ComfortFamilyState | None]:
        """Issue #1066: the ONE place the comfort-edge selector's inputs are assembled.

        Shared by ``resolve_comfort_family_via_fsm()`` (the write path), the reactive
        ``comfort_family_temperature_check()`` and the ODE ceiling write gate, so they can
        never disagree about the margin, capabilities or the thermostat's current family.
        ``indoor`` overrides the live read (the reactive check passes the tick's reading).
        """
        if day_type is None:
            day_type = self.host.classification.day_type if self.host.classification else None
        _indoor = indoor if indoor is not None else self.host.indoor_temp_f()
        # Issue #1699: the EFFECTIVE capabilities -- a side the zone cannot use right now (equipment, an outdoor
        # lockout, the season setting; a policy lock steps aside past the tolerance) is masked, so the selector
        # and its unknown-family / hysteresis-gap fallback behave exactly as on a heat-only or cool-only thermostat.
        caps = self.host.effective_capabilities(
            floor=floor, ceiling=ceiling, indoor=_indoor, day_type=day_type, decide=True
        )
        current_state = self.current_thermostat_family(now)
        # Issue #1073 settling guard: minutes since the family being LEFT ran or was commanded. The thermal
        # model is deliberately not consulted (R7). Issue #1149: when the live family is unknown (Off /
        # heat_cool / auto / unavailable) the family that ran most recently stands in as "the family being
        # left" (the guard needs the side that ran, not the live mode), so a thermostat the occupant switched
        # Off right after the AC ran is not flipped to heat for a shallow dip.
        settling_from: str | None = None
        if current_state is not None:
            opposite_ran = self._minutes_since_family_ran(current_state.value, now)
        else:
            opposite_ran = None
            for _fam in (ComfortFamilyState.HEATING.value, ComfortFamilyState.COOLING.value):
                _ago = self._minutes_since_family_ran(_fam, now)
                if _ago is not None and (opposite_ran is None or _ago < opposite_ran):
                    settling_from, opposite_ran = _fam, _ago  # newest wins
        _outdoor = self._fresh_outdoor_for_selector(now)
        inputs = ComfortFamilyFsmInputs(
            default_family=self._default_family(day_mode, day_type, (floor, ceiling), indoor=_indoor, outdoor=_outdoor),
            indoor=_indoor,
            floor=floor,
            ceiling=ceiling,
            margin_f=COMFORT_MIN_ARMING_MARGIN_F,
            natural_vent_active=self.host.natural_vent_active,
            whf_owns_hvac=self.host.whf_owns_hvac(),
            now=now,
            min_dwell_seconds=float(
                self.host.config.get(CONF_COMFORT_MODE_SWITCH_MIN_INTERVAL_S, COMFORT_MODE_SWITCH_MIN_INTERVAL_S)
            ),
            supports_heat=caps.supports_heat,
            supports_cool=caps.supports_cool,
            tou_precondition_active=self.host.tou_precondition_active(now),
            last_mode_change_at=self.last_mode_change_time(),
            tolerance_f=self.comfort_deadband_for_day_type(day_type),
            native_family=_native_family(day_type),
            opposite_ran_min_ago=opposite_ran,
            recency_window_min=float(
                self.host.config.get(CONF_COMFORT_FAMILY_RECENCY_WINDOW_MIN, DEFAULT_COMFORT_FAMILY_RECENCY_WINDOW_MIN)
            ),
            settling_from_family=settling_from,
            # Issue #1541: the CURRENT outdoor reading (not the forecast) for the mild-day passive-drift rule.
            outdoor=_outdoor,
        )
        return inputs, current_state

    def _default_family(
        self,
        day_mode: str,
        day_type: str | None,
        edges: tuple[float | None, float | None],
        *,
        indoor: float | None,
        outdoor: float | None,
    ) -> str:
        """The side to arm between the margins when the thermostat's own mode is unknown (Off, unavailable).

        The band's edge decides. Issue #2081: a mild day has no side of its own, so with nobody home (Away / Vacation)
        a room nearer its lower limit with colder air outside means heating. A warmer room keeps cooling (it may just
        have been ventilated), and at home the edge stands, so a ventilation session ends as before (#1541).
        """
        floor, ceiling = edges
        if day_mode == "heat":
            return ComfortFamilyState.HEATING.value
        if (
            self.host.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
            and _native_family(day_type) is None
            and indoor is not None
            and outdoor is not None
            and floor is not None
            and ceiling is not None
            and outdoor < indoor < (floor + ceiling) / 2.0
        ):
            return ComfortFamilyState.HEATING.value
        return ComfortFamilyState.COOLING.value

    def _fresh_outdoor_for_selector(self, now: datetime) -> float | None:
        """Issue #1541: the cached outdoor reading for the mild-day drift rule, or None when it is stale.

        ``_last_outdoor_temp`` is never cleared (the coordinator ignores a missing reading), so the reading's age is
        checked here against ``OUTDOOR_SENSOR_STALE_HOURS`` (the dedicated-outdoor-sensor staleness rule). A stale or
        unknown value gives None, which keeps the plain margin rule. A value with no recorded arrival time (set
        directly) is taken as current. The #1699 lockouts keep reading ``_last_outdoor_temp`` unchanged.
        """
        value: float | None = self.host.last_outdoor_temp
        if value is None:
            return None
        at = self.host.last_outdoor_temp_at
        if at is None:
            return value
        try:
            age_h = seconds_since(at, now=now) / 3600.0
        except TypeError:  # naive vs aware mix: unusable timestamp, treat as unknown
            return None
        return value if age_h <= OUTDOOR_SENSOR_STALE_HOURS else None

    def _comfort_family_would_switch(
        self,
        day_mode: str,
        *,
        floor: float | None,
        ceiling: float | None,
        now: datetime,
        day_type: str | None = None,
        indoor: float | None = None,
    ) -> tuple[bool, ComfortFamilyTransition]:
        """Issue #1066: pure-read preview of the selector. Never mutates engine state.

        Returns ``(would_switch, transition)``. ``would_switch`` is True only when the
        selector wants a different family AND is not dwell-locked-out; an unknown current
        family (thermostat off/paused) counts only on a breach, so an idle thermostat does
        not re-trigger a full evaluation on every reading.
        """
        inputs, current_state = self.comfort_family_inputs(
            day_mode, floor=floor, ceiling=ceiling, now=now, day_type=day_type, indoor=indoor
        )
        result = _comfort_family_fsm_transition(
            current_state,
            ComfortFamilyEvent(kind=ComfortFamilyEventKind.TICK, inputs=inputs),
            dwell_state=getattr(self, "_comfort_family_dwell_state", None),
        )
        would = result.changed and not result.locked_out and (result.from_state is not None or result.decision.breach)
        return would, result

    def preview_comfort_family(self, classification: DayClassification) -> tuple[str | None, ComfortBand | None]:
        """The comfort family ("heat" / "cool") the selector would arm now, and the band, WITHOUT mutating anything.

        The ONE pure preview used by override adoption (``_override_decision_mode_and_target()``).
        The day's default family comes from the band's active edge, so a warm/mild day (classification mode "off")
        still resolves. Reads through ``_comfort_family_would_switch()``, never ``resolve_comfort_family_via_fsm()``
        (which commits dwell state, emits ``comfort_family_switch`` and arms the family). ``(None, None)`` when the
        selector does not apply or the preview fails.
        """
        band = self.host.resolved_comfort_band(classification)
        day_mode = {"ceiling": "cool", "floor": "heat"}.get(band.active, "cool")
        now = dt_util.now()
        try:
            _, result = self._comfort_family_would_switch(
                day_mode, floor=band.floor, ceiling=band.ceiling, now=now, day_type=classification.day_type
            )
        except Exception:  # noqa: BLE001 - adoption must degrade to "not adopted", never raise
            _LOGGER.debug("Comfort family preview failed", exc_info=True)
            return None, None
        family = result.to_state
        if result.locked_out or family is None:
            family = result.from_state if result.from_state is not None else family
        if family is None:
            return None, None
        return ("heat" if family is ComfortFamilyState.HEATING else "cool"), band

    async def comfort_family_temperature_check(
        self, current_temp: float, *, predicted_indoor: list[dict] | None
    ) -> None:
        """Reactive comfort-edge re-evaluation on every thermostat temperature tick
        (Issue #858; gate redesigned by Issue #1066, Design D nearest-edge arming).

        Before #1066 this only woke up when indoor was OUTSIDE the band, and the
        decision then waited out breach + deadband + recency + sustain clocks while the
        thermostat sat in the wrong mode. Now the gate asks the selector itself: build
        the same preview ``resolve_comfort_family_via_fsm()`` would use (cached band,
        this tick's reading as indoor, the thermostat's real current family) and
        re-evaluate only when it WOULD switch the family. A reading that crosses a
        margin edge (e.g. 72 while heat is armed on a 68-74 band, margin 2) therefore
        triggers immediately, while a reading the selector agrees with, or one still
        inside the dwell lock-out, does nothing.

        Deliberately reuses ``apply_classification()`` in full -- the single authority --
        so the safety-critical guards are inherited with no duplication: the door/window
        pause choke-point in ``_apply_comfort_band()`` (Issue #629) and the occupancy-aware
        away/vacation redirect (Issue #85).

        Issue #867: applicability is decided by ``self._last_comfort_band`` (has a band been
        armed this cycle?), never by ``classification.hvac_mode``, which is the classifier's
        native recommendation label ("off" for warm and mild days that still arm a real band).

        Args:
            current_temp: Current indoor temperature in F.
            predicted_indoor: Caller-sourced (the zone's ``predictions.last_predicted_indoor``),
                passed straight through to ``apply_classification()``.
        """
        classification = self.host.classification
        if classification is None:
            return
        if self.host.manual_change_protected():
            self.release_comfort_hold(dt_util.now())
            return
        if self.host.natural_vent_active or self.host.whf_owns_hvac():
            # Nat-vent/WHF owns HVAC -- the selector itself also defers (NOT_APPLICABLE).
            self.release_comfort_hold(dt_util.now())
            return
        if self.host.tou_precondition_active(dt_util.now()):
            self.release_comfort_hold(dt_util.now())
            # Issue #1066 (F1): a TOU precondition owns the thermostat -- the selector defers
            # (NOT_APPLICABLE) and a full re-classification here would undo the bank.
            _LOGGER.debug("Comfort family reactive tick: skipped -- TOU precondition owns HVAC")
            return
        band = self.host.last_comfort_band
        if band is None:
            return

        _day_mode = {"ceiling": "cool", "floor": "heat"}.get(band.active, band.active)
        would_switch, preview = self._comfort_family_would_switch(
            _day_mode,
            floor=band.floor,
            ceiling=band.ceiling,
            now=dt_util.now(),
            day_type=classification.day_type,
            indoor=current_temp,
        )
        _held = preview.decision.held
        if _held or (
            not would_switch
            and (
                getattr(self, "_last_comfort_hold", None) is not None
                or getattr(self, "_comfort_hold_episode", None) is not None
            )
        ):
            # Issue #1073 (reviewer M-B): a hold that BEGINS or ENDS on a reactive tick must be recorded now (INFO
            # line, event, Debug row, episode), not at the next 30-minute pass. ``_note_comfort_hold`` dedups by
            # (candidate, current) signature, so repeated readings add no log spam; it writes no service call.
            _now_note = dt_util.now()
            _fsm_inputs, _ = self.comfort_family_inputs(
                _day_mode,
                floor=band.floor,
                ceiling=band.ceiling,
                now=_now_note,
                day_type=classification.day_type,
                indoor=current_temp,
            )
            self._note_comfort_hold(preview, _fsm_inputs, band.floor, band.ceiling, _now_note)
        if not would_switch:
            return
        if self.host.paused_by_door and not preview.decision.breach:
            # Door/window pause owns the thermostat (HVAC held off): a margin-zone preference has
            # no edge to arm, and apply_classification() would only re-force "off" and re-emit the
            # paused event. A genuine breach still goes through (the pre-#1066 behavior).
            _LOGGER.debug(
                "Comfort family reactive tick: skipped -- paused by door/window, no breach (wants=%s indoor=%.1f)",
                preview.decision.target_family,
                current_temp,
            )
            return
        _now_rt = dt_util.now()
        _attempt = getattr(self, "_last_selector_write_attempt", None)
        _wanted = preview.decision.target_family
        if _attempt is not None and _attempt[0] == _wanted:
            try:
                _since_attempt = seconds_since(_attempt[1], now=_now_rt)
            except TypeError:
                _since_attempt = COMFORT_REACTIVE_RETRY_S  # naive vs aware: do not suppress
            if 0 <= _since_attempt < COMFORT_REACTIVE_RETRY_S:
                # Issue #1066 (F2a): the thermostat has not followed the last write for this same
                # family (ignored command, observe-only, slow cloud API). Re-running a full
                # classification on every reading only spams service calls; the regular cycle and
                # a different wanted family (e.g. a breach on the opposite side) are not limited.
                _LOGGER.debug(
                    "Comfort family reactive tick: rate-limited -- wants=%s already attempted %.0fs ago (limit %.0fs)",
                    _wanted,
                    _since_attempt,
                    COMFORT_REACTIVE_RETRY_S,
                )
                return

        _LOGGER.debug(
            "Comfort family reactive tick: zone=%s indoor=%.1f floor=%.1f ceiling=%.1f armed=%s wants=%s --"
            " selector disagrees with armed family -- re-evaluating now",
            self.host.climate_entity,
            current_temp,
            band.floor,
            band.ceiling,
            preview.from_state.value if preview.from_state is not None else None,
            preview.decision.target_family,
        )
        await self.host.classify_again(classification, predicted_indoor=predicted_indoor, indoor_temp=current_temp)

    def resolve_comfort_family_via_fsm(
        self,
        day_mode: str,
        *,
        floor: float | None,
        ceiling: float | None,
        now: datetime,
        day_type: str | None = None,
    ) -> str:
        """Issue #1066 (Design D, nearest-edge arming): which comfort edge the
        thermostat guards right now, "heat" or "cool".

        Consumed by BOTH ``_apply_comfort_band()`` (``floor``/``ceiling`` = the
        aggressive-savings-adjusted band edges) AND ``_set_temperature_for_mode()``
        (Issue #1073: the RESOLVED band edges for a restore -- sleep / away / savings -- not the flat
        ``comfort_heat``/``comfort_cool``, unless a ``target_override`` is passed). Only decides the family, never the
        temperature. The rule lives in ``comfort_family_decision.py``: indoor below the
        floor arms heat, above the ceiling arms cool (both ignore the dwell lock);
        within the arming margin of an edge arms that edge; in between keeps the family
        the THERMOSTAT is actually in (read live, so a restart or a door-close restore
        cannot silently flip it), falling back to the day's default family when unknown.

        A caller passing ``target_override`` (TOU pre-conditioning) is not routed here
        at all. ``day_mode`` "off" has no family concept and is returned unchanged.
        """
        if day_mode not in ("heat", "cool"):
            return day_mode

        if self.host.tou_precondition_active(now):
            # Issue #1066 (F1): a TOU precondition owns the thermostat -- the selector defers (the
            # leaf would say NOT_APPLICABLE too). Pin the plain band write to the direction being
            # banked so it cannot flip the mode that apply_tou_precondition() writes right after.
            _bank_mode = self.host.tou_precondition_mode
            self.release_comfort_hold(now)
            _LOGGER.debug(
                "Comfort edge deferred: TOU precondition owns HVAC (zone=%s bank_mode=%s)",
                self.host.climate_entity,
                _bank_mode,
            )
            return _bank_mode if _bank_mode in ("heat", "cool") else day_mode

        fsm_inputs, current_state = self.comfort_family_inputs(
            day_mode, floor=floor, ceiling=ceiling, now=now, day_type=day_type
        )
        event = ComfortFamilyEvent(kind=ComfortFamilyEventKind.TICK, inputs=fsm_inputs)
        result = _comfort_family_fsm_transition(
            current_state, event, dwell_state=getattr(self, "_comfort_family_dwell_state", None)
        )
        self._comfort_family_dwell_state = result.dwell_state
        self._last_selector_margin = result.decision.margin_applied_f

        # Per-tick DEBUG trace, unconditional (HOLD / NOT_APPLICABLE ticks are otherwise invisible).
        _LOGGER.debug(
            "Comfort edge tick: zone=%s outcome=%s target=%s current=%s indoor=%s floor=%s ceiling=%s"
            " margin=%s breach=%s reason=%s locked_out=%s nat_vent=%s whf=%s",
            self.host.climate_entity,
            result.decision.outcome.value,
            result.decision.target_family,
            current_state.value if current_state is not None else None,
            fsm_inputs.indoor,
            floor,
            ceiling,
            result.decision.margin_applied_f,
            result.decision.breach,
            result.decision.reason,
            result.locked_out,
            fsm_inputs.natural_vent_active,
            fsm_inputs.whf_owns_hvac,
        )

        self._note_comfort_hold(result, fsm_inputs, floor, ceiling, now)

        if result.locked_out:
            candidate_family = result.decision.target_family or ("heating" if day_mode == "heat" else "cooling")
            reason = result.decision.reason or _R("reason_cf_lockout")
            _LOGGER.warning(
                "Comfort edge switch locked out: wants=%s reason=%s current=%s indoor=%s min_dwell_s=%s",
                candidate_family,
                reason,
                result.from_state.value if result.from_state is not None else None,
                fsm_inputs.indoor,
                fsm_inputs.min_dwell_seconds,
            )
            if self.host.emit_event:
                self.host.emit_event(
                    "comfort_family_switch_locked_out",
                    {"candidate_family": candidate_family, "reason": reason},
                )
            if result.from_state is None:
                return day_mode
            return "heat" if result.from_state is ComfortFamilyState.HEATING else "cool"

        if result.to_state is None:
            return day_mode
        resolved_family = result.to_state.value  # "heating" | "cooling"
        _previous_resolved = getattr(self, "_last_resolved_family", None)
        self._last_resolved_family = resolved_family
        if result.changed:
            # Issue #1066 (F2): remember the wish so the reactive check does not re-run a full
            # classification for the same unrealised family on every reading. Also covers an
            # unknown live family (thermostat Off, ``from_state is None``: breach adoption) so an
            # Off thermostat that ignores commands is limited too (review fix 2).
            self._last_selector_write_attempt = (resolved_family, now)
        # Issue #1073 (S8c): the prior family may be UNKNOWN (thermostat Off / heat_cool / unavailable,
        # e.g. after a restart or a door-close pause). That is still a genuine arming decision, so it is
        # logged and emitted too (``from_family`` = "unknown"); the unrealised-wish suppression below
        # applies equally, so an Off thermostat that ignores commands is announced once, not per cycle.
        _from_family = result.from_state.value if result.from_state is not None else "unknown"
        if result.changed and resolved_family == _previous_resolved:
            # Same unrealised wish as last cycle (the thermostat has not followed yet): not a new
            # switch -- no second INFO line, event or Debug-tab record (Issue #1066 F2b).
            _LOGGER.debug(
                "Comfort edge wish unchanged: zone=%s wants=%s thermostat_still=%s indoor=%s",
                self.host.climate_entity,
                resolved_family,
                _from_family,
                fsm_inputs.indoor,
            )
        elif result.changed:
            _LOGGER.info(
                "Comfort edge switched: zone=%s from=%s to=%s indoor=%s floor=%s ceiling=%s margin=%s breach=%s"
                " reason=%s",
                self.host.climate_entity,
                _from_family,
                resolved_family,
                fsm_inputs.indoor,
                floor,
                ceiling,
                result.decision.margin_applied_f,
                result.decision.breach,
                result.decision.reason,
            )
            self._last_comfort_switch = {
                "ts": now.isoformat(),
                "from": _from_family,
                "to": resolved_family,
                "reason": result.decision.reason,
            }
            if self.host.emit_event:
                self.host.emit_event(
                    "comfort_family_switch",
                    {
                        "resolved_family": resolved_family,
                        "from_family": _from_family,
                        "reason": result.decision.reason,
                        "margin_applied_f": result.decision.margin_applied_f,
                        "indoor_f": fsm_inputs.indoor,
                        "floor_f": floor,
                        "ceiling_f": ceiling,
                        "breach": result.decision.breach,
                    },
                )
        # Compatibility attribute tools/sim_harness/outcomes.py's "comfort_family" assertion reads.
        self.arm_comfort_family(resolved_family, now, only_if_changed=True)
        return "heat" if resolved_family == "heating" else "cool"

    def _note_comfort_hold(
        self,
        result: ComfortFamilyTransition,
        fsm_inputs: ComfortFamilyFsmInputs,
        floor: float | None,
        ceiling: float | None,
        now: datetime,
    ) -> None:
        """Issue #1073: log/record the settling guard's hold. INFO + ``comfort_switch_held`` event once
        when a hold begins or its (candidate, current) signature changes; DEBUG on repeats (the
        reactive tick can run on every reading). ``_last_comfort_hold`` feeds the Debug-tab row and is
        set to None as soon as an evaluation no longer holds. Every hold is also tracked as an episode
        in the persisted ``comfort_holds`` log (S7)."""
        decision = result.decision
        if not decision.held:
            # getattr-defensive: partial AutomationEngine stubs built via object.__new__() skip __init__.
            if getattr(self, "_last_comfort_hold", None) is not None:
                _LOGGER.debug("Comfort edge hold released: zone=%s", self.host.climate_entity)
            self._last_comfort_hold = None
            self._comfort_hold_signature = None
            self._end_comfort_hold_episode(result, fsm_inputs, floor, ceiling, now)
            return
        # The family being held: the live one when known, else (Issue #1149) the family that ran, which the
        # hold's target_family names in both cases.
        current = decision.target_family
        signature = (str(decision.hold_candidate_family), str(current))
        is_new = signature != getattr(self, "_comfort_hold_signature", None)
        self._comfort_hold_signature = signature
        _ran = decision.opposite_ran_min_ago
        _win = decision.hold_window_min
        _until_ts: str | None = None
        if isinstance(_ran, int | float) and isinstance(_win, int | float):
            # Absolute expiry = (when the family last ran) + window = now + (window - minutes since).
            _until_ts = instant_after(max(0.0, float(_win) - float(_ran)) * 60.0, now=now).isoformat()
        self._last_comfort_hold = {
            "ts": now.isoformat(),
            "candidate_family": decision.hold_candidate_family,
            "current_family": current,
            "zone": decision.hold_zone,
            "depth_f": decision.hold_depth_f,
            "tolerance_f": decision.hold_tolerance_f,
            "opposite_ran_min_ago": decision.opposite_ran_min_ago,
            "window_min": decision.hold_window_min,
            "until_ts": _until_ts,
            "indoor_f": fsm_inputs.indoor,
            "floor_f": floor,
            "ceiling_f": ceiling,
            "new": is_new,
        }
        merged = self._track_comfort_hold_episode(decision, now)
        # One INFO line / event per (merged) episode: a reading that flickers across the edge re-enters
        # the hold within minutes and must not inflate the log (the episode itself was reopened).
        _announce = is_new and not merged
        _log = _LOGGER.info if _announce else _LOGGER.debug
        _log(
            "Comfort edge switch held: zone=%s wants=%s current=%s hold_zone=%s indoor=%s floor=%s ceiling=%s"
            " depth=%.1f tolerance=%.1f opposite_ran_min_ago=%.0f window_min=%.0f native=%s",
            self.host.climate_entity,
            decision.hold_candidate_family,
            current,
            decision.hold_zone,
            fsm_inputs.indoor,
            floor,
            ceiling,
            decision.hold_depth_f if decision.hold_depth_f is not None else 0.0,
            decision.hold_tolerance_f if decision.hold_tolerance_f is not None else 0.0,
            decision.opposite_ran_min_ago if decision.opposite_ran_min_ago is not None else -1.0,
            decision.hold_window_min if decision.hold_window_min is not None else 0.0,
            fsm_inputs.native_family,
        )
        if (
            _announce
            and self.host.emit_event
            and self.host.emit_event is not None  # narrows the type; implied by the line above
            and not self.host.recent_duplicate(
                "comfort_switch_held", (str(decision.hold_candidate_family), str(current)), window_seconds=600
            )
        ):
            try:
                self.host.emit_event(
                    "comfort_switch_held",
                    {
                        "candidate_family": decision.hold_candidate_family,
                        "zone": decision.hold_zone,
                        "depth_f": decision.hold_depth_f,
                        "tolerance_f": decision.hold_tolerance_f,
                        "opposite_ran_min_ago": decision.opposite_ran_min_ago,
                        "window_min": decision.hold_window_min,
                        "indoor_f": fsm_inputs.indoor,
                        "floor_f": floor,
                        "ceiling_f": ceiling,
                    },
                )
            except Exception:  # noqa: BLE001 - observability must never break the control path
                _LOGGER.debug("comfort_switch_held emission failed", exc_info=True)

    def release_comfort_hold(self, now: datetime, reason: str = "lapsed") -> None:
        """Issue #1073: the selector was SKIPPED this pass (TOU precondition, door/window pause, manual
        override, nat-vent/WHF ownership), so a previously recorded hold is stale: clear the Debug row
        and close the open episode. A no-op when nothing is held."""
        if getattr(self, "_last_comfort_hold", None) is not None:
            _LOGGER.debug("Comfort edge hold released: selector skipped (%s) zone=%s", reason, self.host.climate_entity)
        self._last_comfort_hold = None
        self._comfort_hold_signature = None
        self._close_comfort_hold_episode(now, reason)

    def _model_confidence_for_log(self) -> str | None:
        """Thermal-model confidence label for the hold LOG only (S7). The guard itself never reads it (R7)."""
        try:
            conf = self.host.thermal_model().get("confidence")
        except Exception:  # noqa: BLE001 - logging aid only
            return None
        return conf if conf in ("none", "low", "medium", "high") else None

    def _track_comfort_hold_episode(self, decision: Any, now: datetime) -> bool:
        """Open a hold episode, or extend the open one (max depth). A different candidate closes the
        previous episode first (the hold it described is over). A re-entry of the SAME candidate within
        ``_COMFORT_HOLD_MERGE_S`` of the previous episode's end reopens that episode instead of adding a
        new one (a flickering reading must not inflate the hold log). Returns True when merged/extended."""
        episode = getattr(self, "_comfort_hold_episode", None)
        candidate = decision.hold_candidate_family
        if episode is not None and episode.get("candidate_family") != candidate:
            self._close_comfort_hold_episode(now, "lapsed")
            episode = None
        depth = decision.hold_depth_f
        zone = decision.hold_zone  # Issue #1077: passed through from the decision, never recomputed
        merged = episode is not None
        holds = getattr(self, "_comfort_holds", None)
        if holds is None:
            holds = []
            self._comfort_holds = holds
        if episode is None:
            prev = holds[-1] if holds else None
            if prev is not None and prev.get("candidate_family") == candidate and prev.get("end_ts"):
                try:
                    gap = (now - datetime.fromisoformat(prev["end_ts"])).total_seconds()
                except TypeError, ValueError:
                    gap = None
                if gap is not None and 0 <= gap <= _COMFORT_HOLD_MERGE_S:
                    prev["end_ts"] = None
                    prev["end_reason"] = None
                    self._comfort_hold_episode = prev
                    episode = prev
                    merged = True
        if episode is None:
            episode = {
                "start_ts": now.isoformat(),
                "end_ts": None,
                "end_reason": None,
                "candidate_family": candidate,
                "zone": zone if zone in ("breach", "margin") else None,
                "max_depth_f": float(depth) if isinstance(depth, int | float) else None,
                "tolerance_f": decision.hold_tolerance_f,
                "model_confidence": self._model_confidence_for_log(),
            }
            holds.append(episode)
            del holds[: max(0, len(holds) - COMFORT_HOLD_LOG_CAP)]
            self._comfort_hold_episode = episode
            return False
        prior_depth = episode.get("max_depth_f")
        if episode.get("zone") not in ("breach", "margin") and isinstance(prior_depth, int | float) and prior_depth > 0:
            # Restored from before zones existed: a margin hold always has depth 0.0, so depth > 0 means breach.
            episode["zone"] = "breach"
        if isinstance(depth, int | float):
            prev_depth = episode.get("max_depth_f")
            episode["max_depth_f"] = (
                float(depth) if not isinstance(prev_depth, int | float) else max(prev_depth, float(depth))
            )
        # Issue #1077: escalate margin/unknown -> breach if any reading in the episode is a breach; a
        # later margin reading never downgrades a breach.
        if zone == "breach" or (episode.get("zone") not in ("breach", "margin") and zone == "margin"):
            episode["zone"] = zone
        return merged

    def _close_comfort_hold_episode(self, now: datetime, reason: str) -> None:
        episode = getattr(self, "_comfort_hold_episode", None)
        if episode is None:
            return
        episode["end_ts"] = now.isoformat()
        episode["end_reason"] = reason
        self._comfort_hold_episode = None

    def _end_comfort_hold_episode(
        self,
        result: ComfortFamilyTransition,
        fsm_inputs: ComfortFamilyFsmInputs,
        floor: float | None,
        ceiling: float | None,
        now: datetime,
    ) -> None:
        """The selector stopped holding: ``switched`` when the family moved to the held candidate,
        ``recovered`` when indoor is back inside the band without a switch, ``lapsed`` otherwise."""
        episode = getattr(self, "_comfort_hold_episode", None)
        if episode is None:
            return
        indoor = fsm_inputs.indoor
        if (
            result.changed
            and not result.locked_out
            and result.to_state is not None
            and result.to_state.value == episode.get("candidate_family")
        ):
            reason = "switched"
        elif (
            isinstance(indoor, int | float)
            and isinstance(floor, int | float)
            and isinstance(ceiling, int | float)
            and floor <= indoor <= ceiling
        ):
            reason = "recovered"
        else:
            reason = "lapsed"
        self._close_comfort_hold_episode(now, reason)
        _LOGGER.info(
            "Comfort edge hold ended: zone=%s hold_zone=%s candidate=%s end_reason=%s max_depth=%s indoor=%s",
            self.host.climate_entity,
            episode.get("zone"),
            episode.get("candidate_family"),
            reason,
            episode.get("max_depth_f"),
            indoor,
        )

    @property
    def comfort_holds(self) -> list[dict[str, Any]]:
        """Read-only copy of the settling-guard hold-episode log (Issue #1073, S7), oldest first."""
        return [dict(e) for e in getattr(self, "_comfort_holds", ())]

    def _restore_comfort_holds(self, raw: Any) -> None:
        """Validate and load a persisted hold log; garbage is dropped, never raised. A trailing OPEN
        episode is re-adopted so a hold that straddles a restart ends as one episode."""
        clean_list: list[dict[str, Any]] = []
        if isinstance(raw, list):
            for item in raw[-COMFORT_HOLD_LOG_CAP:]:
                clean = _sanitize_comfort_hold(item)
                if clean is not None:
                    clean_list.append(clean)
        self._comfort_holds = clean_list
        last = clean_list[-1] if clean_list else None
        self._comfort_hold_episode = last if last is not None and last["end_ts"] is None else None

    # -- the state file --------------------------------------------------------------------------------------------

    def restore(self, state: Mapping[str, Any]) -> None:
        """Take over the saved state; the keys and their format are the engine's own state file."""
        # Issue #835: unlike override/grace state, these ARE restored (not clean-slate)
        # — forgetting a recent heat/cool cycle on restart would let the
        # hvac_fan_restrict_mode guard immediately approve activation into a still-wet
        # coil, recreating exactly the humidity issue the feature exists to prevent.
        self._last_hvac_heating_active = state.get("last_hvac_heating_active")
        self._last_hvac_cooling_active = state.get("last_hvac_cooling_active")
        # Issues #1416/#1417: same rationale -- a restart right after a bank or pre-cool must not forget that its
        # side ran.
        self._deliberate_commands = self._sanitize_deliberate_commands(state.get("deliberate_commands"))
        # Issue #843: same restore rationale as the two stamps above — forgetting
        # recent fan/nat-vent activity on restart would let the comfort-family FSM's
        # recency gate immediately treat a genuinely-recent cooling session as if it
        # never happened.
        self._last_fan_active = state.get("last_fan_active")
        self._last_natvent_active = state.get("last_natvent_active")
        self._restore_comfort_holds(state.get("comfort_holds"))

    def to_state(self) -> dict[str, Any]:
        """What a restart must not forget (see ``restore``)."""
        return {
            "last_hvac_heating_active": self._last_hvac_heating_active,
            "last_hvac_cooling_active": self._last_hvac_cooling_active,
            "deliberate_commands": {k: dict(v) for k, v in (self._deliberate_commands or {}).items()},
            "last_fan_active": self._last_fan_active,
            "last_natvent_active": self._last_natvent_active,
            # Issue #1073 (S7): capped settling-guard hold episodes, restored (validated) on restart.
            "comfort_holds": self.comfort_holds,
        }
