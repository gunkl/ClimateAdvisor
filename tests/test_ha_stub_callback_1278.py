"""The HA stub's ``@callback`` must be the identity, as in real Home Assistant (Issue #1278).

Occupant story: the nightly job runs thousands of generated household days to catch a rare-day
regression before it reaches the house. With ``homeassistant.core`` a MagicMock, ``@callback``
replaced each decorated coordinator method with one shared mock: the sealed-house whole-house-fan
safety tick, the thermal sample tick and the post-grace fan check never ran in simulation, and
every call was recorded on that mock forever (~25 MB per generated day), so the nightly runner ran
out of memory and was killed every night.
"""

from __future__ import annotations

import gc
import inspect
import logging
import weakref
from unittest import mock

import tools.sim_harness.ha_stubs  # noqa: F401  (installs the stubs via tests/conftest.py)
from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.fan_live import FanLive  # noqa: E402
from custom_components.climate_advisor.whf_safety_live import WhfSafetyLive  # noqa: E402


def test_stub_callback_returns_the_function_unchanged():
    from homeassistant.core import callback

    def f(x):
        return x + 1

    assert callback(f) is f
    assert f(1) == 2


def test_decorated_coordinator_methods_are_real_functions():
    for cls, name in (
        (WhfSafetyLive, "_on_tick"),
        (ClimateAdvisorCoordinator, "_async_thermal_sample_tick"),
        (FanLive, "on_grace_ended"),
    ):
        assert inspect.isfunction(getattr(cls, name)), name


def test_no_production_class_attribute_is_a_mock():
    """A stubbed HA decorator must never swallow a production method, whichever decorator it is."""
    for cls in (ClimateAdvisorCoordinator, AutomationEngine):
        swallowed = [n for n, v in vars(cls).items() if isinstance(v, mock.NonCallableMock)]
        assert not swallowed, f"{cls.__name__}: {swallowed}"


def test_generated_days_do_not_accumulate_recorded_mock_calls():
    """Leak guard: before the fix one generated day left ~24,000 ``mock._Call`` objects behind."""
    from tools.sim_harness import replay
    from tools.sim_harness.generator import day_seed_of, run_day

    def calls() -> int:
        gc.collect()
        return sum(1 for o in gc.get_objects() if type(o) is mock._Call)

    # ``_quiet()`` disables logging process-wide; restore it, or every later test on this xdist worker that captures
    # log records (tests/test_log_capture.py) sees none and fails, depending only on how the tests are distributed.
    replay._quiet()
    try:
        run_day(day_seed_of(1278, 0), "coordinator")  # warm-up: imports and one-time caches
        before = calls()
        for i in range(1, 3):
            run_day(day_seed_of(1278, i), "coordinator")
    finally:
        logging.disable(logging.NOTSET)
    assert calls() - before < 1000


def test_generated_days_do_not_keep_earlier_days_alive():
    """Issue #1508: a recorded stub call holds its arguments, and ``er.async_get(hass)`` runs on every chart-log row,
    so each day's FakeHass (and through it the day's coordinator, engine and promise journal) stayed reachable from
    the process-wide ``homeassistant.helpers.entity_registry`` MagicMock: ~550 MB per 250-day nightly seed. Only a few
    dozen ``_Call`` objects per day did it, under the guard above, so this counts whole days kept alive instead."""
    from tools.sim_harness import replay
    from tools.sim_harness.fake_hass import FakeHass
    from tools.sim_harness.generator import day_seed_of, run_day

    def live_hasses() -> list:
        gc.collect()
        return [o for o in gc.get_objects() if type(o) is FakeHass]

    # Issue #1527: count only the days this test runs. Under xdist the worker may already hold FakeHass instances from
    # tests that ran before this one in the same process (seen in a 4-shard run: 2 alive), which says nothing about
    # whether a generated day keeps the previous one alive. Tracked by identity (a WeakSet), not by count, so earlier
    # instances freed during the loop cannot offset a leak.
    before = weakref.WeakSet(live_hasses())
    replay._quiet()
    try:
        for i in range(3):
            run_day(day_seed_of(1508, i), "coordinator")
    finally:
        logging.disable(logging.NOTSET)
    # The latest day may still be pinned until the next one starts; no earlier day may be.
    assert len([h for h in live_hasses() if h not in before]) <= 1


def test_generated_days_free_a_stub_child_a_test_patched_and_restored():
    """Issue #1874: a test's ``patch("...ir.async_delete_issue")`` puts the original child back with setattr, and the
    parent stub's ``reset_mock()`` no longer reached it. Every later day's call to it then kept that day's FakeHass
    alive, so the two leak guards above failed whenever such a test ran first in the same process (the unit badge)."""
    from homeassistant.helpers import issue_registry as ir

    from tools.sim_harness import replay
    from tools.sim_harness.fake_hass import FakeHass
    from tools.sim_harness.generator import day_seed_of, run_day

    with mock.patch.object(ir, "async_delete_issue"):
        pass

    def live_hasses() -> list:
        gc.collect()
        return [o for o in gc.get_objects() if type(o) is FakeHass]

    before = weakref.WeakSet(live_hasses())
    replay._quiet()
    try:
        for i in range(3):
            run_day(day_seed_of(1874, i), "coordinator")
    finally:
        logging.disable(logging.NOTSET)
    assert len([h for h in live_hasses() if h not in before]) <= 1
