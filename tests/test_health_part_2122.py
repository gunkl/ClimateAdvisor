"""Issue #2122: the recalibration and sensor health parts across a restart, and when something around them fails.

Occupant story: the "Ignore forever" on the thermostat notice must survive a restart (also from a file written by an
earlier version), un-ignoring it must take effect at once, and a failing lookup must never cost the zone its readings.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.climate_advisor import learning_health
from custom_components.climate_advisor.const import DOMAIN
from custom_components.climate_advisor.recal_notice import STATE_KEY, RecalNotice
from custom_components.climate_advisor.recalibration_live import RecalibrationLive
from custom_components.climate_advisor.sensor_health_live import SensorHealthLive
from tests.test_thermostat_recal_1676 import T0, Env
from tools.sim_harness._loop import run_coro

RECAL = "custom_components.climate_advisor.recalibration_live"
HEALTH = "custom_components.climate_advisor.sensor_health_live"
ISSUE = "thermostat_recalibration_01ABC"


@pytest.fixture
def env() -> Env:
    return Env()


def _broken(*_a, **_k):
    raise RuntimeError("no reading")


# ---- recalibration ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "ignored"),
    [
        ({"last_trip": T0.isoformat(), "ignore_forever": True}, True),  # as earlier versions saved it
        (None, False),  # a file from before the notice was saved
        ("damaged", False),
    ],
)
def test_the_notice_survives_a_restart(env, raw, ignored):
    part = env.coord.recalibration
    assert part.state_key == STATE_KEY == "thermostat_recal_notice"
    part.restore(raw)
    assert part.to_state() == {"last_trip": T0.isoformat() if ignored else None, "ignore_forever": ignored}
    again = RecalibrationLive(env.coord)
    again.restore(part.to_state())
    assert again.to_state() == part.to_state()


def _listen(env) -> tuple[RecalibrationLive, object, MagicMock]:
    """Start the part and return it with the listener Home Assistant would call."""
    part = env.coord.recalibration
    unsubscribe = MagicMock()
    env.coord.hass.bus.async_listen = MagicMock(return_value=unsubscribe)
    with patch(f"{RECAL}.callback", lambda f: f):
        run_coro(part.async_start())
    return part, env.coord.hass.bus.async_listen.call_args.args[1], unsubscribe


def test_unignoring_the_notice_is_heard_until_the_zone_stops(env, monkeypatch):
    part, listener, unsubscribe = _listen(env)
    monkeypatch.setattr(part.host, "spawn", MagicMock())
    env.ir.async_get.return_value.async_get_issue.return_value = SimpleNamespace(dismissed_version=None)
    part._notice.ignore_forever = True
    with patch(f"{RECAL}.ir", env.ir):
        listener(SimpleNamespace(data={"domain": DOMAIN, "issue_id": "another", "action": "update"}))
        assert part._notice.ignore_forever
        listener(SimpleNamespace(data={"domain": DOMAIN, "issue_id": ISSUE, "action": "update"}))
    assert not part._notice.ignore_forever
    part.stop()
    part.stop()  # an unload after a stop
    unsubscribe.assert_called_once_with()


def test_a_failing_registry_costs_only_the_notice(env, monkeypatch, caplog):
    part, listener, _unsub = _listen(env)
    part._notice = RecalNotice(last_trip=T0, ignore_forever=False)
    monkeypatch.setattr(part.host, "spawn", MagicMock())
    with patch(f"{RECAL}.ir.async_get", _broken), caplog.at_level(logging.DEBUG, logger=RECAL):
        part.tick(T0 + timedelta(days=30))
        part.set_ignore_forever(True)
        listener(SimpleNamespace(data={"domain": DOMAIN, "issue_id": ISSUE, "action": "update"}))
    assert "Thermostat recalibration notice tick failed" in caplog.text
    assert "Thermostat recalibration notice update failed" in caplog.text
    assert part._notice.ignore_forever  # the occupant's choice stays


# ---- sensor health ---------------------------------------------------------------------------------------------


def test_the_reasons_others_read_follow_the_sensors(env):
    part = env.coord.sensor_health
    assert (part.outdoor_reason, part.indoor_reason, part.companion_in_use) == (None, None, None)
    env.coord._startup_coalesce_active = True
    part.note_outdoor_sensor("no_reading", "sensor.patio", "weather_service", 50.0)
    assert part.outdoor_reason == "no_reading"  # Settings says so at once, also while the zone starts
    assert part._outdoor.announced is None  # and nothing is announced yet


def test_a_source_that_cannot_be_announced_never_fails_the_sample(env, monkeypatch, caplog):
    part: SensorHealthLive = env.coord.sensor_health
    monkeypatch.setattr(part, "_announce_source", _broken)
    reading = SimpleNamespace(
        known=True,
        fallback_from="sensor.patio_rh",
        fallback_reason="unavailable",
        temp_source="weather.home",
        dp_f=55.0,
    )
    with caplog.at_level(logging.DEBUG, logger=HEALTH):
        part.note_outdoor_dew_point(reading)
    assert "could not announce the outdoor dew-point source" in caplog.text


# ---- learning health -------------------------------------------------------------------------------------------


def _build(observations, config=None):
    return learning_health.build(
        thermal_observations=observations,
        rejections=lambda _type: [],
        model_cache=None,
        config=config or {},
        fan_disabled=False,
    )


def test_learning_health_with_unreadable_stored_values():
    assert not learning_health.is_stretch_end("passive_decay", "damaged")
    health = _build(None)
    assert (health["source_endpoint_count"], health["source_block_ols_count"]) == (0, 0)
    health = _build([{"source": "endpoint"}, "damaged", {"source": "block_ols"}, {"source": "endpoint"}])
    assert (health["source_endpoint_count"], health["source_block_ols_count"]) == (2, 1)
