"""AI Skills framework for Climate Advisor."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .claude_api import sanitize_provider_error

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .claude_api import ClaudeAPIClient

_LOGGER = logging.getLogger(__name__)

# Issue #1336: every streaming status event carries a catalog key (frontend/i18n/ai/<lang>.json) beside its
# English fallback text, so the dashboard renders it in the viewer's language.
STATUS_KEY_GATHERING = "ai.status_gathering"
STATUS_KEY_SENDING = "ai.status_sending"
STATUS_KEY_PROVIDER = "ai.status_provider"
STATUS_TEXT_GATHERING = "Gathering system data…"
STATUS_TEXT_SENDING = "Sending the data to the AI provider…"
STATUS_TEXT_PROVIDER = "Waiting for the AI provider to write the report…"


def status_event(text: str, key: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """A ``{"type": "status", "text", "key"[, "params"]}`` SSE event (Issue #1336)."""
    event: dict[str, Any] = {"type": "status", "text": text, "key": key}
    if params:
        event["params"] = dict(params)
    return event


@dataclass
class AISkillDefinition:
    """Definition of an AI-powered analysis skill."""

    name: str
    description: str
    system_prompt: str
    context_builder: Callable  # async (hass, coordinator, **kwargs) -> str
    response_parser: Callable  # (raw_response: str) -> dict[str, Any]
    fallback: Callable | None = None  # (coordinator, **kwargs) -> dict[str, Any]
    triggered_by: str = "manual"  # "manual" or "auto" — determines rate limit counter
    # Issue #1341: the parser also needs the output language (it is called as parser(raw, language=<code>)).
    parser_takes_language: bool = False


def _parse_response(skill: AISkillDefinition, text: str, hass: HomeAssistant) -> Any:
    """Run the skill's parser, giving it the output language when it asks for it."""
    if skill.parser_takes_language:
        from . import i18n  # noqa: PLC0415

        return skill.response_parser(text, language=i18n.hass_language_tag(hass))
    return skill.response_parser(text)


class AISkillRegistry:
    """Registry of AI-powered analysis skills."""

    def __init__(self) -> None:
        self._skills: dict[str, AISkillDefinition] = {}

    def register(self, skill: AISkillDefinition) -> None:
        """Register an AI skill."""
        if skill.name in self._skills:
            _LOGGER.warning("AI skill '%s' already registered, replacing", skill.name)
        self._skills[skill.name] = skill
        _LOGGER.debug("Registered AI skill: %s", skill.name)

    def get(self, name: str) -> AISkillDefinition | None:
        """Get a skill by name."""
        return self._skills.get(name)

    def list_skills(self) -> list[dict[str, str]]:
        """Return name + description for each registered skill."""
        return [{"name": s.name, "description": s.description} for s in self._skills.values()]

    async def async_execute(
        self,
        name: str,
        hass: HomeAssistant,
        coordinator: Any,  # ClimateAdvisorCoordinator (avoid circular import)
        claude_client: ClaudeAPIClient,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Execute a skill by name.

        Flow:
        1. Look up skill definition
        2. Build context via skill.context_builder(hass, coordinator, **kwargs)
        3. Call claude_client.async_request(skill.system_prompt, context)
        4. If failed and fallback exists, call fallback(coordinator, **kwargs)
        5. Parse response via skill.response_parser(raw_response)
        6. Return structured result dict with keys:
           - success: bool
           - source: "ai" or "fallback"
           - data: parsed result dict
           - error: str or None
           - input_context: the context string sent to Claude (for report persistence)
           - raw_response: the raw Claude response text (for report persistence)
        """
        skill = self._skills.get(name)
        if skill is None:
            _LOGGER.error("AI skill '%s' not found in registry", name)
            return {
                "success": False,
                "source": "error",
                "data": {},
                "error": f"Unknown skill: {name}",
                "input_context": "",
                "raw_response": "",
            }

        # Build context
        try:
            context = await skill.context_builder(hass, coordinator, **kwargs)
        except Exception:
            _LOGGER.exception("Failed to build context for skill '%s'", name)
            if skill.fallback:
                return _run_fallback(skill, coordinator, **kwargs)
            return _error_result(f"Context builder failed for {name}")

        response = await claude_client.async_request(
            system_prompt=skill.system_prompt,
            user_message=context,
            triggered_by=skill.triggered_by,
        )

        error_code = getattr(response, "error_code", None)
        if response.success:
            try:
                parsed = _parse_response(skill, response.content, hass)
                return {
                    "success": True,
                    "source": "ai",
                    "data": parsed,
                    "error": None,
                    "input_context": context,
                    "raw_response": response.content,
                    "error_code": None,
                }
            except Exception:
                _LOGGER.exception("Failed to parse AI response for skill '%s'", name)
                # Fall through to fallback

        # AI failed — try fallback
        _LOGGER.warning(
            "AI request failed for skill '%s' — %s",
            name,
            response.error or "parse error",
        )
        if skill.fallback:
            result = _run_fallback(skill, coordinator, context=context, **kwargs)
            # Issue #1336: why the AI part failed (the occupant is told, e.g. "the provider's output limit")
            result["error_code"] = error_code
            return result

        result = _error_result(
            response.error or "AI request failed and no fallback available",
            input_context=context,
        )
        result["error_code"] = error_code
        return result

    async def async_execute_streaming(
        self,
        name: str,
        hass: HomeAssistant,
        coordinator: Any,
        claude_client: ClaudeAPIClient,
        **kwargs: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        """Execute a skill by name, streaming results as SSE-ready dicts.

        Yields dicts with ``type`` key:
        - ``{"type": "chunk", "text": str}`` — incremental text from the model
        - ``{"type": "status", "text": str, "key": str[, "params": dict]}`` — progress (Issue #1336: ``key``)
        - ``{"type": "error", "message": str, "error_code": str | None}`` — terminal failure
        - ``{"type": "done", ...}`` — final structured result (same shape as async_execute)

        Args:
            name: Registered skill name.
            hass: Home Assistant instance.
            coordinator: ClimateAdvisorCoordinator.
            claude_client: Initialized ClaudeAPIClient.
            **kwargs: Forwarded to the skill's context_builder.

        """
        skill = self._skills.get(name)
        if skill is None:
            _LOGGER.error("AI skill '%s' not found in registry", name)
            yield {"type": "error", "message": f"Unknown skill: {name}", "error_code": None}
            return

        # Run context builder concurrently, streaming status events as providers complete.
        status_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def _push_status(msg: str) -> None:
            # Per-context-section progress ("Loading <section>…"): English detail text, gathering key.
            await status_queue.put(status_event(msg, STATUS_KEY_GATHERING))

        context_task = asyncio.create_task(
            skill.context_builder(hass, coordinator, status_callback=_push_status, **kwargs)
        )
        yield status_event(STATUS_TEXT_GATHERING, STATUS_KEY_GATHERING)
        while not context_task.done():
            try:
                status = await asyncio.wait_for(status_queue.get(), timeout=1.0)
            except TimeoutError:
                continue
            yield status

        # Drain any remaining status messages before the AI call.
        while not status_queue.empty():
            yield status_queue.get_nowait()

        try:
            context = context_task.result()
        except Exception:
            _LOGGER.exception("Failed to build context for skill '%s'", name)
            yield {"type": "error", "message": "Context builder failed", "error_code": None}
            return

        yield status_event(STATUS_TEXT_SENDING, STATUS_KEY_SENDING)
        yield status_event(STATUS_TEXT_PROVIDER, STATUS_KEY_PROVIDER)

        full_text = ""
        try:
            async for event in claude_client.async_request_streaming(
                system_prompt=skill.system_prompt,
                user_message=context,
                triggered_by=skill.triggered_by,
            ):
                if event.get("type") == "text":
                    event_text = event.get("text", "")
                    full_text += event_text
                    yield {"type": "chunk", "text": event_text}
        except Exception as exc:
            error_code = getattr(exc, "error_code", None)
            message = sanitize_provider_error(exc)
            _LOGGER.error("Streaming request failed for skill '%s': error_code=%s %s", name, error_code, message)
            yield {"type": "error", "message": message, "error_code": error_code}
            return

        try:
            parsed = _parse_response(skill, full_text, hass)
        except Exception:
            _LOGGER.exception("Failed to parse streaming response for skill '%s'", name)
            parsed = {}

        yield {
            "type": "done",
            "success": True,
            "source": "ai",
            "data": parsed,
            "error": None,
            "input_context": context,
            "raw_response": full_text,
            "error_code": None,
        }


def _run_fallback(
    skill: AISkillDefinition,
    coordinator: Any,
    context: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    """Run a skill's fallback function."""
    try:
        fallback = skill.fallback
        assert fallback is not None  # narrowing: callers only run this when ``skill.fallback`` is set
        data = fallback(coordinator, **kwargs)
        _LOGGER.info("Using fallback for skill '%s'", skill.name)
        return {
            "success": True,
            "source": "fallback",
            "data": data,
            "error": None,
            "input_context": context,
            "raw_response": "",
        }
    except Exception:
        _LOGGER.exception("Fallback also failed for skill '%s'", skill.name)
        return _error_result(
            f"Both AI and fallback failed for {skill.name}",
            input_context=context,
        )


def _error_result(error: str, input_context: str = "") -> dict[str, Any]:
    """Build a standard error result dict."""
    return {
        "success": False,
        "source": "error",
        "data": {},
        "error": error,
        "input_context": input_context,
        "raw_response": "",
    }
