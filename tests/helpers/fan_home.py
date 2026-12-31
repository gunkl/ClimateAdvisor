"""A real engine with a clock, its timers, its notifications and the commands it sends, for the fan's tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import automation, fan_owner, shutdown_guard, whf_safety_enforcer
from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.whf_safety_decision import SensorReading, WhfSafetySnapshot

MAIN, SECOND, WHF = "climate.main", "climate.second", "fan.whf"
FAN_ON, FAN_OFF = ("fan", "turn_on", WHF), ("fan", "turn_off", WHF)
START = [("climate", "set_hvac_mode", MAIN), FAN_ON]  # heating and cooling go off first


class Home:
    """The window is open and the fan's own power is not measured, until a test says otherwise."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, fan_mode: str = "whole_house_fan", **config: Any) -> None:
        self.now = datetime(2026, 7, 15, 20, 0, tzinfo=UTC)
        self.timers: list[tuple[float, Any]] = []
        self.cancelled: list[float] = []
        self.sent: list[tuple[Any, ...]] = []
        self.data: list[dict[str, Any]] = []
        self.pending: list[bool] = []  # whether the engine expected the echo of each command as it went out
        self.notified: list[str] = []
        self.messages: list[str] = []
        self.states = {
            MAIN: SimpleNamespace(state="off", attributes={"fan_modes": ["auto", "on"], "fan_mode": "auto"}),
            WHF: SimpleNamespace(state="off", attributes={}),
        }
        monkeypatch.setattr(automation.dt_util, "now", lambda *_a: self.now)
        monkeypatch.setattr(automation.dt_util, "utcnow", lambda: self.now)
        monkeypatch.setattr(automation.dt_util, "as_local", lambda value: value)
        monkeypatch.setattr(automation.dt_util, "parse_datetime", datetime.fromisoformat)
        monkeypatch.setattr(shutdown_guard, "async_call_later", self._later)
        for module in (automation, fan_owner, whf_safety_enforcer):
            monkeypatch.setattr(module, "callback", lambda fn: fn)
        hass = MagicMock()
        hass.states.get = self.states.get
        hass.config.language = "en"
        hass.services.async_call = AsyncMock(side_effect=self._call)
        hass.async_create_task = lambda coro, *_a, **_k: asyncio.get_running_loop().create_task(coro)
        base = {"comfort_heat": 68, "comfort_cool": 76, "setback_heat": 60, "setback_cool": 80}
        self.engine = AutomationEngine(
            hass=hass,
            climate_entity=MAIN,
            weather_entity="weather.home",
            door_window_sensors=["binary_sensor.window"],
            notify_service="notify.notify",
            config=base | {"fan_mode": fan_mode, "fan_entity": WHF} | config,
        )
        self.events: list[str] = []
        self.payloads: list[tuple[str, dict[str, Any]]] = []
        self.engine._emit_event_callback = self._event
        self.engine._any_monitored_sensor_open = lambda: True
        self.engine.whf_safety.start_blocked_by_sealed_house = lambda: False
        self.engine.fan_limits.fan_start_blind = lambda: False

    def measured(self, *, fan_on: bool | None, window_open: bool, on_for: float | None = 600.0, **more: Any) -> None:
        """The fan's power and the window as Home Assistant reads them, and the engine's own answer to "sealed?"."""
        engine = self.engine
        self.fan_on = fan_on
        self.snapshot = {"fan_on_for_s": on_for, "sensors": (SensorReading(is_open=window_open),), **more}
        engine.fan_owner.physical_state = lambda: self.fan_on
        engine.whf_safety.snapshot_source = lambda: WhfSafetySnapshot(fan_on=self.fan_on, **self.snapshot)
        engine._any_monitored_sensor_open = lambda: self.snapshot["sensors"][0].is_open
        engine.whf_safety.__dict__.pop("start_blocked_by_sealed_house", None)

    def _event(self, name: str, payload: dict[str, Any]) -> None:
        self.events.append(name)
        self.payloads.append((name, payload))

    def _later(self, _hass: Any, delay: float, fn: Any) -> Any:
        self.timers.append((delay, fn))
        return lambda: self.cancelled.append(delay)

    async def _call(self, domain: str, service: str, data: dict[str, Any], **_kw: Any) -> None:
        if domain == "notify":
            if service == "notify":  # the same text also goes out as an email
                self.notified.append(data["title"])
                self.messages.append(data["message"])
            return
        self.sent.append((domain, service, data["entity_id"]))
        self.data.append(data)
        self.pending.append(self.engine.fan_owner.command_pending)

    def run(self, coro: Any) -> Any:
        async def go() -> Any:
            out = await coro
            await self._settle()
            return out

        return asyncio.run(go())

    def ask(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """Call a plain method that may start tasks."""

        async def go() -> Any:
            out = fn(*args, **kwargs)
            await self._settle()
            return out

        return asyncio.run(go())

    def fire(self, index: int = -1) -> None:
        self.ask(self.timers.pop(index)[1], self.now)

    def elapse(self, delay: float) -> None:
        """Let the newest timer of ``delay`` seconds run out."""
        index = max(i for i, (d, _) in enumerate(self.timers) if d == delay)
        self.now += timedelta(seconds=delay)
        self.fire(index)

    @staticmethod
    async def _settle() -> None:
        for _ in range(3):
            await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))


def own_fan(engine: AutomationEngine) -> None:
    engine.fan_owner.active = True
    engine.fan_owner.on_since = "2026-07-15T19:00:00+00:00"
