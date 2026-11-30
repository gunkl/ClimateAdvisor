"""Ask the owner for a new GitHub token when it is rejected (Issue #1643, quality scale Silver reauthentication-flow).

A zone's GitHub token (report submission) can be revoked or expire while Climate Advisor runs. It is not used while a
zone sets up, so a rejection is never a setup failure (``ConfigEntryAuthFailed`` would be raised from setup or a
coordinator refresh, neither of which touches it). Instead the place that sees the rejection calls
:func:`async_request_reauth`, which starts Home Assistant's reauthentication flow on the zone's entry: the owner gets a
"re-authentication required" card, enters the new token, it is tested, saved and the zone reloads
(``config_flow.ClimateAdvisorConfigFlow.async_step_reauth``). Nothing is stored for this.

Built-in Claude's API key was the second credential until it was removed (Issue #1650).
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.core import HomeAssistant, callback

_LOGGER = logging.getLogger(__name__)

# The reauth form step that asks for the new token.
REAUTH_STEP = "reauth_github_token"


@callback
def async_request_reauth(hass: HomeAssistant, entry: ConfigEntry | None) -> bool:
    """Start the reauth flow on ``entry``. Returns True when a new flow was started.

    Repeated rejections while the card is already shown start nothing (Home Assistant runs one reauth flow per
    entry at a time).
    """
    if entry is None:
        return False
    if any(entry.async_get_active_flows(hass, {SOURCE_REAUTH})):
        _LOGGER.debug("GitHub token rejected; reauthentication already pending")
        return False
    # Logs only which form opens (never the token), so a log export carries nothing secret.
    _LOGGER.warning("GitHub token rejected — asking the owner for a new one: step=%s zone=%s", REAUTH_STEP, entry.title)
    entry.async_start_reauth(hass)
    return True


@callback
def async_dismiss_reauth(hass: HomeAssistant, entries: list[ConfigEntry]) -> int:
    """The owner saved a new token in the zone settings instead: close its pending reauth card(s)."""
    closed = 0
    for entry in entries:
        for flow in entry.async_get_active_flows(hass, {SOURCE_REAUTH}):
            if flow.get("step_id") == REAUTH_STEP:
                hass.config_entries.flow.async_abort(flow["flow_id"])
                closed += 1
    if closed:
        _LOGGER.info("Reauthentication closed — token saved in settings: step=%s", REAUTH_STEP)
    return closed
