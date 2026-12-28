"""Issue #2113: the heat sources part keeps the zone going when a command or a reading around it fails.

Occupant story: a home with two thermostats. A cloud thermostat refuses a command, or a threshold cannot be read, just
when Climate Advisor hands the job over. The listener that noticed it must survive, so the next change still counts.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from tests.test_heat_sources_1546 import MAIN, SECOND, _coordinator
from tools.sim_harness._loop import run_coro

PART = "custom_components.climate_advisor.heat_sources_live"


def _broken(*_a, **_k):
    raise RuntimeError("refused")


@pytest.fixture
def zone():
    coord, _hass, scheduler, _events = _coordinator()
    with scheduler.installed():
        yield coord, scheduler


def test_a_failing_reroute_is_logged_and_reads_as_no_change(zone, monkeypatch, caplog):
    coord, _ = zone
    monkeypatch.setattr(coord.automation_engine, "reroute_heat_sources", AsyncMock(side_effect=RuntimeError("refused")))
    with caplog.at_level(logging.WARNING, logger=PART):
        assert run_coro(coord.sources.async_reroute("test")) is False
    assert "Heat sources: re-route failed (test)" in caplog.text


def test_a_failing_revisit_after_the_grace_is_logged_and_the_timer_is_gone(zone, monkeypatch, caplog):
    coord, scheduler = zone
    monkeypatch.setattr(coord.automation_engine, "revisit_heat_sources", AsyncMock(side_effect=RuntimeError("refused")))
    coord.sources._arm_grace_end(SECOND, 60)
    with caplog.at_level(logging.WARNING, logger=PART):
        scheduler.advance_by(120)
    assert "revisit after the grace failed" in caplog.text and SECOND not in coord.sources._grace_timers


def test_a_failing_hold_check_is_logged(zone, monkeypatch, caplog):
    coord, _ = zone
    monkeypatch.setattr(type(coord.sources.router), "holds", lambda _self: ["held"])
    monkeypatch.setattr(coord.sources, "_async_hold_check_locked", _broken)
    with caplog.at_level(logging.WARNING, logger=PART):
        run_coro(coord.sources.async_hold_check("test"))
    assert "Backup takeover: hold check failed (test)" in caplog.text


def test_without_thresholds_the_safety_limits_still_apply(zone, monkeypatch):
    coord, _ = zone
    sources = coord.sources
    known = sources._hold_limit_inputs()
    monkeypatch.setattr(sources.host, "thresholds", _broken)
    blind = sources._hold_limit_inputs()
    assert blind.heat_threshold_f is None and blind.cool_threshold_f is None
    assert (blind.safety_low_f, blind.safety_high_f) == (known.safety_low_f, known.safety_high_f)


def test_stop_leaves_no_wait_timer_or_listener(zone):
    coord, scheduler = zone
    sources = coord.sources
    sources._arm_grace_end(SECOND, 600)
    sources._arm_failover(MAIN, 120)
    assert sources._grace_timers and sources._failover_unsubs
    for _ in range(2):  # a second stop is harmless
        sources.stop()
        assert not sources._grace_timers and not sources._failover_unsubs and sources._unsub_states is None
        assert not sources.switch_back.waiting


def test_a_zone_whose_second_thermostat_is_gone_has_nothing_to_hold_or_announce(zone, monkeypatch):
    coord, _ = zone
    sources = coord.sources
    monkeypatch.setattr(type(sources), "router", None)
    told = []
    monkeypatch.setattr(sources.host, "notify", lambda *a: told.append(a))
    run_coro(sources._async_keep_backup_held(MAIN))
    sources.announce_back(MAIN)
    monkeypatch.setattr(sources.host, "indoor_temp", lambda: None)
    assert sources._outage_room_f() is None and sources.outage_view() is None and told == []
