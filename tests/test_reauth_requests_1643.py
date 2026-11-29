"""Issue #1643: who gets a "re-authentication required" card, and which card a saved credential closes.

Occupant view: a rejected GitHub token shows one card asking for the new token. A rejection with no zone to ask on
shows nothing (never a broken card). When the owner saves a new token in the zone settings instead, the pending
card closes. (Built-in Claude's API key had a second card until it was removed, Issue #1650.)

Unit tier: ``reauth.py`` against mocked config entries. The real flow (card, form, save, reload) is in
``tests_ha/test_reauth_reconfigure_1643_1646.py``.
"""

from __future__ import annotations

import logging
import sys
from unittest.mock import MagicMock

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import reauth  # noqa: E402


def _entry(flows: list[dict] | None = None) -> MagicMock:
    entry = MagicMock()
    entry.title = "Living Room"
    entry.async_get_active_flows.return_value = list(flows or [])
    return entry


def test_no_zone_to_ask_on_starts_nothing() -> None:
    assert reauth.async_request_reauth(MagicMock(), None) is False


def test_a_rejection_starts_one_flow_and_a_repeat_while_pending_starts_none() -> None:
    hass, entry = MagicMock(), _entry()
    assert reauth.async_request_reauth(hass, entry) is True
    entry.async_start_reauth.assert_called_once_with(hass)
    entry.async_get_active_flows.return_value = [{"flow_id": "f1", "step_id": "reauth_github_token"}]
    assert reauth.async_request_reauth(hass, entry) is False
    assert entry.async_start_reauth.call_count == 1


def test_saving_the_token_closes_its_pending_card(caplog) -> None:
    hass = MagicMock()
    entries = [
        _entry([{"flow_id": "other", "step_id": "something_else"}]),
        _entry([{"flow_id": "token", "step_id": "reauth_github_token"}]),
    ]
    with caplog.at_level(logging.INFO, logger=reauth.__name__):
        assert reauth.async_dismiss_reauth(hass, entries) == 1
    hass.config_entries.flow.async_abort.assert_called_once_with("token")
    assert "Reauthentication closed" in caplog.text


def test_saving_the_token_with_no_pending_card_closes_nothing(caplog) -> None:
    hass = MagicMock()
    entries = [_entry([{"flow_id": "other", "step_id": "something_else"}]), _entry()]
    with caplog.at_level(logging.INFO, logger=reauth.__name__):
        assert reauth.async_dismiss_reauth(hass, entries) == 0
    hass.config_entries.flow.async_abort.assert_not_called()
    assert "Reauthentication closed" not in caplog.text
