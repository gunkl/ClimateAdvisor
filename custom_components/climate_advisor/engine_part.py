"""Engine parts: how one subject of the automation engine lives in a file of its own.

The engine decides what the thermostat and the fan are told, in one fixed order. Each subject taken out of it is a part:
one class in its own module that owns that subject's rules, state and timers, and reaches the engine only through its
host. The engine names it with a ``PartSlot``, as the coordinator does with its zone parts: ``docs/zone-parts-spec.md``.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .shutdown_guard import _call_later, _latched, _refuse_if_shut_down

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .automation import AutomationEngine
    from .engine_inputs import EngineFacts


class EngineHost:
    """What every engine part may ask of the engine. Every read is live: nothing is copied or cached here.

    What only one part needs goes into its own subclass, beside the part. A part never gets the engine itself, and never
    changes a value another part or the engine owns: it asks the owner to.
    """

    def __init__(self, engine: AutomationEngine) -> None:
        self._engine = engine

    @property
    def hass(self) -> HomeAssistant:
        return self._engine.hass

    @property
    def config(self) -> dict[str, Any]:
        return self._engine.config

    @property
    def dry_run(self) -> bool:
        """Observe only: nothing is sent."""
        return self._engine.dry_run

    def latched(self) -> bool:
        """The engine is shut down for good."""
        return _latched(self._engine)

    def refuse_if_shut_down(self, action: str) -> bool:
        return _refuse_if_shut_down(self._engine, action)

    def call_later(self, delay: float, fn: Any) -> Callable[[], None]:
        """Arm a timer that does nothing once the engine is shut down."""
        return _call_later(self._engine, delay, fn)

    def decision_facts(self, facts: EngineFacts) -> AbstractContextManager[None]:
        return self._engine.decision_facts(facts)

    @property
    def climate_entity(self) -> str:
        return self._engine.climate_entity

    @property
    def occupancy_mode(self) -> str:
        return self._engine._occupancy_mode

    @property
    def natural_vent_active(self) -> bool:
        return self._engine._natural_vent_active

    @property
    def paused_by_door(self) -> bool:
        return self._engine._paused_by_door

    def whf_owns_hvac(self) -> bool:
        return self._engine.fan_owner.owns_hvac()

    def tou_precondition_active(self, now: datetime) -> bool:
        return self._engine._tou_precondition_active(now)


class EnginePart:
    """One subject of the engine."""

    def __init__(self, engine: AutomationEngine) -> None:
        self.host = EngineHost(engine)
