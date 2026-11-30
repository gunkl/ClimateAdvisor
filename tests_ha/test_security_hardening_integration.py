"""Security hardening of the integration (Group C of the security audit), through real Home Assistant.

Occupant view: a household member (not an administrator) pressing "Send briefing" twice gets one notification and a
clear "try again in N s" the second time; a malformed request gets a 400, not a crash; the retired Claude key is
removed from every zone's stored data on start, a disabled zone included; the diagnostics-dump service cannot be
called in a loop.

Real Home Assistant (auth middleware, service registry with translated errors, config entries).
"""

from __future__ import annotations

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.exceptions import ServiceValidationError

from custom_components.climate_advisor import async_setup
from custom_components.climate_advisor.const import AI_SETTINGS_BACKUP_KEY, DOMAIN


async def _household_client(house, hass_client):
    hass = house.hass
    user = await hass.auth.async_create_user("Household Member", group_ids=[GROUP_ID_USER])
    refresh = await hass.auth.async_create_refresh_token(user, "https://example.com/user")
    return await hass_client(hass.auth.async_create_access_token(refresh))


async def test_household_member_is_throttled_and_bad_bodies_are_400(make_house, hass_client) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    entry_id = house.ca_entry.entry_id
    client = await _household_client(house, hass_client)
    params = {"entry_id": entry_id}

    first = await client.post("/api/climate_advisor/send_briefing", params=params, json={"notify": True})
    assert first.status == 200
    second = await client.post("/api/climate_advisor/send_briefing", params=params, json={"notify": True})
    assert second.status == 429
    body = await second.json()
    assert body["error_code"] == "too_frequent"
    assert body["error_msg"]["params"]["seconds"] >= 1
    regenerate = await client.post("/api/climate_advisor/send_briefing", params=params, json={"notify": False})
    assert regenerate.status == 200

    for payload in ([1, 2], "text", 7):
        resp = await client.post("/api/climate_advisor/respond_suggestion", params=params, json=payload)
        assert resp.status == 400, payload

    for bad in ("nan", "inf", "-inf"):
        resp = await client.get("/api/climate_advisor/chart_data", params={**params, "before_ts": bad})
        assert resp.status == 400, bad
        assert (await resp.json())["error_code"] == "invalid_before_ts"


async def test_dump_diagnostics_service_cannot_be_called_in_a_loop(make_house) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    hass, entry_id = house.hass, house.ca_entry.entry_id
    await hass.services.async_call(DOMAIN, "dump_diagnostics", {"entry_id": entry_id}, blocking=True)
    with pytest.raises(ServiceValidationError) as info:
        await hass.services.async_call(DOMAIN, "dump_diagnostics", {"entry_id": entry_id}, blocking=True)
    assert "dump_diagnostics" in str(info.value) and "Try again in" in str(info.value)


async def test_retired_key_is_scrubbed_from_a_disabled_zone_at_start(make_house) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    hass, entry = house.hass, house.ca_entry
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "ai_api_key": "sk-ant-came-back",
            AI_SETTINGS_BACKUP_KEY: {"ai_api_key": "sk-ant-in-backup", "ai_task_entity": "ai_task.x"},
        },
    )
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert "ai_api_key" in entry.data  # the setup that would have removed it did not run: the zone is disabled

    assert await async_setup(hass, {})  # what Home Assistant runs once at start, before any zone sets up

    assert "ai_api_key" not in entry.data
    assert entry.data[AI_SETTINGS_BACKUP_KEY] == {"ai_task_entity": "ai_task.x"}
    assert "sk-ant" not in str(dict(entry.data))


@pytest.mark.parametrize("repo", ["owner/../x", "o/..", "o/r?x=1", "o/r#f", "a/b/c", "o r/x"])
async def test_options_flow_refuses_a_repository_that_could_change_the_api_path(make_house, repo) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    options = house.hass.config_entries.options
    result = await options.async_init(house.ca_entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "github_settings"})
    assert result["step_id"] == "github_settings"
    result = await options.async_configure(result["flow_id"], {"github_token": "", "github_repo": repo})
    assert result["step_id"] == "github_settings"
    assert result["errors"] == {"github_repo": "github_repo_invalid"}
    assert house.ca_entry.data.get("github_repo") != repo
