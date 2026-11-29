"""Issue #1650: the upgrade that removes built-in Claude, in real Home Assistant.

Occupant view: the owner had built-in Claude (an Anthropic API key pasted into Climate Advisor, on a zone stored by an
older version). After the upgrade Home Assistant migrates the zone: the key and the other Claude-only settings are
gone from the stored data, AI stays on, and Settings > Repairs shows "Built-in Claude was removed". The owner opens AI
settings, chooses an AI Task entity and saves; the notice clears the next time the zone sets up.

Real Home Assistant (config entry migration chain from a stored version-15 entry, issue registry, options flow,
reload) and the real coordinator.
"""

from __future__ import annotations

import json
import sys

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from tests_ha.house.builder import CA_DOMAIN

pytestmark = pytest.mark.house

_ISSUE = "builtin_claude_removed"
_CLAUDE = {
    "ai_enabled": True,
    "ai_provider": "builtin_claude",
    "ai_api_key": "sk-ant-secret-key",
    "ai_model": "claude-sonnet-4-6",
    "ai_reasoning_effort": "medium",
    "ai_max_tokens": 4096,
    "ai_temperature": 0.3,
    "ai_monthly_budget": 5,
    "ai_manual_requests_per_day": 9,
}


def _issue(hass):
    return ir.async_get(hass).async_get_issue(CA_DOMAIN, _ISSUE)


async def test_a_stored_built_in_claude_zone_is_migrated_and_the_notice_clears_when_an_entity_is_chosen(
    make_house, monkeypatch
) -> None:
    monkeypatch.setitem(sys.modules, "custom_components.climate_advisor.ai_limits", None)  # no limit check on save
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0, ca_config=_CLAUDE)
    hass, entry = house.hass, house.ca_entry

    assert entry.version == 22 and entry.state is ConfigEntryState.LOADED
    assert not {"ai_provider", "ai_api_key", "ai_model", "ai_max_tokens", "ai_monthly_budget"} & set(entry.data)
    assert "sk-ant" not in json.dumps(dict(entry.data))
    assert entry.data["ai_enabled"] is True and entry.data["ai_manual_requests_per_day"] == 9
    assert entry.data["ai_task_entity"] == ""
    issue = _issue(hass)
    assert issue is not None and issue.is_persistent is True and issue.is_fixable is False
    assert house.coordinator.claude_client is not None  # AI is still on, now on the AI Task path

    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "ai_settings"})
    assert result["step_id"] == "ai_settings"
    values = {"ai_enabled": True, "ai_task_entity": "ai_task.chosen", "ai_manual_requests_per_day": 9}
    result = await options.async_configure(result["flow_id"], values)
    assert result["type"] is FlowResultType.MENU, result
    await hass.async_block_till_done()
    assert _issue(hass) is not None  # cleared on the next setup, not on save

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert _issue(hass) is None


async def test_an_install_that_never_used_built_in_claude_gets_no_notice(make_house) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0, ca_config={"ai_enabled": False})
    assert house.ca_entry.version == 22
    assert _issue(house.hass) is None
    assert "ai_api_key" not in house.ca_entry.data
