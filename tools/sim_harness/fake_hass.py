"""fake_hass — lightweight Home Assistant stand-in for headless engine testing.

FakeHass intercepts every HA service call the AutomationEngine makes and
appends a structured record to ``action_log``. It also provides the minimal
state-query API the engine uses via ``hass.states.get()``.

FakeScheduler (see fake_scheduler.py) is wired in after construction via
``fake_hass.set_scheduler(scheduler)`` so that ``async_create_task`` coroutines
are handed off to the virtual clock rather than dropped.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import math
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from tools.sim_harness.world import thermostat_running


class FakeHomeAssistantError(Exception):
    """Stand-in for ``homeassistant.exceptions.HomeAssistantError`` (Issue #1048).

    Raised by ``_FakeServices.async_call`` only for a ``blocking=True`` call that an
    opt-in entity quirk rejects. Production catches ``Exception``, so the class
    identity does not matter; it exists so tests can assert on a distinct type.
    """


# Opt-in per-entity thermostat quirks (Issue #1048). Default entities obey every
# kwarg exactly as before; only entities explicitly marked here deviate.
QUIRK_SENSI_LIKE = "sensi_like"
# Issue #1756: a Netatmo-like heat-only valve. ``set_hvac_mode(heat)`` is a boost (the setpoint jumps to 30 C); a
# ``set_temperature`` is a manual setpoint, reported as ``auto`` holding that setpoint (the mode kwarg is ignored).
QUIRK_NETATMO_LIKE = "netatmo_like"
# Issue #1973: the two halves of ``sensi_like`` as quirks of their own (device profiles ``mode_kwarg_ignored`` and
# ``rejects_setpoint_while_off``), and a switch/fan that ignores its off command (``whf_ignores_off``, #1057/#1200).
QUIRK_MODE_KWARG_IGNORED = "mode_kwarg_ignored"
QUIRK_REJECTS_SETPOINT_WHILE_OFF = "rejects_setpoint_while_off"
QUIRK_IGNORES_OFF = "ignores_off"
NETATMO_BOOST_F = 86.0  # 30 C
# Issue #2170: while off, ``set_hvac_mode(heat)`` and ``set_temperature`` are refused; ``turn_on`` starts the thermostat
# on its own schedule (``auto`` at NETATMO_SCHEDULE_F).
QUIRK_REFUSES_HEAT_FROM_OFF = "refuses_heat_from_off"
NETATMO_SCHEDULE_F = 62.0

# Issue #1310: the FakeHass thermostat's own start/stop deadband (F), the real-HA sim thermostat's default
# (``ca_dev_thermostat_sim`` DEFAULT_DEADBAND_HEAT_F / DEFAULT_DEADBAND_COOL_F).
THERMOSTAT_ACTION_DEADBAND_F = 1.5


@dataclass
class FakeState:
    """Minimal state object returned by FakeHass.states.get()."""

    state: str = "unknown"
    attributes: dict[str, Any] = field(default_factory=dict)
    # Mirrors real HA's State.last_changed (Issue #623): set only by
    # _FakeStates.async_set() on an actual value transition, using the sim
    # clock. None means "not tracked" — states constructed directly (e.g. the
    # thermostat's FakeState in run_production.py) or seeded silently via
    # set()/set_simple() (modeling a sensor already open before HA started,
    # where no real transition was ever observed) intentionally leave this
    # unset. Consumers must treat None as "assume already settled", not as a
    # fresh transition — see openings_live.py's delay_pending().
    last_changed: datetime | None = None
    # Mirror real HA's State.last_updated / State.last_reported (Issue #1032: the outdoor-sensor
    # staleness guard reads them). None means "not tracked" — the guard fails open (treats as fresh).
    last_updated: datetime | None = None
    last_reported: datetime | None = None


@dataclass
class FakeEvent:
    """Minimal stand-in for homeassistant.core.Event.

    Coordinator listener callbacks (e.g. ``_async_thermostat_changed``) read
    ``event.data.get("entity_id"/"old_state"/"new_state")`` — this is the only
    shape that matters for dispatch fidelity.

    ``context`` (Issue #482) mirrors real HA's ``Event.context`` — every real
    state-changed event carries one. When a scenario dispatches a state change
    via ``_FakeServices.async_call(..., context=...)`` (i.e. production issued
    the service call and passed its own ``Context``), that same context is
    threaded through to the resulting ``FakeEvent`` so
    ``fan.async_entity_changed()``'s context-based provenance check can be
    exercised faithfully. Externally-injected state changes (a scenario calling
    ``states.async_set()`` directly to model a real user/manual action) have no
    such context, so ``context`` defaults to ``None`` — correctly modeling "no
    CA attribution available" for a genuine external actor.
    """

    event_type: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    context: Any = None


class _FakeServiceCall:
    """Minimal stand-in for homeassistant.core.ServiceCall.

    Real HA hands the registered handler a ``ServiceCall`` exposing ``.data``
    (and ``.context``); production's ``handle_*`` closures in ``__init__.py``
    only ever read ``call.data.get(...)`` — that is the entire surface needed
    here.
    """

    def __init__(self, domain: str, service: str, data: dict, context: Any = None) -> None:
        self.domain = domain
        self.service = service
        self.data = data
        self.context = context


class _FakeServices:
    """Intercept point for all hass.services.async_call() invocations.

    Besides recording every call in ``action_log``, this applies a
    **state-feedback loop**: climate/fan commands update the target entity's
    ``FakeState`` so that production code which reads the thermostat back via
    ``hass.states.get(...)`` (e.g. ``handle_occupancy_away`` checks the actual
    HVAC mode before choosing setback_heat vs setback_cool) sees the commanded
    state — exactly as real HA would, and as the legacy ``SimState`` mirrors by
    mutating its own state after each decision. Without this, read-backs return
    the stale initial state and production diverges for the wrong reason.

    Issue #796: also supports ``async_register`` for the DOMAIN-scoped custom
    services ``__init__.py``'s ``async_setup_entry()`` registers
    (``respond_to_suggestion``, ``force_reclassify``, ``resend_briefing``,
    ``dump_diagnostics``, ``reset_learning_data``). Registration is a plain
    ``dict[(domain, service), handler]`` — **last write wins**, matching real
    HA's global (not per-config-entry) service namespace. This is
    deliberately faithful, not idealized: it is what lets a multi-zone
    scenario reproduce Gap 5/9 (a second zone's ``async_setup_entry()``
    silently overwrites the first zone's service handler) rather than
    papering over it with per-zone routing the real integration doesn't have.
    """

    def __init__(self, action_log: list[dict], clock_fn: Any, states: _FakeStates) -> None:
        self._action_log = action_log
        self._clock_fn = clock_fn  # callable → current sim datetime
        self._states = states
        self._handlers: dict[tuple[str, str], Any] = {}
        self._supports_response: dict[tuple[str, str], Any] = {}
        # Issue #1048: entity_id -> set of quirk names (opt-in; empty by default).
        self._quirks: dict[str, set[str]] = {}
        # Issue #1194 (e): entity_id -> seconds a cloud thermostat takes to report a setpoint it was just told (opt-in;
        # empty by default, so every existing scenario still sees the instant, context-carrying echo).
        self._echo_delay_s: dict[str, float] = {}
        # Issue #1595: the same for an HVAC mode it was just told (``set_hvac_mode``); opt-in, empty by default.
        self._mode_echo_delay_s: dict[str, float] = {}
        # Issue #1310: entity_id -> the thermostat's own start/stop deadband (entity units) used to derive the
        # hvac_action it reports after one of CA's commands; ``None`` = this entity's action is never derived
        # (the generator's ToyHouse owns it). Absent = THERMOSTAT_ACTION_DEADBAND_F.
        self._action_deadband: dict[str, float | None] = {}
        self._derived_action: dict[str, str] = {}  # entity_id -> the hvac_action this thermostat last derived
        # Issue #1973 (device profiles): opt-in, empty by default, so every existing scenario is unchanged.
        self._setpoint_step: dict[str, float] = {}  # entity_id -> the step the thermostat rounds a setpoint to
        self._readback_drift: dict[str, tuple[float, float]] = {}  # entity_id -> (offset, delay_s) after each report
        self._temp_range: dict[str, tuple[float, float]] = {}  # entity_id -> (min_temp, max_temp) it will accept
        self._defer: Any | None = None  # scheduler._schedule, wired by FakeHass.set_scheduler()

    def set_action_deadband(self, entity_id: str, deadband: float | None) -> None:
        """Set the deadband the thermostat derives its ``hvac_action`` with (Issue #1310); ``None`` disables it."""
        self._action_deadband[entity_id] = None if deadband is None else float(deadband)

    def _derive_hvac_action(self, entity_id: str, old_mode: str | None, new_mode: str, attrs: dict) -> None:
        """Issue #1310: after one of CA's climate commands, report what a real thermostat would be doing.

        Before, CA's ``set_hvac_mode``/``set_temperature`` left ``hvac_action`` as whatever the scenario last
        injected, so after CA switched the thermostat into cool it kept reporting e.g. ``"fan"`` with the house
        below the setpoint -- production's runtime tracker then counted that idle time as AC runtime.

        Ownership: a mode change is a discontinuity no scenario can script (a real thermostat restarts its own
        loop), so on CA's mode change the thermostat takes over: heat/cool run only once the reading is the
        deadband past the setpoint (``world.thermostat_running``, the real-HA sim thermostat's rule), and a
        heating/cooling session stops when CA switches to off (``"off"``) or fan_only (``"fan"``). Once derived,
        later setpoint commands in the same mode keep the loop going (hysteresis). A value the scenario injected
        stays scripted until CA's next mode change (e.g. a thermostat that never starts, Issue #1194 e).

        Only for a thermostat that reports an ``hvac_action`` at all: an entity without one models a thermostat
        with no such attribute, where production's documented mode fallback is the real behavior.
        """
        deadband = self._action_deadband.get(entity_id, THERMOSTAT_ACTION_DEADBAND_F)
        if deadband is None or "hvac_action" not in attrs:
            return
        current = str(attrs.get("hvac_action") or "").lower()
        if old_mode == new_mode:
            if self._derived_action.get(entity_id) != current:
                return  # scripted by the scenario: the thermostat's own loop is not running this value
            prior: str | None = current
        else:
            prior = None
        if new_mode in ("heat", "cool"):
            try:
                indoor = float(attrs["current_temperature"])
                setpoint = float(attrs["temperature"])
            except KeyError, TypeError, ValueError:
                # No reading or setpoint yet: the thermostat still owns its action, so CA's next command derives it.
                self._derived_action[entity_id] = current
                return
            derived = thermostat_running(new_mode, indoor, setpoint, prior, start_f=deadband) or "idle"
        elif new_mode in ("off", "fan_only") and current in ("heating", "cooling"):
            derived = "off" if new_mode == "off" else "fan"
        else:
            return  # heat_cool/auto/...: left exactly as before
        attrs["hvac_action"] = derived
        self._derived_action[entity_id] = derived

    def rederive_on_reading(self, entity_id: str, mode: str | None, attrs: dict) -> None:
        """Issue #1316 (mirror of #1310): a new indoor reading runs the thermostat's own loop again.

        Before, a derived ``idle`` stayed idle however far the house drifted past the setpoint (and a derived
        ``cooling``/``heating`` never stopped), so simulated runtime was undercounted. Re-derived only while the
        thermostat owns the action (the value it last derived is still there): a scenario-injected action, a
        thermostat with no ``hvac_action`` and a disabled entity are untouched. ``attrs`` already carries the new
        ``current_temperature``; heat/cool only, with hysteresis from the current action.
        """
        if self._action_deadband.get(entity_id, THERMOSTAT_ACTION_DEADBAND_F) is None or "hvac_action" not in attrs:
            return
        current = str(attrs.get("hvac_action") or "").lower()
        if self._derived_action.get(entity_id) != current or mode not in ("heat", "cool"):
            return
        try:
            indoor = float(attrs["current_temperature"])
            setpoint = float(attrs["temperature"])
        except KeyError, TypeError, ValueError:
            return
        deadband = self._action_deadband.get(entity_id, THERMOSTAT_ACTION_DEADBAND_F)
        derived = thermostat_running(mode, indoor, setpoint, current, start_f=deadband) or "idle"
        attrs["hvac_action"] = derived
        self._derived_action[entity_id] = derived

    def rederive_on_occupant_mode(self, entity_id: str, old_mode: str | None, new_mode: str, attrs: dict) -> None:
        """Issue #1318 (occupant mirror of #1310/#1316): a scenario-injected mode change without an ``hvac_action``.

        Before, the action the thermostat derived earlier survived the occupant's change (``"cooling"`` after they
        turned the thermostat off), so simulated runtime kept counting equipment that was off. Only while the
        thermostat owns the action (the value it last derived is still there): off -> ``off``, fan_only -> ``fan``,
        heat/cool -> ``world.thermostat_running`` (hysteresis in the same mode, a fresh start on a mode change).
        Scripted actions, thermostats with no ``hvac_action``, disabled entities and other modes are untouched.
        """
        deadband = self._action_deadband.get(entity_id, THERMOSTAT_ACTION_DEADBAND_F)
        if deadband is None or "hvac_action" not in attrs:
            return
        current = str(attrs.get("hvac_action") or "").lower()
        if self._derived_action.get(entity_id) != current:
            return
        if new_mode == "off":
            derived = "off"
        elif new_mode == "fan_only":
            derived = "fan"
        elif new_mode in ("heat", "cool"):
            try:
                indoor = float(attrs["current_temperature"])
                setpoint = float(attrs["temperature"])
            except KeyError, TypeError, ValueError:
                return
            prior = current if old_mode == new_mode else None
            derived = thermostat_running(new_mode, indoor, setpoint, prior, start_f=deadband) or "idle"
        else:
            return
        attrs["hvac_action"] = derived
        self._derived_action[entity_id] = derived

    def mark_action_scripted(self, entity_id: str) -> None:
        """Issue #1537: a scenario-injected ``hvac_action`` is scripted, even when it equals the derived value.

        Ownership is "the value the thermostat last derived is still there"; an injected ``idle`` equal to a seeded
        ``idle`` would otherwise read as the thermostat's own and be re-derived on the next reading (a scripted
        "never starts" world would start). Scripted until CA's next mode change, as before.
        """
        self._derived_action.pop(entity_id, None)

    def seed_hvac_action(self, entity_id: str, attrs: dict) -> None:
        """Issue #1537: the thermostat reports an ``hvac_action`` from the first moment, from its own loop.

        Owner decision 2026-11-13 ("Sims report hvac_action"): a real thermostat reports what its equipment is
        doing, so the harness thermostat does too by default. The value comes from the harness's own thermostat
        model only (the scripted room reading and the setpoint through ``world.thermostat_running``), never from
        Climate Advisor's decisions: off -> ``off``, fan_only -> ``fan``, heat/cool -> the loop (``idle`` until a
        reading and a setpoint exist), anything else (heat_cool/auto, which this model does not simulate) ->
        ``idle``. The seeded value is the thermostat's own, so later readings and commands keep deriving it.
        An action already present (scenario-supplied) is left alone.
        """
        if "hvac_action" in attrs:
            return
        st = self._states.get(entity_id)
        mode = st.state if st is not None else None
        deadband = self._action_deadband.get(entity_id, THERMOSTAT_ACTION_DEADBAND_F)
        derived = "idle"
        if mode == "off":
            derived = "off"
        elif mode == "fan_only":
            derived = "fan"
        elif mode in ("heat", "cool") and deadband is not None:
            try:
                indoor = float(attrs["current_temperature"])
                setpoint = float(attrs["temperature"])
            except KeyError, TypeError, ValueError:
                pass
            else:
                derived = thermostat_running(mode, indoor, setpoint, None, start_f=deadband) or "idle"
        attrs["hvac_action"] = derived
        if deadband is not None:
            self._derived_action[entity_id] = derived

    def set_entity_quirk(self, entity_id: str, quirk: str) -> None:
        """Mark ``entity_id`` with an opt-in behavioural quirk (Issue #1048).

        ``QUIRK_SENSI_LIKE`` models Sensi (and HA-core ecobee) thermostats:
        ``climate.set_temperature`` IGNORES the ``hvac_mode`` kwarg, and
        ``climate.set_temperature`` while the entity state is ``"off"`` is rejected
        (HomeAssistantError). A non-blocking call swallows the rejection (real HA
        logs and drops it) and leaves state unchanged; a ``blocking=True`` call
        raises ``FakeHomeAssistantError``. ``climate.set_hvac_mode`` works normally.

        ``QUIRK_NETATMO_LIKE`` models a Netatmo-like heat-only valve (Issue #1756): ``set_hvac_mode(heat)`` is a
        boost (``temperature`` jumps to ``NETATMO_BOOST_F``); ``set_temperature`` ignores the ``hvac_mode`` kwarg and
        reads back as state ``auto`` holding exactly the setpoint it was given.
        """
        self._quirks.setdefault(entity_id, set()).add(quirk)

    def set_echo_delay(self, entity_id: str, seconds: float) -> None:
        """A cloud thermostat reports the setpoint it was told ``seconds`` later, with none of CA's Context.

        Issue #1194 (e) / #1232: Nest/Ecobee-style cloud integrations echo a ``set_temperature`` 30-120 s late and the
        state event carries no Climate Advisor context.  The command is still recorded in ``action_log`` at once; only
        the state (and the coordinator listener event it dispatches) is held back.  ``0`` restores the instant echo.
        """
        if seconds > 0:
            self._echo_delay_s[entity_id] = float(seconds)
        else:
            self._echo_delay_s.pop(entity_id, None)

    def set_mode_echo_delay(self, entity_id: str, seconds: float) -> None:
        """A cloud thermostat reports a ``set_hvac_mode`` ``seconds`` later, with none of CA's Context (Issue #1595).

        The mode twin of ``set_echo_delay`` (the real-HA dev thermostat sim's ``set_echo_delay()`` delays both).
        Separate so every existing setpoint-delay test keeps its instant mode echo.  ``0`` restores the instant echo.
        """
        if seconds > 0:
            self._mode_echo_delay_s[entity_id] = float(seconds)
        else:
            self._mode_echo_delay_s.pop(entity_id, None)

    def set_setpoint_step(self, entity_id: str, step: float | None) -> None:
        """The thermostat rounds every setpoint it is written to the nearest ``step`` (entity units), e.g. 0.5 C.

        Issue #1973 (``setpoint_quantized``): a device with ``target_temperature_step`` reports the rounded value, so
        Climate Advisor reads back something other than what it wrote. ``None`` / ``0`` restores exact setpoints.
        """
        if step and step > 0:
            self._setpoint_step[entity_id] = float(step)
        else:
            self._setpoint_step.pop(entity_id, None)

    def set_setpoint_drift(self, entity_id: str, offset: float | None, delay_s: float = 30.0) -> None:
        """After reporting each new setpoint, report it again ``offset`` off ``delay_s`` later (``None`` = off, #1397).

        A HomeKit-like thermostat reports 18.0 C, then a little later 17.9 C, with none of Climate Advisor's Context.
        """
        if offset is None or offset == 0:
            self._readback_drift.pop(entity_id, None)
        else:
            self._readback_drift[entity_id] = (float(offset), float(delay_s))

    def set_temp_range(self, entity_id: str, min_temp: float | None, max_temp: float | None = None) -> None:
        """The thermostat refuses a ``set_temperature`` outside ``[min_temp, max_temp]`` (HA ``temp_out_of_range``).

        Issue #1973 (``rejects_out_of_range``, #1367). Publishes ``min_temp`` / ``max_temp`` attributes as a real
        climate entity does. A non-blocking call is swallowed (HA logs and drops it); a ``blocking=True`` call raises
        ``FakeHomeAssistantError``. ``None`` removes the limit.
        """
        if min_temp is None or max_temp is None:
            self._temp_range.pop(entity_id, None)
            return
        self._temp_range[entity_id] = (float(min_temp), float(max_temp))
        existing = self._states.get(entity_id)
        if existing is not None:
            existing.attributes["min_temp"] = float(min_temp)
            existing.attributes["max_temp"] = float(max_temp)

    def has_quirk(self, entity_id: Any, quirk: str) -> bool:
        if isinstance(entity_id, list):
            entity_id = entity_id[0] if entity_id else None
        return bool(entity_id) and quirk in self._quirks.get(entity_id, ())

    def async_register(
        self, domain: str, service: str, handler: Any, schema: Any = None, supports_response: Any = None
    ) -> None:
        """Register (or overwrite) a service handler — mirrors real HA's global namespace.

        ``supports_response`` (Issue #1930, ``climate_advisor.get_rooms``) is kept so a test can check it; a call
        with ``return_response=True`` gets the handler's result back, as real HA does.
        """
        self._handlers[(domain, service)] = handler
        self._supports_response[(domain, service)] = supports_response

    def supports_response(self, domain: str, service: str) -> Any:
        """What ``supports_response`` the service was registered with (test-only introspection), or None."""
        return self._supports_response.get((domain, service))

    def async_remove(self, domain: str, service: str) -> None:
        self._handlers.pop((domain, service), None)
        self._supports_response.pop((domain, service), None)

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self._handlers

    def get_handler(self, domain: str, service: str) -> Any:
        """Return the currently-registered handler closure, or None.

        Test-only introspection point: a real HA installation does NOT expose
        this. Because this is a plain-Python fake, the handler closure is a
        real, inspectable object — ``multi_zone_assertions.py``'s
        ``service_registry_binding`` check uses this plus
        ``__code__.co_freevars``/``__closure__`` to recover which
        coordinator/entry a handler is bound to.

        Issue #796 PR4 note: as of PR4 (Gap 5), production's five zone-scoped
        service handlers no longer close over a per-zone ``coordinator`` or
        ``entry`` at all — each resolves its target zone per-call from
        ``call.data["entry_id"]`` via ``_resolve_zone_coordinator()`` instead.
        This makes ``service_registry_binding`` (and the closure-walk it
        performs via this method) unexercisable against current production
        handlers; it remains defined as a record of the pre-PR4 bug shape,
        not as active regression coverage. ``diagnostics.py``'s
        ``active_service_bindings`` field similarly no longer describes an
        introspection limitation — post-PR4 there is no static binding left
        for either production or this harness method to report. See
        docs/multi-zone-spec.md Gap 5's "(as built, PR4)" note.
        """
        return self._handlers.get((domain, service))

    async def async_call(
        self,
        domain: str,
        service: str,
        data: dict | None = None,
        blocking: bool = False,
        context: Any = None,
        return_response: bool = False,
        **kw: Any,
    ) -> Any:
        """Record the service call, invoke any registered handler, then apply state-feedback.

        ``return_response`` (Issue #1930): the registered handler's result is returned, as real HA returns a
        response-only service's answer; otherwise None.

        ``context`` (Issue #482): when production passes its own ``Context``
        (see ``automation.py``'s ``_call_fan_service_with_context``), it is
        threaded through to the resulting state's dispatched ``FakeEvent`` so
        the coordinator's context-based provenance check has real data to
        compare against, matching real HA's behavior of carrying the
        originating service call's context onto the entity's state write.

        Issue #796: if a handler was registered for ``(domain, service)`` via
        ``async_register`` (i.e. this is a Climate Advisor custom service,
        not a ``climate``/``fan``/``switch`` HA-native call), it is actually
        invoked — real HA does this too. Without this, ``reset_learning_data``
        et al. would only ever be *recorded*, never *run*, and a
        ``cross_zone_isolation`` assertion would have nothing real to observe.
        """
        data = dict(data or {})
        ts: datetime | None = None
        with contextlib.suppress(Exception):
            ts = self._clock_fn()
        self._action_log.append(
            {
                "domain": domain,
                "service": service,
                "data": data,
                "ts": ts,
                "context": context,
            }
        )
        handler = self._handlers.get((domain, service))
        if handler is not None:
            call = _FakeServiceCall(domain, service, data, context=context)
            result = handler(call)
            if inspect.iscoroutine(result):
                result = await result
            if return_response:
                return result
        if domain == "climate" and service == "set_temperature" and self._out_of_range(data):
            if blocking:
                raise FakeHomeAssistantError("temp_out_of_range: the thermostat refuses that setpoint")
            return  # non-blocking: HA logs and swallows; state unchanged
        if (
            domain == "climate"
            and service == "set_temperature"
            and (
                self.has_quirk(data.get("entity_id"), QUIRK_SENSI_LIKE)
                or self.has_quirk(data.get("entity_id"), QUIRK_REJECTS_SETPOINT_WHILE_OFF)
            )
        ):
            existing = self._states.get(
                data["entity_id"] if isinstance(data["entity_id"], str) else data["entity_id"][0]
            )
            if existing is not None and existing.state == "off":
                if blocking:
                    raise FakeHomeAssistantError(
                        "Cannot set temperature while the thermostat is off (sensi_like quirk)"
                    )
                return  # non-blocking: HA logs and swallows; state unchanged
        if (
            domain == "climate"
            and (service == "set_temperature" or (service == "set_hvac_mode" and data.get("hvac_mode") == "heat"))
            and self.has_quirk(data.get("entity_id"), QUIRK_REFUSES_HEAT_FROM_OFF)
        ):
            existing = self._states.get(self._first_entity(data["entity_id"]) or "")
            if existing is not None and existing.state == "off":
                if blocking:
                    raise FakeHomeAssistantError("403 - Forbidden - the thermostat refuses to start from Off")
                return  # non-blocking: HA logs and swallows; state unchanged
        delays = {"set_temperature": self._echo_delay_s, "set_hvac_mode": self._mode_echo_delay_s}.get(service, {})
        delay = delays.get(self._first_entity(data.get("entity_id")), 0.0)
        if delay > 0 and domain == "climate" and self._defer is not None:
            held = dict(data)
            self._defer(delay, lambda _now: self._apply_state_feedback(domain, service, held, context=None))
            return
        self._apply_state_feedback(domain, service, data, context=context)

    def _out_of_range(self, data: dict) -> bool:
        rng = self._temp_range.get(self._first_entity(data.get("entity_id")) or "")
        if rng is None:
            return False
        return any(
            data.get(key) is not None and not rng[0] <= float(data[key]) <= rng[1]
            for key in ("temperature", "target_temp_low", "target_temp_high")
        )

    def _ignores_mode_kwarg(self, entity_id: Any) -> bool:
        return any(
            self.has_quirk(entity_id, q) for q in (QUIRK_SENSI_LIKE, QUIRK_NETATMO_LIKE, QUIRK_MODE_KWARG_IGNORED)
        )

    def _quantize(self, entity_id: str, value: Any) -> Any:
        step = self._setpoint_step.get(entity_id)
        if not step or value is None:
            return value
        return round(math.floor(float(value) / step + 0.5) * step, 6)

    @staticmethod
    def _first_entity(entity_id: Any) -> str | None:
        if isinstance(entity_id, list):
            return entity_id[0] if entity_id else None
        return entity_id

    def _apply_state_feedback(self, domain: str, service: str, data: dict, context: Any = None) -> None:
        """Reflect a command into the target entity's FakeState (real-HA behaviour).

        Issue #474: dispatches via ``states.async_set()`` rather than mutating
        the ``FakeState`` in place. In real HA, a CA-issued service call causes
        the real thermostat integration to update its own state and fire a
        real ``state_changed`` event — which DOES reach a coordinator's
        ``_async_thermostat_changed`` listener. That round-trip is exactly
        what the expected-confirmation guard (``_is_expected_confirmation`` /
        ``_last_commanded_hvac_mode``) exists to filter out as "not a user
        override." Silently mutating state in place (the old behavior) would
        make that guard untestable — no listener would ever see CA's own
        commands. For engine-only scenarios (no coordinator constructed, no
        listeners registered), this dispatch is a no-op — same behavior as
        before.
        """
        entity_id = data.get("entity_id")
        if isinstance(entity_id, list):
            entity_id = entity_id[0] if entity_id else None
        if not entity_id:
            return

        existing = self._states.get(entity_id)
        if domain == "climate" and existing is not None and existing.state in ("unavailable", "unknown"):
            # Issue #1983: real Home Assistant skips an entity that is not available in a service call (no error,
            # nothing changes), so a command to an offline thermostat is dropped.
            return
        old_mode = existing.state if existing is not None else None
        state_str = existing.state if existing is not None else "off"
        attrs = dict(existing.attributes) if existing is not None else {}

        if domain == "climate":
            _netatmo = self.has_quirk(entity_id, QUIRK_NETATMO_LIKE)
            if service == "set_hvac_mode" and "hvac_mode" in data:
                state_str = data["hvac_mode"]
                if _netatmo and state_str == "heat":
                    attrs["temperature"] = NETATMO_BOOST_F  # heat is a boost
            elif service == "set_temperature":
                if "hvac_mode" in data and not self._ignores_mode_kwarg(entity_id):
                    state_str = data["hvac_mode"]
                if _netatmo and "temperature" in data:
                    state_str = "auto"  # a manual setpoint reads back as the schedule mode holding that setpoint
                if "temperature" in data:
                    attrs["temperature"] = self._quantize(entity_id, data["temperature"])
                if "target_temp_low" in data:
                    attrs["target_temp_low"] = self._quantize(entity_id, data["target_temp_low"])
                if "target_temp_high" in data:
                    attrs["target_temp_high"] = self._quantize(entity_id, data["target_temp_high"])
            elif service == "set_fan_mode" and "fan_mode" in data:
                attrs["fan_mode"] = data["fan_mode"]
            elif service == "turn_on" and self.has_quirk(entity_id, QUIRK_REFUSES_HEAT_FROM_OFF):
                state_str, attrs["temperature"] = "auto", NETATMO_SCHEDULE_F
            if service in ("set_hvac_mode", "set_temperature", "turn_on"):
                self._derive_hvac_action(entity_id, old_mode, state_str, attrs)
        elif domain in ("fan", "switch"):
            if service == "turn_on":
                state_str = "on"
            elif service == "turn_off" and not self.has_quirk(entity_id, QUIRK_IGNORES_OFF):
                state_str = "off"  # a device that ignores its off command (#1057, #1200) simply stays as it was

        self._states.async_set(entity_id, state_str, attrs, context=context)
        drift = self._readback_drift.get(entity_id)
        if domain == "climate" and service == "set_temperature" and "temperature" in data and drift and self._defer:
            written = attrs["temperature"]
            self._defer(drift[1], lambda _now: self._drift_setpoint(entity_id, written, drift[0]))

    def _drift_setpoint(self, entity_id: str, written: Any, offset: float) -> None:
        """Report the setpoint ``offset`` off what was reported, unless something newer was set meanwhile (#1397)."""
        existing = self._states.get(entity_id)
        if existing is None or existing.attributes.get("temperature") != written:
            return
        attrs = dict(existing.attributes)
        attrs["temperature"] = round(float(written) + offset, 6)
        self._states.async_set(entity_id, existing.state, attrs, context=None)


class _FakeStates:
    """Minimal state registry backed by an injected dict.

    ``set()``/``set_simple()`` mutate silently (engine-only fidelity — no
    listener is invoked). ``async_set()`` additionally dispatches to any
    listeners registered via ``FakeHass.add_state_listener()`` for this
    entity_id, matching what real HA's ``async_track_state_change_event``
    delivers. Scenario-seed code should use ``set()``; scenario *event*
    injection that must reach a real coordinator listener should use
    ``async_set()``.
    """

    def __init__(self, dispatch_fn: Any | None = None, clock_fn: Any | None = None) -> None:
        self._states: dict[str, FakeState] = {}
        self._dispatch_fn = dispatch_fn
        self._clock_fn = clock_fn  # callable → current sim datetime, for last_changed
        # Issue #1128 I2: passive write observers (PromiseProbe). Empty by default; an observer
        # is called as cb(entity_id) AFTER a write lands and never mutates state.
        self._observers: list[Any] = []

    def add_observer(self, callback: Any) -> Any:
        """Register a passive state-write observer; returns a zero-arg cancel function."""
        self._observers.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._observers.remove(callback)

        return _remove

    def _notify(self, entity_id: str) -> None:
        for cb in list(self._observers):
            cb(entity_id)

    def get(self, entity_id: str) -> FakeState | None:
        return self._states.get(entity_id)

    def async_all(self, domain: str | None = None) -> list[Any]:
        """Real ``hass.states.async_all(domain)``: states (with ``entity_id``) in a domain.

        Issue #1102 (T8): __init__.py's weather auto-resolve calls it on the reload
        path. Rule #8: the method was missing from the fake, not wrong.
        """
        return [
            SimpleNamespace(entity_id=eid, state=st.state, attributes=st.attributes)
            for eid, st in self._states.items()
            if domain is None or eid.split(".", 1)[0] == domain
        ]

    def set(self, entity_id: str, state: FakeState) -> None:
        self._states[entity_id] = state
        if self._observers:
            self._notify(entity_id)

    def set_simple(
        self,
        entity_id: str,
        state_str: str,
        attributes: dict | None = None,
        last_changed: datetime | None = None,
    ) -> None:
        """Silently set a state — no listener dispatch, no debounce-timer registration.

        ``last_changed`` (Issue #623) defaults to ``None`` ("not tracked" — models a
        sensor already open before HA started, i.e. genuinely settled). Pass an
        explicit timestamp only to model the opposite: a sensor whose raw state
        already reflects a fresh open but whose debounce-timer registration hasn't
        run yet (the exact race openings.delay_pending() must not misread).
        """
        self._states[entity_id] = FakeState(state=state_str, attributes=attributes or {}, last_changed=last_changed)
        if self._observers:
            self._notify(entity_id)

    def async_set(self, entity_id: str, state_str: str, attributes: dict | None = None, context: Any = None) -> None:
        """Set a new state and dispatch a state-changed event to real listeners.

        ``context`` (Issue #482): forwarded to the dispatched event so
        listeners can exercise context-based provenance. Callers that model an
        external/manual state change (not a CA-issued service call) should
        omit it — ``None`` correctly represents "no CA attribution available."

        ``last_changed`` (Issue #623): stamped with the sim clock only when the
        state value actually transitions, mirroring real HA — an attribute-only
        rewrite of the same state string must not look like a fresh open to
        openings.delay_pending()'s debounce-window check.
        """
        old_state = self._states.get(entity_id)
        if old_state is not None and old_state.state == state_str:
            last_changed = old_state.last_changed
        else:
            last_changed = self._clock_fn() if self._clock_fn is not None else None
        new_state = FakeState(state=state_str, attributes=attributes or {}, last_changed=last_changed)
        self._states[entity_id] = new_state
        if self._observers:
            self._notify(entity_id)
        if self._dispatch_fn is not None:
            self._dispatch_fn(entity_id, old_state, new_state, context=context)

    def async_report_humidity(self, entity_id: str, rh: float) -> None:
        """A humidity sensor reports (Issue #1690): ``async_set`` plus ``last_updated`` / ``last_reported`` stamped on
        the sim clock, the way ``remote_sensor_report`` models a reporting sensor. Humidity entities ONLY: stamping
        every write would switch on the existing staleness checks for sensors the coordinator-mode goldens never
        stamp (an unstamped state is treated as fresh forever)."""
        self.async_set(entity_id, str(float(rh)), {"device_class": "humidity", "unit_of_measurement": "%"})
        stamped = self._states.get(entity_id)
        if stamped is not None and self._clock_fn is not None:
            stamp = self._clock_fn()
            stamped.last_updated = stamp
            stamped.last_reported = stamp


class _FakeConfigEntries:
    """Minimal stand-in for hass.config_entries (Issue #796).

    Real HA's ``ConfigEntries`` manager is a large class; ``async_setup_entry()``
    /``async_unload_entry()`` in ``__init__.py`` only ever call
    ``async_forward_entry_setups`` (platform forwarding — a no-op here, no real
    sensor platform is loaded headlessly), ``async_unload_platforms`` (no-op,
    returns True), and ``async_entries(DOMAIN)`` (must return the registered
    entries in stable order — this is the exact accessor the Transitional
    Safety Window fallback depends on in production, per
    docs/multi-zone-spec.md's "Testing Without Multi-Zone Hardware" section:
    confirmed both ``repairs.py:38,77`` and ``diagnostics.py``'s
    ``entry_setup_order`` field read ``self.hass.config_entries
    .async_entries(DOMAIN)`` verbatim, so the fake must model this faithfully).

    ``async_update_entry``/``async_get_entry``/``async_reload`` are included
    beyond the spec's minimum three because ``__init__.py``'s weather-entity
    auto-resolution path and ``coordinator.py``'s AI-model auto-migration path
    both call them — cheap to support now, and this fake's registry (a plain
    dict keyed by entry_id) makes them trivial to implement faithfully rather
    than stub as MagicMock no-ops.
    """

    def __init__(self) -> None:
        self._entries: dict[str, Any] = {}
        self.scheduled_reloads: list[str] = []

    def register_entry(self, entry: Any) -> None:
        """Harness-only: add an entry to the registry (real HA does this at
        config-flow-create time, before ``async_setup_entry`` is ever called —
        this method is the harness's equivalent of that step)."""
        self._entries[entry.entry_id] = entry

    async def async_forward_entry_setups(self, entry: Any, platforms: Any) -> None:
        """No-op — no real sensor platform is loaded in the headless harness."""
        return None

    async def async_unload_platforms(self, entry: Any, platforms: Any) -> bool:
        """No-op — mirrors real HA's contract of returning True on success."""
        return True

    def async_entries(self, domain: str | None = None) -> list[Any]:
        """Return registered entries in stable (insertion) order.

        ``domain`` is accepted (matching the real signature,
        ``async_entries(domain=None)``) but not filtered on — this fake only
        ever holds Climate Advisor entries.
        """
        return list(self._entries.values())

    def async_loaded_entries(self, domain: str) -> list[Any]:
        """Real ``async_loaded_entries(domain)``: the registered entries whose state is LOADED, in stable order.

        Issue #1639: zone_registry enumerates zones through this (each entry's coordinator is its
        ``runtime_data``), so a zone that is setting up, unloading or failed is not listed, as in HA.
        """
        return [entry for entry in self._entries.values() if str(getattr(entry, "state", "")) == "loaded"]

    def async_update_entry(
        self,
        entry: Any,
        *,
        data: dict | None = None,
        version: int | None = None,
        title: str | None = None,
        options: dict | None = None,
    ) -> None:
        if data is not None:
            entry.data = dict(data)
        if version is not None:
            entry.version = version
        if title is not None:
            entry.title = title
        if options is not None:
            entry.options = dict(options)

    def async_get_entry(self, entry_id: str) -> Any:
        return self._entries.get(entry_id)

    async def async_reload(self, entry_id: str) -> bool:
        """No-op — no scenario currently exercises a live reload mid-run."""
        return True

    def async_schedule_reload(self, entry_id: str) -> None:
        """Real HA schedules (does not await) a reload of the entry (Issue #1102, F7).

        Recorded, not performed. Rule #8: the method was missing from the fake.
        """
        self.scheduled_reloads.append(entry_id)


class _FakeHttp:
    """Minimal stand-in for hass.http (Issue #796).

    ``async_setup_entry()`` calls ``hass.http.register_view(view_cls())`` for
    each REST API view and ``await hass.http.async_register_static_paths(...)``
    to serve the dashboard frontend. Neither needs real aiohttp routing in the
    headless harness — registered views are kept in a list purely so a future
    test could assert on them (e.g. "the API views actually got registered"),
    matching the same "track what happened, don't just no-op it away" approach
    as the panel-tracking functions in ha_stubs.py.
    """

    def __init__(self) -> None:
        self.registered_views: list[Any] = []

    def register_view(self, view: Any) -> None:
        self.registered_views.append(view)

    async def async_register_static_paths(self, configs: Any) -> None:
        return None


class _FakeBus:
    """Minimal event bus: ``async_listen`` / ``async_listen_once`` / ``async_fire``.

    Covers the coordinator's two ``hass.bus.async_listen(...)`` registrations
    (``EVENT_CALL_SERVICE``, ``EVENT_HOMEASSISTANT_STOP``) so
    ``async_setup()`` doesn't raise ``AttributeError`` on construction, and
    supports scenarios that want to fire those events directly.
    """

    def __init__(self, task_runner: Any | None = None) -> None:
        self._listeners: dict[str, list[Any]] = {}
        self._task_runner = task_runner  # optional FakeHass.async_create_task, for async listeners

    def async_listen(self, event_type: str, callback: Any) -> Any:
        self._listeners.setdefault(event_type, []).append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners[event_type].remove(callback)

        return _remove

    def async_listen_once(self, event_type: str, callback: Any) -> Any:
        remove_holder: list[Any] = []

        def _wrapped(event: Any) -> Any:
            if remove_holder:
                remove_holder[0]()
            # Issue #1102: return the listener's result so async_fire hands a coroutine
            # to the task runner, as real HA runs an async listener. Rule #8: the
            # wrapper used to drop it (the coroutine never ran) — missing, not wrong.
            return callback(event)

        remove_holder.append(self.async_listen(event_type, _wrapped))
        return remove_holder[0]

    def async_fire(self, event_type: str, event_data: dict | None = None) -> None:
        """Fire event_type; async listeners are scheduled via task_runner (see _dispatch_state_change)."""
        event = FakeEvent(event_type=event_type, data=event_data or {})
        for cb in list(self._listeners.get(event_type, [])):
            result = cb(event)
            if inspect.iscoroutine(result) and self._task_runner is not None:
                self._task_runner(result)


class FakeHass:
    """Minimal Home Assistant stand-in for headless AutomationEngine tests.

    Usage::

        scheduler = FakeScheduler(start_time)
        hass = FakeHass(clock_fn=scheduler.now)
        hass.set_scheduler(scheduler)
        # Inject entity states:
        hass.states.set_simple("climate.hallway", "cool", {"temperature": 76})
    """

    def __init__(self, clock_fn: Any | None = None) -> None:
        """Create a FakeHass.

        Args:
            clock_fn: Zero-argument callable that returns the current virtual
                      ``datetime``.  Defaults to ``datetime.now`` if not given
                      (real wall clock — only useful for non-time-sensitive tests).
        """
        self._clock_fn = clock_fn or datetime.now
        self.action_log: list[dict] = []
        self._state_listeners: dict[str, list[Any]] = {}
        self.states = _FakeStates(dispatch_fn=self._dispatch_state_change, clock_fn=self._clock_fn)
        self.services = _FakeServices(self.action_log, self._clock_fn, self.states)
        self.bus = _FakeBus(task_runner=self.async_create_task)
        self._scheduler: Any | None = None  # set via set_scheduler()

        # Issue #796: real dict (not a MagicMock attribute) so the install-wide
        # keys (log_capture.install()/uninstall(), the panel flag, the shared AI
        # client) work unmodified when async_setup_entry() is driven directly.
        # Issue #1639: zone coordinators are NOT here; they are entry.runtime_data.
        self.data: dict[str, Any] = {}
        # False by default: async_setup_entry()'s `if hass.is_running:` branch
        # runs weather-entity validation synchronously, which needs
        # hass.config_entries.async_update_entry/async_reload — supported, but
        # defaulting to False (mirroring "HA is still starting up") keeps the
        # common multi-zone-setup path from depending on that extra surface
        # unless a scenario deliberately sets is_running=True to exercise it.
        self.is_running: bool = False
        self.config_entries = _FakeConfigEntries()
        self.http = _FakeHttp()

        # Minimal config stub the engine reads via hass.config.config_dir
        class _Config:
            config_dir = "/tmp/fake_ha_config"

        self.config = _Config()

    # ------------------------------------------------------------------
    # Scheduler linkage
    # ------------------------------------------------------------------

    def set_entity_quirk(self, entity_id: str, quirk: str) -> None:
        """Opt an entity into a thermostat quirk, e.g. ``QUIRK_SENSI_LIKE`` (Issue #1048)."""
        self.services.set_entity_quirk(entity_id, quirk)

    def set_echo_delay(self, entity_id: str, seconds: float) -> None:
        """Opt a thermostat into a late, context-free setpoint echo (Issue #1194 e / #1232)."""
        self.services.set_echo_delay(entity_id, seconds)

    def set_mode_echo_delay(self, entity_id: str, seconds: float) -> None:
        """Opt a thermostat into a late, context-free HVAC mode echo (Issue #1595)."""
        self.services.set_mode_echo_delay(entity_id, seconds)

    def set_action_deadband(self, entity_id: str, deadband: float | None) -> None:
        """The thermostat's own start/stop deadband for its ``hvac_action`` (Issue #1310); ``None`` turns it off."""
        self.services.set_action_deadband(entity_id, deadband)

    def set_setpoint_step(self, entity_id: str, step: float | None) -> None:
        """Round every setpoint the thermostat is written to ``step`` (Issue #1973, ``setpoint_quantized``)."""
        self.services.set_setpoint_step(entity_id, step)

    def set_setpoint_drift(self, entity_id: str, offset: float | None, delay_s: float = 30.0) -> None:
        """Report each setpoint again ``offset`` off ``delay_s`` later (Issue #1397, ``setpoint_readback_drift``)."""
        self.services.set_setpoint_drift(entity_id, offset, delay_s)

    def set_temp_range(self, entity_id: str, min_temp: float | None, max_temp: float | None = None) -> None:
        """Refuse a setpoint outside ``[min_temp, max_temp]`` (Issue #1973, ``rejects_out_of_range``, #1367)."""
        self.services.set_temp_range(entity_id, min_temp, max_temp)

    def set_scheduler(self, scheduler: Any) -> None:
        """Wire in the FakeScheduler so async_create_task coroutines are driven."""
        self._scheduler = scheduler
        self.services._defer = getattr(scheduler, "_schedule", None)  # Issue #1194 (e): delayed thermostat echo

    # ------------------------------------------------------------------
    # State-change listener registry (real dispatch, coordinator-fidelity)
    # ------------------------------------------------------------------

    def listener_count(self) -> int:
        """Live state-change plus bus listeners (Issue #1102 leak checks)."""
        return sum(len(v) for v in self._state_listeners.values()) + sum(len(v) for v in self.bus._listeners.values())

    def add_state_listener(self, entity_ids: str | list[str], callback: Any) -> Any:
        """Register a state-change listener; mirrors async_track_state_change_event.

        Returns a zero-arg cancel function, matching the real HA contract.
        """
        ids = [entity_ids] if isinstance(entity_ids, str) else list(entity_ids)
        for eid in ids:
            self._state_listeners.setdefault(eid, []).append(callback)

        def _remove() -> None:
            for eid in ids:
                with contextlib.suppress(ValueError):
                    self._state_listeners[eid].remove(callback)

        return _remove

    def _dispatch_state_change(self, entity_id: str, old_state: Any, new_state: Any, context: Any = None) -> None:
        """Invoke every listener registered for entity_id with a synthesized Event.

        Coordinator listeners (e.g. ``_async_thermostat_changed``) are ``async
        def`` — real HA's ``async_track_state_change_event`` dispatch does not
        await an async listener inline; it schedules it via
        ``hass.async_create_task()`` (HA's ``async_run_hass_job`` for a
        coroutine-function job). Calling ``cb(event)`` on an async listener
        only constructs the coroutine — it must be handed to
        ``async_create_task()`` or it never runs (and Python warns about an
        unawaited coroutine). Sync ``@callback``-decorated listeners run
        immediately, matching real HA.
        """
        event = FakeEvent(
            event_type="state_changed",
            data={"entity_id": entity_id, "old_state": old_state, "new_state": new_state},
            context=context,
        )
        for cb in list(self._state_listeners.get(entity_id, [])):
            result = cb(event)
            if inspect.iscoroutine(result):
                self.async_create_task(result)

    # ------------------------------------------------------------------
    # HA async helpers used by AutomationEngine
    # ------------------------------------------------------------------

    def async_create_task(self, coro: Any, name: str | None = None) -> None:
        """Hand a coroutine to the scheduler; never silently drop it."""
        if self._scheduler is not None:
            self._scheduler.enqueue_task(coro)
        else:
            # No scheduler attached — run immediately so nothing is silently lost.
            # This is the fallback for tests that don't need timer fidelity.
            try:
                asyncio.run(coro)
            except RuntimeError:
                # Already inside an event loop (e.g. pytest-asyncio) — schedule it
                loop = asyncio.get_event_loop()
                loop.create_task(coro)

    def async_add_executor_job(self, fn: Any, *args: Any) -> asyncio.Future:
        """Run a blocking function synchronously and return an already-resolved Future.

        Issue #497 follow-up: real HA's ``hass.async_add_executor_job`` submits the
        job to the executor immediately when called — the work happens whether or
        not the caller awaits the result — and returns an awaitable. The previous
        ``async def`` version deferred everything (including this method's own
        work) until awaited, so a deliberate fire-and-forget call (e.g.
        coordinator.py's Issue #491 comment: wrapping this in ``async_create_task``
        previously crashed on restart, so production intentionally does not await
        it in that one path) silently never ran ``fn`` in tests at all, and the
        unawaited coroutine object triggered a "coroutine was never awaited"
        RuntimeWarning on garbage collection. Returning a resolved
        ``asyncio.Future`` instead of a bare coroutine fixes both: ``fn`` always
        runs synchronously at call time (matching real executor-submission
        semantics), and a resolved Future left un-awaited produces no warning
        (unlike a coroutine), matching real ``asyncio.Future`` behavior.
        """
        result = fn(*args)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
        future: asyncio.Future = loop.create_future()
        future.set_result(result)
        return future


def configure_thermostat_action(fake_hass: FakeHass, climate_entity: str, config: dict) -> None:
    """How a harness thermostat reports ``hvac_action`` (Issues #1310, #1537, #1539): one rule for every builder.

    Called by ``build_headless_engine()``, ``build_headless_coordinator()`` and, per zone,
    ``build_headless_multi_zone()`` right after they set the thermostat's initial state, and again by
    ``FakeHassSession`` (a no-op for the seed then, since the action is already present).

    ``thermostat_action: "scripted"`` keeps a scenario's injected action through CA's mode changes (no deadband);
    ``temp_unit: celsius`` converts the 1.5 F deadband. Owner decision 2026-11-13 ("Sims report hvac_action"):
    the thermostat reports it by DEFAULT, seeded from its own loop (``seed_hvac_action``), never from CA's
    decisions; ``thermostat_reports_hvac_action: false`` models a thermostat with no such attribute. Call after
    the entity's initial state is set and before Climate Advisor is set up, so the first read already sees it.
    """
    if config.get("thermostat_action") == "scripted":
        fake_hass.set_action_deadband(climate_entity, None)
    elif config.get("temp_unit") == "celsius":
        fake_hass.set_action_deadband(climate_entity, THERMOSTAT_ACTION_DEADBAND_F / 1.8)
    if config.get("thermostat_reports_hvac_action", True):
        st = fake_hass.states.get(climate_entity)
        if st is not None:
            fake_hass.services.seed_hvac_action(climate_entity, st.attributes)
