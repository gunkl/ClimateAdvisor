"""Direct OpenAI-compatible endpoint backend for the AI client and AI settings step.

Occupant story: a local server (Splash, Ollama, LM Studio) answers ``POST /v1/chat/completions``
with no Home Assistant conversation/AI integration configured at all. The AI settings step offers
it as a second backend next to Home Assistant AI Task (still the default), and the shared client
routes through the same circuit breaker, daily limits and request history.
"""

from __future__ import annotations

import asyncio
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor.claude_api import (  # noqa: E402
    ClaudeAPIClient,
    async_validate_openai_endpoint,
)
from custom_components.climate_advisor.const import (  # noqa: E402
    AI_BACKEND_OPENAI_COMPATIBLE,
    AI_CIRCUIT_BREAKER_THRESHOLD,
    CONF_AI_BACKEND,
    CONF_AI_ENDPOINT_API_KEY,
    CONF_AI_ENDPOINT_MAX_TOKENS,
    CONF_AI_ENDPOINT_MODEL,
    CONF_AI_ENDPOINT_URL,
    DEFAULT_AI_ENDPOINT_MAX_TOKENS,
)

_GEN = "custom_components.climate_advisor.claude_api._async_ai_task_generate"
_BASE = "http://10.0.0.133:8000/v1"
_MODEL = "muse-glimmer-1.5-30b"


def _ctx(resp):
    """What ``session.post(...)`` returns for ``async with``."""
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


class FakeSession:
    """Records calls; each ``post``/``get`` returns the canned response in order."""

    def __init__(self, post_responses=None, get_responses=None):
        self.posts: list[tuple] = []
        self.gets: list[tuple] = []
        self._post_responses = list(post_responses or [])
        self._get_responses = list(get_responses or [])

    def _next(self, queue, kind):
        resp = queue.pop(0) if queue else MagicMock(status=200)
        resp.json = AsyncMock(return_value=getattr(resp, "_payload", {}))
        return _ctx(resp)

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return self._next(self._post_responses, "post")

    def get(self, url, **kwargs):
        self.gets.append((url, kwargs))
        return self._next(self._get_responses, "get")


def _resp(status=200, payload=None):
    resp = MagicMock(status=status)
    resp._payload = payload or {}
    resp.json = AsyncMock(return_value=payload or {})
    return resp


def _install_session(monkeypatch, session):
    module = types.ModuleType("homeassistant.helpers.aiohttp_client")
    module.async_get_clientsession = lambda hass: session
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.aiohttp_client", module)


def _endpoint_client(monkeypatch, session, **overrides):
    config = {
        "ai_enabled": True,
        CONF_AI_BACKEND: AI_BACKEND_OPENAI_COMPATIBLE,
        CONF_AI_ENDPOINT_URL: _BASE,
        CONF_AI_ENDPOINT_MODEL: _MODEL,
    }
    config.update(overrides)
    client = ClaudeAPIClient(config)
    client.hass = MagicMock()
    _install_session(monkeypatch, session)
    return client


def _request(client, **kwargs):
    return asyncio.run(client.async_request("skill: investigator\nSYS", "CTX", **kwargs))


class TestEndpointCall:
    def test_success_uses_content_and_sends_no_auth_without_a_key(self, monkeypatch):
        session = FakeSession(
            post_responses=[
                _resp(200, {"choices": [{"message": {"content": "## report", "reasoning_content": "think"}}]})
            ]
        )
        client = _endpoint_client(monkeypatch, session)
        resp = _request(client)
        assert resp.success and resp.content == "## report"
        url, kwargs = session.posts[0]
        assert url == f"{_BASE}/chat/completions"
        assert kwargs["headers"] == {}
        assert kwargs["json"]["model"] == _MODEL
        assert kwargs["json"]["max_tokens"] == DEFAULT_AI_ENDPOINT_MAX_TOKENS
        assert kwargs["json"]["messages"] == [
            {"role": "system", "content": "skill: investigator\nSYS"},
            {"role": "user", "content": "CTX"},
        ]
        # The shared guards counted it.
        assert client.get_status()["manual_requests_today"] == 1
        assert client.get_request_history()[-1]["success"] is True

    def test_reasoning_only_reply_falls_back_to_reasoning_content(self, monkeypatch):
        session = FakeSession(
            post_responses=[
                _resp(200, {"choices": [{"message": {"content": "", "reasoning_content": "only thinking"}}]})
            ]
        )
        client = _endpoint_client(monkeypatch, session)
        resp = _request(client)
        assert resp.success and resp.content == "only thinking"

    def test_empty_content_and_no_reasoning_is_a_failure(self, monkeypatch):
        session = FakeSession(
            post_responses=[_resp(200, {"choices": [{"message": {"content": "", "reasoning_content": ""}}]})]
        )
        client = _endpoint_client(monkeypatch, session)
        resp = _request(client)
        assert not resp.success and "empty reply" in resp.error

    def test_http_error_is_a_failure(self, monkeypatch):
        session = FakeSession(post_responses=[_resp(500, {"error": {"message": "boom"}})])
        client = _endpoint_client(monkeypatch, session)
        resp = _request(client)
        assert not resp.success and "HTTP 500" in resp.error
        assert client._circuit_breaker.consecutive_failures == 1

    def test_api_key_is_sent_as_bearer_only_when_set(self, monkeypatch):
        session = FakeSession(post_responses=[_resp(200, {"choices": [{"message": {"content": "ok"}}]})])
        client = _endpoint_client(monkeypatch, session, **{CONF_AI_ENDPOINT_API_KEY: "secret-key"})
        assert _request(client).success
        assert session.posts[0][1]["headers"] == {"Authorization": "Bearer secret-key"}

    def test_configured_max_tokens_and_missing_url_or_model(self, monkeypatch):
        session = FakeSession(post_responses=[_resp(200, {"choices": [{"message": {"content": "ok"}}]})])
        client = _endpoint_client(monkeypatch, session, **{CONF_AI_ENDPOINT_MAX_TOKENS: 4096})
        assert _request(client).success
        assert session.posts[0][1]["json"]["max_tokens"] == 4096

        no_model = _endpoint_client(monkeypatch, session, **{CONF_AI_ENDPOINT_MODEL: ""})
        resp = _request(no_model)
        assert not resp.success and "not configured" in resp.error
        assert len(session.posts) == 1  # no second HTTP call

    def test_endpoint_failures_open_the_circuit_breaker(self, monkeypatch):
        session = FakeSession(post_responses=[_resp(503) for _ in range(AI_CIRCUIT_BREAKER_THRESHOLD)])
        client = _endpoint_client(monkeypatch, session)
        for _ in range(AI_CIRCUIT_BREAKER_THRESHOLD):
            assert not _request(client).success
        assert client.get_status()["circuit_breaker_state"] == "open"
        assert _request(client).circuit_open is True


class TestHaAiTaskUnchanged:
    def test_no_backend_key_still_uses_ai_task(self):
        client = ClaudeAPIClient({"ai_enabled": True, "ai_task_entity": "ai_task.x"})
        client.hass = MagicMock()
        with patch(_GEN, AsyncMock(return_value=SimpleNamespace(data="a report"))):
            resp = asyncio.run(client.async_request("SYS", "CTX"))
        assert resp.success and resp.content == "a report"
        assert client.ai_backend == "ha_ai_task"

    def test_endpoint_backend_does_not_touch_ai_task(self, monkeypatch):
        session = FakeSession(post_responses=[_resp(200, {"choices": [{"message": {"content": "direct"}}]})])
        client = _endpoint_client(monkeypatch, session)
        with patch(_GEN, AsyncMock(side_effect=AssertionError("ai_task must not be called"))):
            assert _request(client).content == "direct"


class TestValidateEndpoint:
    def test_models_listing_with_the_model_validates(self, monkeypatch):
        session = FakeSession(get_responses=[_resp(200, {"data": [{"id": "other"}, {"id": _MODEL}]})])
        _install_session(monkeypatch, session)
        ok, err = asyncio.run(async_validate_openai_endpoint(MagicMock(), base_url=_BASE, model=_MODEL, api_key=""))
        assert (ok, err) == (True, "")
        assert session.gets[0][0] == f"{_BASE}/models"

    def test_unlisted_model_is_reported(self, monkeypatch):
        session = FakeSession(get_responses=[_resp(200, {"data": [{"id": "other"}]})])
        _install_session(monkeypatch, session)
        ok, err = asyncio.run(async_validate_openai_endpoint(MagicMock(), base_url=_BASE, model=_MODEL))
        assert (ok, err) == (False, "ai_endpoint_model_not_found")

    def test_missing_model_listing_falls_back_to_a_chat_ping(self, monkeypatch):
        session = FakeSession(
            get_responses=[_resp(404)],
            post_responses=[_resp(200, {"choices": [{"message": {"content": "ok"}}]})],
        )
        _install_session(monkeypatch, session)
        ok, err = asyncio.run(async_validate_openai_endpoint(MagicMock(), base_url=_BASE, model=_MODEL))
        assert (ok, err) == (True, "")
        assert session.posts[0][0] == f"{_BASE}/chat/completions"


class TestConfigFlowEndpoint:
    def _submit(self, **overrides):
        values = {
            "ai_enabled": True,
            "ai_auto_requests_per_day": 5,
            "ai_manual_requests_per_day": 20,
            "ai_investigator_enabled": True,
            "ai_investigator_requests_per_day": 3,
            CONF_AI_BACKEND: AI_BACKEND_OPENAI_COMPATIBLE,
            CONF_AI_ENDPOINT_URL: _BASE,
            CONF_AI_ENDPOINT_MODEL: _MODEL,
            CONF_AI_ENDPOINT_MAX_TOKENS: 8192,
        }
        values.update(overrides)
        return values

    def test_form_offers_the_backend_and_endpoint_fields(self):
        from tests.test_config_flow import _make_options_flow

        flow, _ = _make_options_flow({})
        result = asyncio.run(flow.async_step_ai_settings(None))
        assert result["step_id"] == "ai_settings"
        keys = {str(k) for k in result["data_schema"].schema}
        assert {
            "ai_backend",
            "ai_endpoint_url",
            "ai_endpoint_model",
            "ai_endpoint_api_key",
            "ai_endpoint_max_tokens",
        } <= keys

    def test_saving_endpoint_backend_validates_then_saves(self, monkeypatch):
        from tests.test_config_flow import _make_options_flow

        flow, _ = _make_options_flow({})
        with patch(
            "custom_components.climate_advisor.claude_api.async_validate_openai_endpoint",
            AsyncMock(return_value=(True, "")),
        ):
            result = asyncio.run(flow.async_step_ai_settings(self._submit()))
        assert result["type"] == "menu"
        data = flow.config_entry.data
        assert data[CONF_AI_BACKEND] == AI_BACKEND_OPENAI_COMPATIBLE
        assert data[CONF_AI_ENDPOINT_URL] == _BASE and data[CONF_AI_ENDPOINT_MODEL] == _MODEL
        assert data[CONF_AI_ENDPOINT_MAX_TOKENS] == 8192

    def test_failed_validation_reshows_the_form_with_an_error(self, monkeypatch):
        from tests.test_config_flow import _make_options_flow

        flow, _ = _make_options_flow({})
        with patch(
            "custom_components.climate_advisor.claude_api.async_validate_openai_endpoint",
            AsyncMock(return_value=(False, "ai_endpoint_unreachable")),
        ):
            result = asyncio.run(flow.async_step_ai_settings(self._submit()))
        assert result["type"] == "form" and result["step_id"] == "ai_settings"
        assert result["errors"] == {CONF_AI_ENDPOINT_URL: "ai_endpoint_unreachable"}
        assert CONF_AI_ENDPOINT_URL not in flow.config_entry.data

    def test_ha_ai_task_save_skips_endpoint_validation(self, monkeypatch):
        from tests.test_config_flow import _make_options_flow

        flow, _ = _make_options_flow({})
        with patch(
            "custom_components.climate_advisor.claude_api.async_validate_openai_endpoint",
            AsyncMock(side_effect=AssertionError("no endpoint check for ai_task")),
        ):
            result = asyncio.run(flow.async_step_ai_settings(self._submit(**{CONF_AI_BACKEND: "ha_ai_task"})))
        assert result["type"] == "menu"
        assert flow.config_entry.data[CONF_AI_BACKEND] == "ha_ai_task"


class TestSharedKeys:
    def test_endpoint_keys_are_install_wide(self):
        from custom_components.climate_advisor.ai_settings_sync import AI_SHARED_KEYS, extract_ai_values, provider_of

        for key in (
            CONF_AI_BACKEND,
            CONF_AI_ENDPOINT_URL,
            CONF_AI_ENDPOINT_MODEL,
            CONF_AI_ENDPOINT_API_KEY,
            CONF_AI_ENDPOINT_MAX_TOKENS,
        ):
            assert key in AI_SHARED_KEYS
        values = {key: "x" for key in AI_SHARED_KEYS}
        assert extract_ai_values(values) == values
        assert provider_of({CONF_AI_BACKEND: AI_BACKEND_OPENAI_COMPATIBLE}) == AI_BACKEND_OPENAI_COMPATIBLE
        assert provider_of({}) == "ha_ai_task"
