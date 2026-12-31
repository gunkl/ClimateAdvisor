"""Nothing acts after a shutdown: the checks the engine and the coordinator share (Issues #1102, #1183, #1580).

Occupant view: after Climate Advisor is reloaded or Home Assistant stops, a leftover timer never changes the
thermostat or the fan any more.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from homeassistant.helpers.event import async_call_later

_LOGGER = logging.getLogger(__name__)


def _latched(obj: Any) -> bool:
    """True once ``obj`` may no longer act: shut down (Issue #1102) or Home Assistant is stopping (Issue #1183).

    The silent form of ``_refuse_if_shut_down`` for callers that skip without logging. ``is True`` so
    MagicMock-based test stubs (truthy attributes) are not latched.
    """
    return getattr(obj, "_shut_down", False) is True or getattr(obj, "_ha_stopping", False) is True


def _noop_cancel() -> None:
    """The cancel handle of a timer that was never armed (Issue #1580): calling it does nothing."""


def _call_later(obj: Any, delay: float, fn: Any) -> Callable[[], None]:
    """``async_call_later`` -- unless ``obj`` is latched (shut down / HA stopping), then nothing is armed (#1580).

    A write awaiting the thermostat can resume after the entry unloaded; arming its follow-up timer then left a
    timer that outlived the unload. Returns a cancel handle either way (a no-op when nothing was armed), so every
    caller's ``cancel()`` stays safe.
    """
    if _latched(obj):
        _LOGGER.debug("Timer not armed after shutdown: %s (Issue #1580)", getattr(fn, "__name__", "callback"))
        return _noop_cancel
    return async_call_later(obj.hass, delay, fn)


def _refuse_if_shut_down(obj: Any, action: str, *, label: Callable[[Any], str] | None = None) -> bool:
    """Issue #1102 latch: True (with one log line) if ``obj`` may no longer act.

    The one refusal check for both the engine and the coordinator (which passes its own
    ``label``). A shut-down instance belongs to a config entry a reload/unload has
    replaced; any call still reaching it comes from a leaked timer or listener (WARNING).
    Issue #1183: a restart never unloads the entry, so the coordinator's STOP listener sets
    ``_ha_stopping`` instead; refusals then are expected (devices go unavailable as HA unloads
    them) and log at INFO. Unlike dry_run, a refusal never pretends the action happened: each
    caller returns its existing no-op result so nothing retries, re-arms or notifies.
    """
    if not _latched(obj):
        return False
    who = label(obj) if label is not None else f"automation engine {id(obj):x} ({getattr(obj, 'climate_entity', '?')})"
    if getattr(obj, "_shut_down", False) is True:
        _LOGGER.warning("Shut-down %s asked to %s — refused (stale after reload/unload)", who, action)
    else:
        _LOGGER.info("Home Assistant is stopping: %s asked to %s — skipped", who, action)
    return True
