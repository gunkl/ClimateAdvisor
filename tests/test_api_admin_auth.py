"""Admin authorization tests for Climate Advisor REST API views (Issue #1761)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import api
from tools.sim_harness.ha_stubs import set_loaded_zones


def _make_request(hass: MagicMock, *, user: object | None, method: str) -> MagicMock:
    req = MagicMock()
    req.app = {"hass": hass}
    req.method = method
    req.path = "/api/climate_advisor/test"
    req.remote = "127.0.0.1"
    req.query = {}
    req.rel_url.query = {}
    req.headers = {}
    req.json = AsyncMock(return_value={})
    req.get = MagicMock(side_effect=lambda key, default=None: user if key == "hass_user" else default)
    return req


_ADMIN_ONLY_VIEWS = [
    api.ClimateAdvisorInvestigateView,
    api.ClimateAdvisorDeleteReportView,
    api.ClimateAdvisorSubmitGithubIssueView,
]

_HOUSEHOLD_POST_VIEWS = [
    api.ClimateAdvisorForceReclassifyView,
    api.ClimateAdvisorSendBriefingView,
    api.ClimateAdvisorRespondSuggestionView,
    api.ClimateAdvisorCancelOverrideView,
    api.ClimateAdvisorResumeFromPauseView,
    api.ClimateAdvisorCancelFanOverrideView,
    api.ClimateAdvisorToggleAutomationView,
]

_HOUSEHOLD_GET_VIEWS = [
    api.ClimateAdvisorEventLogView,
    api.ClimateAdvisorInvestigationReportsView,
    api.ClimateAdvisorZonesView,
]


@pytest.mark.parametrize("view_cls", _ADMIN_ONLY_VIEWS)
@pytest.mark.parametrize("user", [None, SimpleNamespace(is_admin=False)])
def test_admin_only_views_reject_non_admin_and_missing_user_with_coded_403(view_cls, user) -> None:
    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {})
    req = _make_request(hass, user=user, method="POST")

    resp = asyncio.run(view_cls().post(req))
    assert resp.status == 403
    body = resp.json_data
    assert body["error_code"] == "admin_required"
    assert body["error_msg"]["key"] == "errors.admin_required"


@pytest.mark.parametrize("view_cls", _ADMIN_ONLY_VIEWS)
def test_admin_only_views_allow_admin_user(view_cls) -> None:
    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {})
    req = _make_request(hass, user=SimpleNamespace(is_admin=True), method="POST")

    resp = asyncio.run(view_cls().post(req))
    assert resp.status == 503


@pytest.mark.parametrize("view_cls", _HOUSEHOLD_POST_VIEWS)
def test_household_post_views_remain_open_to_non_admin_user(view_cls) -> None:
    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {})
    req = _make_request(hass, user=SimpleNamespace(is_admin=False), method="POST")

    resp = asyncio.run(view_cls().post(req))
    assert resp.status == 503


@pytest.mark.parametrize("view_cls", _HOUSEHOLD_GET_VIEWS)
def test_household_get_views_remain_open_to_non_admin_user(view_cls) -> None:
    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {})
    req = _make_request(hass, user=SimpleNamespace(is_admin=False), method="GET")

    resp = asyncio.run(view_cls().get(req))
    assert resp.status in (200, 503)
