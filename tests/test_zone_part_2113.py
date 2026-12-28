"""Issue #2113: every feature that is a zone part is restored, started, updated, saved and stopped the same way."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor import zone_part as zp
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from tests.helpers.part_files import part_files


def _zone(broken=None):
    """A stand-in coordinator with two parts; the first one raises in the step named ``broken``."""
    calls = []

    class First(zp.ZonePart):
        state_key = "first"

        def _step(self, name):
            calls.append(("first", name))
            if name == broken:
                raise ValueError(name)

        def restore(self, raw):
            self._step("restore")
            self.raw = raw

        def to_state(self):
            return {"n": 1}

        async def async_start(self):
            self._step("start")

        def update(self):
            self._step("update")

        def stop(self):
            self._step("stop")

    class Second(First):
        state_key = "second"

        def _step(self, name):
            calls.append(("second", name))

        def to_state(self):
            return {}

    class Zone:
        ZONE_PARTS = ("first", "second")
        first = zp.PartSlot(First)
        second = zp.PartSlot(Second)

    return Zone(), calls


def test_every_step_runs_in_the_listed_order():
    zone, calls = _zone()
    zp.load_parts(zone, {"first": 5})
    asyncio.run(zp.async_start_parts(zone))
    zp.update_parts(zone)
    zp.stop_parts(zone)
    assert calls == [(part, step) for step in ("restore", "start", "update", "stop") for part in ("first", "second")]
    assert zone.first.raw == 5 and zone.second.raw is None


def test_only_what_a_part_has_to_keep_is_saved():
    zone, _ = _zone()
    assert zp.save_parts(zone) == {"first": {"n": 1}}


@pytest.mark.parametrize(
    ("step", "run"),
    [("restore", lambda z: zp.load_parts(z, {})), ("update", zp.update_parts), ("stop", zp.stop_parts)],
)
def test_a_part_that_fails_does_not_stop_the_others(step, run, caplog):
    zone, calls = _zone(broken=step)
    with caplog.at_level(logging.WARNING):
        run(zone)
    assert ("second", step) in calls and "First" in caplog.text


def test_a_part_is_built_once_and_can_be_replaced():
    zone, _ = _zone()
    assert zone.first is zone.first
    zone.first = None
    assert [type(p).__name__ for p in zp.zone_parts(zone)] == ["Second"]


def test_a_part_without_a_feature_state_has_harmless_defaults():
    part = zp.ZonePart(SimpleNamespace())
    part.load({"x": 1})
    asyncio.run(part.async_start())
    part.apply_setting({})
    part.update()
    part.stop()
    assert part.save() == {} and part.to_state() is None


def test_every_part_module_is_on_the_coordinator_and_no_saved_key_is_used_twice():
    slots = [getattr(ClimateAdvisorCoordinator, name)._cls for name in ClimateAdvisorCoordinator.ZONE_PARTS]
    assert sorted(cls.__module__.rsplit(".", 1)[1] + ".py" for cls in slots) == part_files()
    keys = [cls.state_key for cls in slots if cls.state_key is not None]
    assert len(set(keys)) == len(keys)


def test_a_part_arms_its_timers_through_the_shutdown_guard(monkeypatch):
    from custom_components.climate_advisor import coordinator as module

    armed = []
    monkeypatch.setattr(module, "async_call_later", lambda _h, delay, fn: armed.append((delay, fn)) or (lambda: None))
    monkeypatch.setattr(
        module, "async_track_point_in_time", lambda _h, fn, at: armed.append((at, fn)) or (lambda: None)
    )
    for down in (False, True):
        host = zp.ZoneHost(SimpleNamespace(hass=None, _shut_down=down, _ha_stopping=False))
        host.call_later(5, print)
        host.call_at("noon", print)
    assert armed == [(5, print), ("noon", print)]
