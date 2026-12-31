"""Pure decision core for mid-session nat-vent fan cycling (Issue #698, Epic
#594 Phase R, Phase 2d).

Extends the "architecture-reset" functional-core methodology (``nat_vent_gate.py``,
``nat_vent_exit.py``) to the one part of the nat-vent lifecycle that was still
100% legacy: the thermostat-style cycling *within* an already-active session —
turning the fan hardware off when indoor cools to the comfort midpoint minus
hysteresis, and back on when indoor warms to the midpoint plus hysteresis
(subject to the outdoor-warm reactivation guard). This is deliberately NOT an
exit decision — the *session* stays active in every case this module covers;
only the fan hardware's on/off state is decided here.

Pure reimplementation of ``automation.py``'s ``nat_vent_temperature_check()``
cycling branches ONLY (the code below its hard-floor exit check). Callers MUST
run the exit chain (``nat_vent_exit.decide_nat_vent_exit()``, or
``nat_vent_fsm.transition()`` which already sequences it first) and only call
``decide_nat_vent_cycling()`` when that returned ``NatVentExitReason.NONE`` —
hard-floor and the other 4 exit reasons take priority over cycling, exactly as
``nat_vent_temperature_check()``'s own priority order (hard-floor check first,
cycling second) already establishes.

Delegates the on-threshold outdoor-warm guard to
``fan_thermostat_decision.is_outdoor_rise_exit()`` — the single source of truth
already shared by ``nat_vent_exit.py``'s OUTDOOR_RISE check and
``fan_thermostat_decision.py``'s own Check 1 — rather than re-deriving the
``outdoor >= indoor`` comparison a third time (Issue #698's Decision 3; this
was previously hand-duplicated inline in ``nat_vent_temperature_check()``).
"""

from __future__ import annotations

from dataclasses import dataclass

from .fan_thermostat_decision import is_outdoor_rise_exit, resolve_hard_exit_floor
from .nat_vent_gate import resolve_comfort_heat


@dataclass(frozen=True)
class NatVentCyclingInputs:
    """Every input the cycling decision may read — explicit, nothing hidden.

    Field-by-field correspondence to ``natural_vent.nat_vent_temperature_check()``:
      indoor, outdoor      -> current_temp / outdoor (caller-sourced, both params)
      comfort_heat_raw     -> config comfort_heat
      sleep_heat           -> config CONF_SLEEP_HEAT, falls back to comfort_heat_raw
      in_sleep_window      -> _in_sleep_window(dt_util.now(), config)
      comfort_cool         -> config comfort_cool
      hysteresis           -> config CONF_NAT_VENT_HYSTERESIS_F
      fan_hardware_active  -> fan_owner.active (the live hardware-on/off flag,
                               distinct from the session flag natural_vent.active)
    """

    indoor: float | None
    outdoor: float | None
    comfort_heat_raw: float
    sleep_heat: float
    in_sleep_window: bool
    comfort_cool: float
    hysteresis: float
    fan_hardware_active: bool


@dataclass(frozen=True)
class NatVentCyclingDecision:
    """The cycling decision, plus the computed thresholds the shell's logging/
    event payload needs (avoids re-deriving them a second time in
    ``automation.py`` — the pure function computes them once, the shell just
    reads them off the decision, matching ``NatVentExitDecision``'s precedent)."""

    fan_should_be_active: bool
    off_threshold: float
    on_threshold: float
    outdoor_rise_blocked: bool = False


def compute_nat_vent_target(
    *,
    sleep_heat: float,
    in_sleep_window: bool,
    comfort_heat_raw: float,
    comfort_cool: float,
    hysteresis: float,
) -> float:
    """Shared pure formula for the nat-vent thermostatic cycling target (Issue #786-follow-up
    Phase 3a-pre).

    Previously duplicated independently in two places: the live decision path
    (``automation.py``'s ``natural_vent.nat_vent_temperature_check()``) and this module's own
    ``decide_nat_vent_cycling()``. Consolidated here the same way Issue #786 consolidated the
    3x-duplicated lead-time formula into ``thermal_lead_time.py`` — one shared pure function,
    both existing call sites migrated onto it, no third independent reimplementation for the
    chart's historical/forward target-line derivation (Phase 3a/3b), which becomes this
    function's third caller.

    Overnight (``in_sleep_window``): ``sleep_heat + hysteresis`` — e.g. 65+1=66; off at 65 (the
    session's cycling floor), on at 67. Daytime: the plain comfort-band midpoint,
    ``(comfort_heat_raw + comfort_cool) / 2``.
    """
    if in_sleep_window:
        return sleep_heat + hysteresis
    return (comfort_heat_raw + comfort_cool) / 2.0


@dataclass(frozen=True)
class NatVentBand:
    """Every nat-vent temperature point for the band in force, from one formula (Issue #1872).

    target        -> the cycling target (``compute_nat_vent_target``)
    off           -> the fan's cycle-off point, and the floor a session may start or re-arm above
                     (``natural_vent.nat_vent_reactivation_floor``): ``target - hysteresis`` by day; ``sleep_heat`` in
                     the sleep window (which is ``target - hysteresis`` there too)
    on            -> the fan's cycle-on point inside a live session: ``target + hysteresis``
    hard_exit     -> the floor that ends a live session (``resolve_hard_exit_floor``; deliberately asymmetric:
                     raw ``comfort_heat`` by day, ``sleep_heat - hysteresis`` at night)
    comfort_floor -> the plain comfort floor in force (``resolve_comfort_heat``: ``comfort_heat`` by day,
                     ``sleep_heat`` at night), the floor the window-open first start and the plan cutoff read
    mid           -> the middle of the band in force, ``(comfort_floor + ceiling) / 2`` (ceiling: ``comfort_cool`` by
                     day, ``sleep_cool`` at night when given): above it the house needs cooling
                     (``nat_vent_gate.nat_vent_cooling_need``)
    """

    target: float
    off: float
    on: float
    hard_exit: float
    comfort_floor: float
    mid: float


def nat_vent_band(
    *,
    comfort_heat_raw: float,
    comfort_cool: float,
    sleep_heat: float,
    in_sleep_window: bool,
    hysteresis: float,
    sleep_cool: float | None = None,
) -> NatVentBand:
    """The one pure source of the nat-vent band points (Issue #1872).

    Before this, five call sites derived the same floors independently (the reactivation floor re-derived the sleep
    branch by hand, the cycling decision, the live cycling check, the dashboard band and the timeline). Each now reads
    the field it needs from here, so the start floor can never drift from the point a live session cycles off at.
    The edges are the ones in force for the moment asked about: the caller passes the band it resolved (config edges
    and the sleep window for the live engine, the timeline segment's band for a forecast hour).
    """
    target = compute_nat_vent_target(
        sleep_heat=sleep_heat,
        in_sleep_window=in_sleep_window,
        comfort_heat_raw=comfort_heat_raw,
        comfort_cool=comfort_cool,
        hysteresis=hysteresis,
    )
    comfort_floor = resolve_comfort_heat(comfort_heat_raw, sleep_heat, in_sleep_window)
    ceiling = sleep_cool if in_sleep_window and sleep_cool is not None else comfort_cool
    return NatVentBand(
        target=target,
        off=sleep_heat if in_sleep_window else target - hysteresis,
        on=target + hysteresis,
        hard_exit=resolve_hard_exit_floor(
            comfort_heat_raw=comfort_heat_raw,
            sleep_heat=sleep_heat,
            in_sleep_window=in_sleep_window,
            hysteresis=hysteresis,
        ),
        comfort_floor=comfort_floor,
        mid=(comfort_floor + ceiling) / 2.0,
    )


def decide_nat_vent_cycling(inputs: NatVentCyclingInputs) -> NatVentCyclingDecision:
    """Pure reimplementation of ``natural_vent.nat_vent_temperature_check()``'s two cycling
    branches ONLY (automation.py, the code below its hard-floor exit check).
    Same threshold math, same priority (cycle-off checked before cycle-on),
    same outdoor-warm reactivation guard — exists to be differentially
    validated against the real method, not to introduce new behavior.

    Callers must only invoke this after confirming
    ``decide_nat_vent_exit()``/``nat_vent_fsm.transition()`` returned no exit
    for this tick — this function does not re-check the hard floor or any of
    the other 4 exit reasons (the session-active flag isn't one of its inputs,
    same exclusion-by-construction as ``nat_vent_exit.py``'s own docstring).

    NOTE on this function's own ``outdoor_rise_blocked`` branch: when called
    correctly (only after the exit chain returns NONE), that branch is
    structurally unreachable in practice — ``decide_nat_vent_exit()``'s check 4
    (OUTDOOR_RISE) already ends the whole session on ANY ``outdoor >= indoor``
    reading, unconditionally, so a NONE exit result already guarantees
    ``outdoor < indoor`` by the time this function runs. It's kept for this
    function's own standalone correctness (direct unit tests call it in
    isolation, without an exit-chain check first) and any future caller that
    doesn't share that same precondition — not because it's expected to fire
    on the wired ``natural_vent.nat_vent_temperature_check()``/``transition()`` call paths.
    """
    band = nat_vent_band(
        comfort_heat_raw=inputs.comfort_heat_raw,
        comfort_cool=inputs.comfort_cool,
        sleep_heat=inputs.sleep_heat,
        in_sleep_window=inputs.in_sleep_window,
        hysteresis=inputs.hysteresis,
    )
    off_threshold = band.off
    on_threshold = band.on

    if inputs.indoor is None:
        # No live reading -- hold the fan in its current state (matches
        # natural_vent.nat_vent_temperature_check(), which never fires either threshold
        # branch when current_temp is unavailable -- the caller only invokes
        # this with a real current_temp float, see that method's own
        # signature, but this keeps the pure function total/defensive).
        return NatVentCyclingDecision(
            fan_should_be_active=inputs.fan_hardware_active,
            off_threshold=off_threshold,
            on_threshold=on_threshold,
        )

    if inputs.fan_hardware_active and inputs.indoor <= off_threshold:
        return NatVentCyclingDecision(
            fan_should_be_active=False, off_threshold=off_threshold, on_threshold=on_threshold
        )

    if not inputs.fan_hardware_active and inputs.indoor >= on_threshold:
        if is_outdoor_rise_exit(indoor=inputs.indoor, outdoor=inputs.outdoor):
            # Outdoor has also warmed past indoor -- reactivating would run the
            # fan against reversed airflow for no cooling benefit. Skip
            # reactivation; fan stays off (session remains active).
            return NatVentCyclingDecision(
                fan_should_be_active=False,
                off_threshold=off_threshold,
                on_threshold=on_threshold,
                outdoor_rise_blocked=True,
            )
        return NatVentCyclingDecision(fan_should_be_active=True, off_threshold=off_threshold, on_threshold=on_threshold)

    # Neither threshold crossed -- fan holds its current hardware state.
    return NatVentCyclingDecision(
        fan_should_be_active=inputs.fan_hardware_active, off_threshold=off_threshold, on_threshold=on_threshold
    )
