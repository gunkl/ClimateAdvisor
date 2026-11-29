"""Issue #1761: real Home Assistant admin vs non-admin authorization tests.

Tests through Home Assistant's own auth middleware and service registry with a real
non-admin user and a real admin user:
- submit_github_issue, ai_investigate, and delete_report return HTTP 403 with
  error_code="admin_required" for non-admins and allow admins through;
- household actions (cancel_override) remain accessible to non-admins;
- climate_advisor.reset_learning_data rejects non-admins with Unauthorized and
  succeeds for admins.
"""

from __future__ import annotations

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized

from custom_components.climate_advisor.const import DOMAIN


async def test_admin_only_rest_endpoints_and_reset_service_through_real_ha_auth(
    make_house, hass_client, hass_admin_user
) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    hass = house.hass
    entry_id = house.ca_entry.entry_id

    non_admin = await hass.auth.async_create_user("Household Member", group_ids=[GROUP_ID_USER])
    assert not non_admin.is_admin

    admin_refresh = await hass.auth.async_create_refresh_token(hass_admin_user, "https://example.com/admin")
    non_admin_refresh = await hass.auth.async_create_refresh_token(non_admin, "https://example.com/user")

    admin_client = await hass_client(hass.auth.async_create_access_token(admin_refresh))
    non_admin_client = await hass_client(hass.auth.async_create_access_token(non_admin_refresh))

    for endpoint, payload in (
        ("submit_github_issue", {"title": "Test", "body": "Body"}),
        ("ai_investigate", {"hours": 6}),
        ("delete_report", {"report_type": "investigation", "timestamp": "2026-11-29T00:00:00Z"}),
    ):
        resp_user = await non_admin_client.post(
            f"/api/climate_advisor/{endpoint}", params={"entry_id": entry_id}, json=payload
        )
        assert resp_user.status == 403, f"non-admin must get 403 on {endpoint}"
        body = await resp_user.json()
        assert body["error_code"] == "admin_required"
        assert body["error_msg"]["key"] == "errors.admin_required"

        resp_admin = await admin_client.post(
            f"/api/climate_advisor/{endpoint}", params={"entry_id": entry_id}, json=payload
        )
        admin_body = await resp_admin.json()
        assert admin_body.get("error_code") != "admin_required", f"admin denied on {endpoint}"
        if endpoint in ("submit_github_issue", "delete_report"):
            assert resp_admin.status == 200

    # Household action remains open to non-admin users.
    resp_household = await non_admin_client.post("/api/climate_advisor/cancel_override", params={"entry_id": entry_id})
    assert resp_household.status == 200

    # reset_learning_data service is admin-only.
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "reset_learning_data",
            {"entry_id": entry_id, "scope": "suggestions"},
            blocking=True,
            context=Context(user_id=non_admin.id),
        )

    await hass.services.async_call(
        DOMAIN,
        "reset_learning_data",
        {"entry_id": entry_id, "scope": "suggestions"},
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )
