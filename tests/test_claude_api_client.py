"""The install's AI client (``claude_api.ClaudeAPIClient``) after built-in Claude was removed (Issue #1650).

Occupant view: AI requests go to the occupant's Home Assistant AI Task entity. The client protects the occupant's AI
provider from a stampede (five failures in a row pause AI for five minutes, then one request tests it again), keeps
the daily request limits, remembers its counters across restarts, and says plainly what state it is in. It keeps no
cost, no model and no key.

The AI Task call itself and its error classification are covered in ``test_ai_task_1336.py``.
"""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from homeassistant.exceptions import HomeAssistantError  # noqa: E402

from custom_components.climate_advisor.claude_api import ClaudeAPIClient, ClaudeResponse  # noqa: E402
from custom_components.climate_advisor.const import (  # noqa: E402
    AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS,
    AI_CIRCUIT_BREAKER_THRESHOLD,
    AI_REQUEST_HISTORY_CAP,
)

_GEN = "custom_components.climate_advisor.claude_api._async_ai_task_generate"
_OK = SimpleNamespace(data="a report")


def _client(**config) -> ClaudeAPIClient:
    client = ClaudeAPIClient({"ai_enabled": True, "ai_task_entity": "ai_task.x", **config})
    client.hass = MagicMock()
    return client


def _request(client, *, triggered_by="manual", system="skill: investigator\nSYS"):
    return asyncio.run(client.async_request(system, "CTX", triggered_by=triggered_by))


def _fail(client, times):
    with patch(_GEN, AsyncMock(side_effect=HomeAssistantError("boom"))):
        for _ in range(times):
            _request(client)


class TestCircuitBreaker:
    def test_trips_after_the_threshold_and_then_blocks_without_calling_the_provider(self):
        client = _client()
        _fail(client, AI_CIRCUIT_BREAKER_THRESHOLD)
        assert client.get_status()["circuit_breaker_state"] == "open"
        gen = AsyncMock(return_value=_OK)
        with patch(_GEN, gen):
            resp = _request(client)
        assert resp.circuit_open is True and resp.success is False
        gen.assert_not_awaited()
        # A blocked request is not counted anywhere.
        assert client._total_requests == AI_CIRCUIT_BREAKER_THRESHOLD

    def test_cooldown_lets_one_probe_through_and_a_success_closes_it(self):
        client = _client()
        _fail(client, AI_CIRCUIT_BREAKER_THRESHOLD)
        client._circuit_breaker.opened_at = time.monotonic() - AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS - 1
        with patch(_GEN, AsyncMock(return_value=_OK)):
            resp = _request(client)
        assert resp.success is True
        status = client.get_status()
        assert status["circuit_breaker_state"] == "closed" and status["status"] == "active"

    def test_a_request_that_finds_the_breaker_half_open_goes_through(self):
        client = _client()
        client._circuit_breaker.state = "half_open"
        with patch(_GEN, AsyncMock(return_value=_OK)):
            assert _request(client).success is True
        assert client.get_status()["circuit_breaker_state"] == "closed"

    def test_a_failed_probe_reopens_it(self):
        client = _client()
        _fail(client, AI_CIRCUIT_BREAKER_THRESHOLD)
        client._circuit_breaker.opened_at = time.monotonic() - AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS - 1
        _fail(client, 1)
        assert client.get_status()["circuit_breaker_state"] == "open"

    def test_a_success_resets_the_failure_count(self):
        client = _client()
        _fail(client, AI_CIRCUIT_BREAKER_THRESHOLD - 1)
        with patch(_GEN, AsyncMock(return_value=_OK)):
            _request(client)
        assert client._circuit_breaker.consecutive_failures == 0
        _fail(client, AI_CIRCUIT_BREAKER_THRESHOLD - 1)
        assert client.get_status()["circuit_breaker_state"] == "closed"

    def test_a_config_update_does_not_reset_it(self):
        client = _client()
        _fail(client, AI_CIRCUIT_BREAKER_THRESHOLD)
        client.update_config({"ai_enabled": True, "ai_task_entity": "ai_task.other"})
        assert client.get_status()["circuit_breaker_state"] == "open"
        assert client.get_status()["ai_task_entity"] == "ai_task.other"


class TestDailyLimits:
    def test_manual_limit(self):
        client = _client(ai_manual_requests_per_day=2)
        with patch(_GEN, AsyncMock(return_value=_OK)):
            assert _request(client).success and _request(client).success
            resp = _request(client)
        assert resp.rate_limited is True and resp.success is False

    def test_auto_and_manual_are_counted_separately(self):
        client = _client(ai_auto_requests_per_day=1, ai_manual_requests_per_day=1)
        with patch(_GEN, AsyncMock(return_value=_OK)):
            assert _request(client, triggered_by="auto").success
            assert _request(client, triggered_by="auto").rate_limited is True
            assert _request(client, triggered_by="manual").success
        status = client.get_status()
        assert (status["auto_requests_today"], status["manual_requests_today"]) == (1, 1)

    def test_counters_reset_on_a_new_day(self):
        client = _client(ai_manual_requests_per_day=1)
        with patch(_GEN, AsyncMock(return_value=_OK)):
            _request(client)
            assert _request(client).rate_limited is True
            client._rate_counters.counter_date = date.today() - timedelta(days=1)
            assert _request(client).success is True

    def test_a_limited_request_is_not_recorded(self):
        client = _client(ai_manual_requests_per_day=0)
        _request(client)
        assert client._total_requests == 0 and client.get_request_history() == []


class TestHistoryAndStatus:
    def test_history_is_capped_and_holds_metadata_only(self):
        client = _client(ai_manual_requests_per_day=10_000)
        with patch(_GEN, AsyncMock(return_value=_OK)):
            for _ in range(AI_REQUEST_HISTORY_CAP + 5):
                _request(client)
        history = client.get_request_history()
        assert len(history) == AI_REQUEST_HISTORY_CAP
        assert set(history[-1]) == {"timestamp", "skill_name", "latency_ms", "success", "error"}
        assert history[-1]["skill_name"] == "investigator"
        assert "a report" not in str(history) and "CTX" not in str(history)

    def test_status_disabled_inactive_active_error(self):
        assert ClaudeAPIClient({"ai_enabled": False}).get_status()["status"] == "disabled"
        unattached = ClaudeAPIClient({"ai_enabled": True})
        assert unattached.get_status()["status"] == "inactive"
        client = _client()
        assert client.get_status()["status"] == "active"
        _fail(client, 1)
        assert client.get_status()["status"] == "error"

    def test_status_carries_the_investigator_limit_and_no_cost_model_or_key(self):
        status = _client(ai_investigator_requests_per_day=7, ai_investigator_enabled=True).get_status()
        assert status["investigator_requests_limit"] == 7 and status["investigator_enabled"] is True
        assert not {"model", "provider", "monthly_cost_estimate", "api_key"} & set(status)

    @pytest.mark.parametrize(
        ("prompt", "expected"),
        [
            ("skill: Investigator\nrest", "investigator"),
            ("skill_name:  x_y \n", "x_y"),
            ("skill:\nskill_name: later", "later"),  # an empty name is skipped, the next marker wins
            ("no marker", "unknown"),
        ],
    )
    def test_skill_name_is_read_from_the_prompt(self, prompt, expected):
        assert ClaudeAPIClient._extract_skill_name(prompt) == expected


class TestStreaming:
    async def _collect(self, client, **kwargs):
        return [e async for e in client.async_request_streaming("SYS", "CTX", **kwargs)]

    def test_an_open_breaker_blocks(self):
        client = _client()
        _fail(client, AI_CIRCUIT_BREAKER_THRESHOLD)
        with pytest.raises(RuntimeError, match="Circuit breaker open"):
            asyncio.run(self._collect(client))

    def test_a_reached_limit_blocks(self):
        client = _client(ai_manual_requests_per_day=0)
        with pytest.raises(RuntimeError, match="Rate limit exceeded"):
            asyncio.run(self._collect(client))

    def test_success_counts_against_the_limit_and_closes_the_breaker(self):
        client = _client()
        _fail(client, AI_CIRCUIT_BREAKER_THRESHOLD - 1)
        with patch(_GEN, AsyncMock(return_value=_OK)):
            asyncio.run(self._collect(client, triggered_by="auto"))
        assert client._circuit_breaker.consecutive_failures == 0
        assert client.get_status()["auto_requests_today"] == 1

    def test_repeated_failures_open_the_breaker(self):
        client = _client()
        with patch(_GEN, AsyncMock(side_effect=HomeAssistantError("boom"))):
            for _ in range(AI_CIRCUIT_BREAKER_THRESHOLD):
                with pytest.raises(Exception, match="boom"):
                    asyncio.run(self._collect(client))
        assert client.get_status()["circuit_breaker_state"] == "open"


class TestPersistentStats:
    def test_round_trip(self):
        a = _client()
        with patch(_GEN, AsyncMock(return_value=_OK)):
            _request(a, triggered_by="auto")
            _request(a)
        a.increment_investigator_counter()
        b = _client()
        b.restore_persistent_stats(a.get_persistent_stats())
        assert b.stats_restored is True
        assert b.get_persistent_stats() == a.get_persistent_stats()
        assert not {"monthly_cost", "budget_month"} & set(b.get_persistent_stats())

    def test_old_state_files_with_cost_keys_load_and_the_cost_is_ignored(self):
        client = _client()
        client.restore_persistent_stats(
            {"total_requests": 4, "error_count": 1, "monthly_cost": 12.5, "budget_month": 3, "counter_date": "bad"}
        )
        assert client._total_requests == 4 and client._error_count == 1
        assert client._rate_counters.counter_date == date.today()  # an unreadable date means today
        assert "monthly_cost" not in client.get_persistent_stats()

    def test_empty_state_restores_to_zero(self):
        client = _client()
        client.restore_persistent_stats({})
        assert client.get_persistent_stats()["total_requests"] == 0

    def test_a_restart_after_midnight_resets_the_daily_counters_only(self):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        client = _client()
        client.restore_persistent_stats(
            {"total_requests": 9, "auto_requests_today": 3, "manual_requests_today": 4, "counter_date": yesterday}
        )
        assert client._total_requests == 9
        assert client._rate_counters.auto_requests_today == 0 and client._rate_counters.manual_requests_today == 0

    def test_a_restart_the_same_day_keeps_the_daily_counters(self):
        client = _client()
        client.restore_persistent_stats(
            {"auto_requests_today": 3, "manual_requests_today": 4, "counter_date": date.today().isoformat()}
        )
        assert client._rate_counters.auto_requests_today == 3 and client._rate_counters.manual_requests_today == 4


def test_the_response_has_no_cost_token_or_model_fields():
    assert not {
        "input_tokens",
        "output_tokens",
        "estimated_cost",
        "budget_exceeded",
        "resolved_model",
        "truncated",
    } & set(ClaudeResponse.__dataclass_fields__)
