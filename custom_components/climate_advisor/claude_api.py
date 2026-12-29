"""Centralized AI client for Climate Advisor.

Every request goes through Home Assistant AI Task (Issue #1336): any AI integration the occupant set up in
Home Assistant. The built-in Anthropic client was removed in 0.9.101 (Issue #1650). This module keeps the
resilience guards around the call: the circuit breaker, the daily request limits and the request history.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import re
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .const import (
    AI_BACKEND_OPENAI_COMPATIBLE,
    AI_BACKENDS,
    AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS,
    AI_CIRCUIT_BREAKER_THRESHOLD,
    AI_ENDPOINT_PING_MAX_TOKENS,
    AI_ENDPOINT_TIMEOUT_SECONDS,
    AI_ERROR_CONTEXT_LIMIT,
    AI_ERROR_NO_ENTITY,
    AI_ERROR_OUTPUT_LIMIT,
    AI_ERROR_PROVIDER,
    AI_REQUEST_HISTORY_CAP,
    AI_TASK_NAME,
    AI_TASK_TIMEOUT_SECONDS,
    CONF_AI_AUTO_REQUESTS_PER_DAY,
    CONF_AI_BACKEND,
    CONF_AI_ENABLED,
    CONF_AI_ENDPOINT_API_KEY,
    CONF_AI_ENDPOINT_MAX_TOKENS,
    CONF_AI_ENDPOINT_MODEL,
    CONF_AI_ENDPOINT_URL,
    CONF_AI_INVESTIGATOR_ENABLED,
    CONF_AI_INVESTIGATOR_RPD,
    CONF_AI_MANUAL_REQUESTS_PER_DAY,
    CONF_AI_TASK_ENTITY,
    DEFAULT_AI_AUTO_REQUESTS_PER_DAY,
    DEFAULT_AI_BACKEND,
    DEFAULT_AI_ENDPOINT_MAX_TOKENS,
    DEFAULT_AI_INVESTIGATOR_ENABLED,
    DEFAULT_AI_INVESTIGATOR_RPD,
    DEFAULT_AI_MANUAL_REQUESTS_PER_DAY,
)

_LOGGER = logging.getLogger(__name__)

# Issue #1341 (D9): the occupant-facing sections of an AI report are written in the Home Assistant language. The
# prompt itself and every context section stay English (render_en); only this instruction names the output language.
# `## SECTION` headers stay English: parse_investigation_response() splits on them.
# Issue #1657: any language HA supports, not only the shipped ones. The instruction always carries the language
# code; these names are added for the shipped languages, as a plain-English hint for the model.
OUTPUT_LANGUAGE_NAMES: dict[str, str] = {
    "fr": "French",
    "es": "Spanish",
    "de": "German",
    "nl": "Dutch",
    "ja": "Japanese",
    "pt": "Portuguese",
    "it": "Italian",
    "pl": "Polish",
    "uk": "Ukrainian",
    "ko": "Korean",
    "hi": "Hindi",
    "ar": "Arabic",
    "ru": "Russian",
    "zh-Hans": "Simplified Chinese",
    "zh-Hant": "Traditional Chinese (Taiwan)",
    "tr": "Turkish",
}


def output_language_instruction(language: str | None) -> str:
    """The "answer in <language>" instruction for a language code, or "" for English (any region) / no code.

    English adds nothing, so the English prompt (and every English-asserting test) is byte-identical.
    """
    code = (language or "").strip()
    if not code or code.split("-")[0].lower() == "en":
        return ""
    name = OUTPUT_LANGUAGE_NAMES.get(code)
    target = f"{name} (language code {code})" if name else f"the language with code {code}"
    return (
        f"=== OUTPUT LANGUAGE ===\n"
        f"  Write the occupant-facing text of every section of your report in {target}.\n"
        f"  Keep the section headers (## prefix) exactly as listed in English: they are parsed by exact match.\n"
        f"  Keep [source: ..., value: ...] citations, entity ids, field names, numbers and quoted log records"
        f" verbatim.\n"
    )


# Circuit breaker states
_CB_CLOSED = "closed"
_CB_OPEN = "open"
_CB_HALF_OPEN = "half_open"


@dataclass
class ClaudeResponse:
    """The outcome of one AI request (the class keeps its pre-0.9.101 name; every request is an AI Task one)."""

    success: bool
    content: str  # response text (empty on failure)
    latency_ms: float
    error: str | None = None
    rate_limited: bool = False
    circuit_open: bool = False
    error_code: str | None = None  # Issue #1336: a stable AI_ERROR_* code the occupant is told about


# Provider error text (a third-party integration's exception message) is stored in the request history and shown in
# reports and GitHub issue bodies, so it is cleaned once, here, before it goes anywhere: URLs and key-looking strings
# are removed, whitespace is collapsed and the length is capped.
AI_ERROR_TEXT_MAX_CHARS = 300
_ERROR_URL_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)
_ERROR_SECRET_PATTERNS = (
    r"\b[Bb]earer\s+\S+",  # an Authorization header value
    r"\b(?:sk|pk|rk|ghp|gho|ghu|ghs|ghr|github_pat|xox[a-z])[-_][A-Za-z0-9_-]{6,}",  # a provider key prefix
)
_ERROR_SECRET_RE = re.compile("|".join(_ERROR_SECRET_PATTERNS))
# "api_key: abc", "client_secret=abc", "access_token=abc", 'password="two words"': the value is removed whatever its
# length or shape. A prefix joined by "_" or "-" counts ("x_api_key"); "max_tokens: 4096" does not ("tokens").
_ERROR_KEYVALUE_RE = re.compile(
    r"\b(\w*?(?:api[_-]?key|key|token|secret|password|authorization))(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)
# Any long token with both a letter and a digit (a key of an unknown shape) ...
_ERROR_LONG_TOKEN_RE = re.compile(r"(?=[A-Za-z0-9_.-]*\d)(?=[A-Za-z0-9_.-]*[A-Za-z])[A-Za-z0-9_.-]{24,}")
# ... unless it is a Home Assistant entity id (``ai_task.openai_conversation_gpt4o_mini``), which the occupant needs.
_ENTITY_ID_RE = re.compile(r"[a-z_]+\.[a-z0-9_]+")


def _redact_long_token(match: re.Match[str]) -> str:
    token = match.group(0)
    return token if _ENTITY_ID_RE.fullmatch(token) else "[redacted]"


def sanitize_provider_error(text: object) -> str:
    """Provider error text made safe to store and show: no URLs, no key-looking strings, one line, capped."""
    cleaned = _ERROR_URL_RE.sub("[url]", str(text))
    cleaned = _ERROR_SECRET_RE.sub("[redacted]", cleaned)
    cleaned = _ERROR_KEYVALUE_RE.sub(r"\1\2[redacted]", cleaned)
    cleaned = _ERROR_LONG_TOKEN_RE.sub(_redact_long_token, cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > AI_ERROR_TEXT_MAX_CHARS:
        cleaned = cleaned[: AI_ERROR_TEXT_MAX_CHARS - 1] + "\u2026"
    return cleaned


class AIProviderError(RuntimeError):
    """A failed AI request that carries a stable ``AI_ERROR_*`` code (Issue #1336).

    Raised by ``async_request_streaming()`` on the AI Task path so the streaming caller can put the code on its
    SSE error event. ``str(exc)`` is the plain-English error.
    """

    def __init__(self, message: str, error_code: str | None) -> None:
        super().__init__(message)
        self.error_code = error_code


# Issue #1336: how HA's AI integrations report a reply that hit a limit (HA 2026.10.4 source).
# Anthropic raises HomeAssistantError(translation_key=...); OpenAI raises plain text.
_OUTPUT_LIMIT_KEYS = frozenset({"response_max_tokens"})
_CONTEXT_LIMIT_KEYS = frozenset({"response_context_window_exceeded"})
_OUTPUT_LIMIT_TEXT = ("max output tokens", "response_max_tokens")
_CONTEXT_LIMIT_TEXT = ("response_context_window_exceeded",)
_NO_ENTITY_KEYS = frozenset({"no_entity"})
_NO_ENTITY_TEXT = "no entity_id provided and no preferred entity set"


def classify_ai_task_error(exc: BaseException) -> str:
    """Map an AI Task failure to the ``AI_ERROR_*`` code the occupant is shown (Issue #1336).

    Reads the HomeAssistantError translation key first, then the message. ``ai_task`` not set up at all
    (a ``KeyError`` on its hass.data, or no ``ai_task`` package) means there is no AI Task entity to use.
    Anything else, a timeout included, is a provider error.
    """
    key = str(getattr(exc, "translation_key", None) or "")
    text = str(exc).lower()
    if key in _OUTPUT_LIMIT_KEYS or any(t in text for t in _OUTPUT_LIMIT_TEXT):
        return AI_ERROR_OUTPUT_LIMIT
    if key in _CONTEXT_LIMIT_KEYS or any(t in text for t in _CONTEXT_LIMIT_TEXT):
        return AI_ERROR_CONTEXT_LIMIT
    if key in _NO_ENTITY_KEYS or _NO_ENTITY_TEXT in text or isinstance(exc, (KeyError, ImportError)):
        return AI_ERROR_NO_ENTITY
    return AI_ERROR_PROVIDER


async def _async_ai_task_generate(hass: Any, *, entity_id: str | None, instructions: str) -> Any:
    """Call ``ai_task.async_generate_data`` (the approved HA Boundary Rule exception, Issue #1336).

    Imported here, not at module level, so an install without ``ai_task`` still loads Climate Advisor.
    """
    from homeassistant.components import ai_task  # noqa: PLC0415

    return await ai_task.async_generate_data(
        hass,
        task_name=AI_TASK_NAME,
        entity_id=entity_id,
        instructions=instructions,
    )


def endpoint_chat_url(base_url: str) -> str:
    """``{base}/chat/completions`` for a base URL given with or without a trailing ``/v1`` slash."""
    return base_url.strip().rstrip("/") + "/chat/completions"


def endpoint_models_url(base_url: str) -> str:
    """``{base}/models`` for a base URL given with or without a trailing slash."""
    return base_url.strip().rstrip("/") + "/models"


def _endpoint_headers(api_key: str) -> dict[str, str]:
    """Auth only when a key is set; local servers (Splash/Ollama/LM Studio) usually need none."""
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _extract_choice_text(payload: Any) -> tuple[str, bool]:
    """``(text, reasoning_only)`` from a chat-completions reply.

    ``content`` wins. A reasoning model may spend its whole budget thinking and return only
    ``reasoning_content`` (or an empty ``content``); fall back to it so the reply is not lost,
    and report that case so the caller can tell a reasoning-only reply from a normal one.
    """
    try:
        message = payload["choices"][0]["message"]
    except KeyError, IndexError, TypeError:
        return "", False
    if not isinstance(message, dict):
        return "", False
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content, False
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip():
        return reasoning, True
    return "", False


def _endpoint_error_text(payload: Any) -> str:
    """The ``error.message`` of a chat-completions reply, or "" when there is none."""
    try:
        error = payload["error"]
    except KeyError, TypeError:
        return ""
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    return ""


def _client_timeout(seconds: float) -> Any:
    """``aiohttp.ClientTimeout(total=seconds)``, or None when aiohttp is not installed (stub tier)."""
    try:
        import aiohttp  # noqa: PLC0415

        return aiohttp.ClientTimeout(total=seconds)
    except ImportError:
        return None


async def async_validate_openai_endpoint(
    hass: Any, *, base_url: str, model: str, api_key: str = ""
) -> tuple[bool, str]:
    """Check a direct endpoint from the config flow: ``(ok, error_key)``.

    GET ``{base}/models`` first; when the model is listed, done. When the listing is
    unreadable or omits the model, fall back to a tiny chat ping so servers without a
    usable ``/models`` still validate. Never raises.
    """
    if not base_url.strip() or not model.strip():
        return False, "ai_endpoint_missing"
    try:
        from homeassistant.helpers.aiohttp_client import async_get_clientsession  # noqa: PLC0415
    except ImportError:
        return False, "ai_endpoint_unreachable"
    session = async_get_clientsession(hass)
    headers = _endpoint_headers(api_key)
    try:
        async with asyncio.timeout(AI_ENDPOINT_TIMEOUT_SECONDS):
            async with session.get(endpoint_models_url(base_url), headers=headers, timeout=_client_timeout(15)) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    ids = {entry.get("id") for entry in payload.get("data", []) if isinstance(entry, dict)}
                    if model in ids:
                        return True, ""
                    if ids:
                        return False, "ai_endpoint_model_not_found"
                elif resp.status == 401:
                    return False, "ai_endpoint_auth_failed"
            async with session.post(
                endpoint_chat_url(base_url),
                headers=headers,
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "Reply with the word ok."}],
                    "max_tokens": AI_ENDPOINT_PING_MAX_TOKENS,
                },
                timeout=_client_timeout(15),
            ) as resp:
                if resp.status != 200:
                    return False, "ai_endpoint_http_error"
                text, _ = _extract_choice_text(await resp.json())
                return (bool(text.strip()), "" if text.strip() else "ai_endpoint_empty_reply")
    except Exception:  # noqa: BLE001 - any transport failure is "unreachable" to the occupant
        _LOGGER.info("Direct endpoint validation: no answer from %s", endpoint_models_url(base_url))
        return False, "ai_endpoint_unreachable"


@dataclass
class _CircuitBreaker:
    """Simple circuit breaker for provider resilience."""

    state: str = _CB_CLOSED
    consecutive_failures: int = 0
    opened_at: float = 0.0


@dataclass
class _RateLimitCounters:
    """Daily request counters, one per trigger type."""

    auto_requests_today: int = 0
    manual_requests_today: int = 0
    counter_date: date = field(default_factory=date.today)


class ClaudeAPIClient:
    """The install-wide AI client: Home Assistant AI Task with a circuit breaker and daily request limits."""

    def __init__(self, config: dict[str, Any]) -> None:
        """Initialize the client.

        Args:
            config: HA config entry data dict containing CONF_AI_* values.

        """
        self._config = config
        # The AI Task call needs Home Assistant; set by the coordinator that attaches the (install-wide, shared)
        # client.
        self.hass: Any = None
        # The client is shared by every zone, and every zone's state file carries its stats; only the first zone to
        # restore them applies them (they are the same install-wide counters).
        self.stats_restored: bool = False

        self.request_history: deque[dict[str, Any]] = deque(maxlen=AI_REQUEST_HISTORY_CAP)
        self._circuit_breaker = _CircuitBreaker()
        self._rate_counters = _RateLimitCounters()
        self._total_requests: int = 0
        self._error_count: int = 0
        self._last_request_time: float | None = None
        self._investigator_requests_today: int = 0
        self._investigator_requests_date: str = ""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def ai_task_entity(self) -> str:
        """The chosen AI Task entity, or "" for Home Assistant's preferred one."""
        return str(self._config.get(CONF_AI_TASK_ENTITY) or "")

    @property
    def ai_backend(self) -> str:
        """The configured backend: ``ha_ai_task`` (default, also for missing/unknown) or ``openai_compatible``."""
        backend = self._config.get(CONF_AI_BACKEND)
        return str(backend) if backend in AI_BACKENDS else DEFAULT_AI_BACKEND

    @property
    def endpoint_url(self) -> str:
        return str(self._config.get(CONF_AI_ENDPOINT_URL) or "").strip()

    @property
    def endpoint_model(self) -> str:
        return str(self._config.get(CONF_AI_ENDPOINT_MODEL) or "").strip()

    @property
    def endpoint_api_key(self) -> str:
        return str(self._config.get(CONF_AI_ENDPOINT_API_KEY) or "").strip()

    @property
    def endpoint_max_tokens(self) -> int:
        try:
            value = int(self._config.get(CONF_AI_ENDPOINT_MAX_TOKENS, DEFAULT_AI_ENDPOINT_MAX_TOKENS))
        except TypeError, ValueError:
            return DEFAULT_AI_ENDPOINT_MAX_TOKENS
        return value if value > 0 else DEFAULT_AI_ENDPOINT_MAX_TOKENS

    async def _async_dispatch_call(self, system_prompt: str, user_message: str) -> ClaudeResponse:
        """One AI request on the configured backend, through the same guards as the ai_task path."""
        if self.ai_backend == AI_BACKEND_OPENAI_COMPATIBLE:
            return await self._async_endpoint_call(system_prompt, user_message)
        return await self._async_ai_task_call(system_prompt, user_message)

    async def async_request(
        self,
        system_prompt: str,
        user_message: str,
        *,
        triggered_by: str = "manual",
    ) -> ClaudeResponse:
        """Send one request through AI Task with the resilience guards. Never raises.

        There is no retry: a provider that fails at its output limit fails the same way again, and ai_task has no
        timeout of its own, so each attempt can take up to AI_TASK_TIMEOUT_SECONDS.

        Args:
            system_prompt: System-level instructions for the model.
            user_message: The context.
            triggered_by: "manual" (user-initiated) or "auto" (scheduled/automated).

        Returns:
            ClaudeResponse with result or failure metadata.

        """
        self._reset_daily_counters_if_needed()

        if not self._check_circuit_breaker():
            _LOGGER.warning("AI circuit breaker is open; skipping request")
            return ClaudeResponse(
                success=False, content="", latency_ms=0.0, error="Circuit breaker open", circuit_open=True
            )

        if not self._check_rate_limit(triggered_by):
            _LOGGER.warning("Daily %s request limit reached; skipping AI call", triggered_by)
            return ClaudeResponse(
                success=False, content="", latency_ms=0.0, error="Rate limit exceeded", rate_limited=True
            )

        response = await self._async_dispatch_call(system_prompt, user_message)
        if response.success:
            self._record_success(triggered_by)
        else:
            self._record_failure()
        self._record_history(system_prompt, response.latency_ms, response.success, response.error)
        return response

    def _record_success(self, triggered_by: str) -> None:
        """Close the breaker and count the request against its daily limit."""
        self._circuit_breaker.consecutive_failures = 0
        if self._circuit_breaker.state != _CB_CLOSED:
            _LOGGER.info("Circuit breaker reset to closed after successful request")
        self._circuit_breaker.state = _CB_CLOSED
        if triggered_by == "auto":
            self._rate_counters.auto_requests_today += 1
        else:
            self._rate_counters.manual_requests_today += 1

    def _record_failure(self) -> None:
        """Count a failed request on the circuit breaker."""
        self._circuit_breaker.consecutive_failures += 1
        self._error_count += 1
        if self._circuit_breaker.consecutive_failures >= AI_CIRCUIT_BREAKER_THRESHOLD:
            self._circuit_breaker.state = _CB_OPEN
            self._circuit_breaker.opened_at = time.monotonic()
            _LOGGER.error(
                "Circuit breaker opened after %d consecutive failures",
                self._circuit_breaker.consecutive_failures,
            )

    def _record_history(self, system_prompt: str, latency_ms: float, success: bool, error: str | None) -> None:
        """Count the request and append one metadata-only record (no content) to the request history."""
        self._total_requests += 1
        self._last_request_time = time.time()
        self.request_history.append(
            {
                "timestamp": self._last_request_time,
                "skill_name": self._extract_skill_name(system_prompt),
                "latency_ms": latency_ms,
                "success": success,
                "error": error,
            }
        )

    async def _async_ai_task_call(self, system_prompt: str, user_message: str) -> ClaudeResponse:
        """One Home Assistant AI Task request (Issue #1336). Never raises.

        The instructions are the system prompt, a blank line, then the context (AI Task has no separate system
        prompt for callers).
        """
        start_time = time.monotonic()
        entity_id = self.ai_task_entity or None
        skill_name = self._extract_skill_name(system_prompt)

        def _failure(error: str, code: str) -> ClaudeResponse:
            return ClaudeResponse(
                success=False,
                content="",
                latency_ms=(time.monotonic() - start_time) * 1000.0,
                error=error,
                error_code=code,
            )

        if self.hass is None:
            _LOGGER.warning("AI Task request skipped: client not attached to Home Assistant skill=%s", skill_name)
            return _failure("AI Task client is not attached to Home Assistant", AI_ERROR_PROVIDER)

        _LOGGER.debug(
            "AI Task request: skill=%s entity=%s instructions_chars=%d",
            skill_name,
            entity_id or "preferred",
            len(system_prompt) + len(user_message),
        )
        try:
            async with asyncio.timeout(AI_TASK_TIMEOUT_SECONDS):
                result = await _async_ai_task_generate(
                    self.hass,
                    entity_id=entity_id,
                    instructions=system_prompt + "\n\n" + user_message,
                )
        except Exception as exc:  # noqa: BLE001 - every provider failure goes to the breaker and the fallback
            code = classify_ai_task_error(exc)
            if isinstance(exc, TimeoutError):
                error = f"AI Task timed out after {AI_TASK_TIMEOUT_SECONDS} s"
            else:
                error = f"AI Task error: {sanitize_provider_error(exc)}"
            _LOGGER.warning(
                "AI Task request failed: skill=%s entity=%s error_code=%s error=%s",
                skill_name,
                entity_id or "preferred",
                code,
                error,
            )
            return _failure(error, code)

        data = getattr(result, "data", None)
        text = data if isinstance(data, str) else ("" if data is None else str(data))
        latency_ms = (time.monotonic() - start_time) * 1000.0
        if not text.strip():
            _LOGGER.warning(
                "AI Task request failed: empty reply skill=%s entity=%s",
                skill_name,
                entity_id or "preferred",
            )
            return _failure("AI Task returned an empty reply", AI_ERROR_PROVIDER)

        _LOGGER.debug(
            "AI Task response finished: skill=%s chars=%d latency_ms=%.0f",
            skill_name,
            len(text),
            latency_ms,
        )
        return ClaudeResponse(
            success=True,
            content=text,
            latency_ms=latency_ms,
        )

    async def _async_endpoint_call(self, system_prompt: str, user_message: str) -> ClaudeResponse:
        """One direct OpenAI-compatible request (Splash/Ollama/LM Studio). Never raises.

        Uses HA's shared aiohttp session, so the request leaves with the rest of HA's
        HTTP traffic. The reply's ``choices[0].message.content`` is the answer; a
        reasoning model that spent its budget thinking returns only
        ``reasoning_content``, which is used instead (and logged). Auth is sent only
        when a key is configured.
        """
        start_time = time.monotonic()
        skill_name = self._extract_skill_name(system_prompt)

        def _failure(error: str, code: str = AI_ERROR_PROVIDER) -> ClaudeResponse:
            return ClaudeResponse(
                success=False,
                content="",
                latency_ms=(time.monotonic() - start_time) * 1000.0,
                error=error,
                error_code=code,
            )

        if self.hass is None:
            return _failure("Direct endpoint client is not attached to Home Assistant")
        if not self.endpoint_url or not self.endpoint_model:
            return _failure("Direct endpoint is not configured (base URL and model are required)")

        _LOGGER.debug(
            "Direct endpoint request: skill=%s model=%s url=%s max_tokens=%d",
            skill_name,
            self.endpoint_model,
            endpoint_chat_url(self.endpoint_url),
            self.endpoint_max_tokens,
        )
        try:
            from homeassistant.helpers.aiohttp_client import async_get_clientsession  # noqa: PLC0415

            async with asyncio.timeout(AI_ENDPOINT_TIMEOUT_SECONDS):
                async with async_get_clientsession(self.hass).post(
                    endpoint_chat_url(self.endpoint_url),
                    headers=_endpoint_headers(self.endpoint_api_key),
                    json={
                        "model": self.endpoint_model,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_message},
                        ],
                        "max_tokens": self.endpoint_max_tokens,
                    },
                    timeout=_client_timeout(AI_ENDPOINT_TIMEOUT_SECONDS),
                ) as resp:
                    status = resp.status
                    payload = await resp.json() if status == 200 else None
        except TimeoutError:
            _LOGGER.warning("Direct endpoint timed out: skill=%s model=%s", skill_name, self.endpoint_model)
            return _failure(f"Direct endpoint timed out after {AI_ENDPOINT_TIMEOUT_SECONDS} s")
        except Exception as exc:  # noqa: BLE001 - transport / JSON failures go to the breaker
            _LOGGER.warning(
                "Direct endpoint request failed: skill=%s model=%s error=%s",
                skill_name,
                self.endpoint_model,
                sanitize_provider_error(exc),
            )
            return _failure(f"Direct endpoint error: {sanitize_provider_error(exc)}")

        if status != 200:
            _LOGGER.warning("Direct endpoint HTTP %s: skill=%s model=%s", status, skill_name, self.endpoint_model)
            return _failure(f"Direct endpoint returned HTTP {status}")
        text, reasoning_only = _extract_choice_text(payload)
        if not text.strip():
            detail = _endpoint_error_text(payload)
            _LOGGER.warning(
                "Direct endpoint returned an empty reply: skill=%s model=%s", skill_name, self.endpoint_model
            )
            return _failure(f"Direct endpoint returned an empty reply{': ' + detail if detail else ''}")
        if reasoning_only:
            _LOGGER.warning(
                "Direct endpoint reply had no content, only reasoning: skill=%s model=%s",
                skill_name,
                self.endpoint_model,
            )
        _LOGGER.debug(
            "Direct endpoint response finished: skill=%s chars=%d latency_ms=%.0f",
            skill_name,
            len(text),
            (time.monotonic() - start_time) * 1000.0,
        )
        return ClaudeResponse(
            success=True,
            content=text,
            latency_ms=(time.monotonic() - start_time) * 1000.0,
        )

    async def async_request_streaming(
        self,
        system_prompt: str,
        user_message: str,
        *,
        triggered_by: str = "manual",
    ) -> AsyncIterator[dict[str, str]]:
        """Run one AI Task request and yield its reply as typed event dicts.

        AI Task does not stream to callers: the whole reply arrives at once, as one
        ``{"type": "text", "text": str}`` event.

        Pre-flight guards (circuit breaker, rate limit) and a failed request raise: RuntimeError for a guard,
        AIProviderError (it carries the ``AI_ERROR_*`` code) for the request. Callers should wrap in try/except.
        After the event the request is recorded in the history, the daily counter and the circuit breaker.

        Args:
            system_prompt: System-level instructions for the model.
            user_message: The context.
            triggered_by: "manual" or "auto" - determines the rate limit counter.

        """
        self._reset_daily_counters_if_needed()

        if not self._check_circuit_breaker():
            raise RuntimeError("Circuit breaker open")

        if not self._check_rate_limit(triggered_by):
            raise RuntimeError("Rate limit exceeded")

        response = await self._async_dispatch_call(system_prompt, user_message)
        if not response.success:
            self._record_failure()
            raise AIProviderError(response.error or "AI request failed", response.error_code)
        yield {"type": "text", "text": response.content}
        self._record_success(triggered_by)
        self._record_history(system_prompt, response.latency_ms, True, None)

    def get_status(self) -> dict[str, Any]:
        """Return current client status metadata, suitable for sensor attributes or API responses."""
        self._reset_daily_counters_if_needed()

        if not self._config.get(CONF_AI_ENABLED, False):
            status = "disabled"
        elif self._circuit_breaker.state == _CB_OPEN:
            status = "circuit_open"
        elif self.hass is None:
            status = "inactive"
        elif self._error_count > 0 and self._circuit_breaker.consecutive_failures > 0:
            status = "error"
        else:
            status = "active"

        return {
            "status": status,
            "error_count": self._error_count,
            "total_requests": self._total_requests,
            "last_request_time": self._last_request_time,
            "ai_task_entity": self.ai_task_entity,
            "ai_backend": self.ai_backend,
            "endpoint_model": self.endpoint_model if self.ai_backend == AI_BACKEND_OPENAI_COMPATIBLE else "",
            "circuit_breaker_state": self._circuit_breaker.state,
            "auto_requests_today": self._rate_counters.auto_requests_today,
            "manual_requests_today": self._rate_counters.manual_requests_today,
            "investigator_requests_today": self._investigator_requests_today,
            "investigator_requests_limit": int(self._config.get(CONF_AI_INVESTIGATOR_RPD, DEFAULT_AI_INVESTIGATOR_RPD)),
            "investigator_enabled": self._config.get(CONF_AI_INVESTIGATOR_ENABLED, DEFAULT_AI_INVESTIGATOR_ENABLED),
        }

    def get_persistent_stats(self) -> dict[str, Any]:
        """Return stats that should survive HA reboot.

        Called by the coordinator's state persistence layer to include AI stats
        in the operational state file saved on every update cycle.

        Returns:
            Serializable dict suitable for JSON storage.

        """
        return {
            "total_requests": self._total_requests,
            "error_count": self._error_count,
            "auto_requests_today": self._rate_counters.auto_requests_today,
            "manual_requests_today": self._rate_counters.manual_requests_today,
            "counter_date": self._rate_counters.counter_date.isoformat(),
            "investigator_requests_today": self._investigator_requests_today,
            "investigator_requests_date": self._investigator_requests_date,
        }

    def restore_persistent_stats(self, data: dict[str, Any]) -> None:
        """Restore stats saved from a previous session.

        Called during coordinator startup after the state file is loaded.
        Missing keys default to zero so old state files are safe; keys no longer written (the monthly cost of the
        removed built-in client) are ignored.
        Calls _reset_daily_counters_if_needed() to handle cross-day reboots.

        Args:
            data: Dict previously returned by get_persistent_stats().

        """
        self._total_requests = int(data.get("total_requests", 0))
        self._error_count = int(data.get("error_count", 0))
        self._rate_counters.auto_requests_today = int(data.get("auto_requests_today", 0))
        self._rate_counters.manual_requests_today = int(data.get("manual_requests_today", 0))
        try:
            self._rate_counters.counter_date = date.fromisoformat(data["counter_date"])
        except KeyError, ValueError:
            self._rate_counters.counter_date = date.today()
        self._investigator_requests_today = int(data.get("investigator_requests_today", 0))
        self._investigator_requests_date = data.get("investigator_requests_date", "")
        # Apply daily reset if rebooted after midnight
        self._reset_daily_counters_if_needed()
        self.stats_restored = True
        _LOGGER.debug("AI stats restored — total_requests=%d", self._total_requests)

    def get_request_history(self) -> list[dict[str, Any]]:
        """Return metadata-only request history.

        Each entry contains: timestamp, skill_name, latency_ms, success, error. NEVER includes raw content.

        Returns:
            List of request metadata dicts (most recent last).

        """
        return list(self.request_history)

    def update_config(self, config: dict[str, Any]) -> None:
        """Apply updated config entry data."""
        self._config = config

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _check_rate_limit(self, triggered_by: str) -> bool:
        """Return True if the request is within the daily rate limit.

        Args:
            triggered_by: "auto" or "manual".

        Returns:
            True if under limit, False if at or over limit.

        """
        if triggered_by == "auto":
            limit = self._config.get(CONF_AI_AUTO_REQUESTS_PER_DAY, DEFAULT_AI_AUTO_REQUESTS_PER_DAY)
            return bool(self._rate_counters.auto_requests_today < limit)
        else:
            limit = self._config.get(CONF_AI_MANUAL_REQUESTS_PER_DAY, DEFAULT_AI_MANUAL_REQUESTS_PER_DAY)
            return bool(self._rate_counters.manual_requests_today < limit)

    def check_investigator_rate_limit(self) -> tuple[bool, str]:
        """Check whether an investigator request is allowed under the daily limit.

        Returns (allowed: bool, reason: str).
        """
        if not self._config.get(CONF_AI_INVESTIGATOR_ENABLED, DEFAULT_AI_INVESTIGATOR_ENABLED):
            return False, "Investigative agent is not enabled"
        self._reset_investigator_counter_if_needed()
        limit = int(self._config.get(CONF_AI_INVESTIGATOR_RPD, DEFAULT_AI_INVESTIGATOR_RPD))
        if limit > 0 and self._investigator_requests_today >= limit:
            return (
                False,
                f"Investigator daily limit reached ({self._investigator_requests_today}/{limit})",
            )
        return True, ""

    def increment_investigator_counter(self) -> None:
        """Increment the investigator daily request counter."""
        self._reset_investigator_counter_if_needed()
        self._investigator_requests_today += 1

    def _reset_investigator_counter_if_needed(self) -> None:
        """Reset investigator counter if the date has rolled over."""
        today = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d")
        if self._investigator_requests_date != today:
            self._investigator_requests_today = 0
            self._investigator_requests_date = today

    def _check_circuit_breaker(self) -> bool:
        """Return True if the circuit breaker permits a request.

        If the breaker is open and the cooldown has elapsed, transitions to half-open
        and allows one probe request through.

        Returns:
            True if closed or half-open (OK to proceed), False if open.

        """
        if self._circuit_breaker.state == _CB_CLOSED:
            return True

        if self._circuit_breaker.state == _CB_HALF_OPEN:
            return True

        # State is OPEN — check cooldown
        elapsed = time.monotonic() - self._circuit_breaker.opened_at
        if elapsed >= AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS:
            _LOGGER.info(
                "Circuit breaker cooldown elapsed (%.0fs); transitioning to half-open",
                elapsed,
            )
            self._circuit_breaker.state = _CB_HALF_OPEN
            return True

        return False

    def _reset_daily_counters_if_needed(self) -> None:
        """Reset daily request counters when the calendar date has changed."""
        today = date.today()
        if today != self._rate_counters.counter_date:
            _LOGGER.debug(
                "Resetting daily request counters (previous date: %s)",
                self._rate_counters.counter_date,
            )
            self._rate_counters.auto_requests_today = 0
            self._rate_counters.manual_requests_today = 0
            self._rate_counters.counter_date = today

    @staticmethod
    def _extract_skill_name(system_prompt: str) -> str:
        """Derive a short skill identifier from the system prompt.

        Looks for a "skill:" or "skill_name:" line in the prompt, otherwise
        returns "unknown".

        Args:
            system_prompt: The full system prompt string.

        Returns:
            A short skill name string.

        """
        for line in system_prompt.splitlines():
            stripped = line.strip().lower()
            if stripped.startswith(("skill:", "skill_name:")):
                name = stripped.split(":", 1)[1].strip()
                if name:
                    return name
        return "unknown"
