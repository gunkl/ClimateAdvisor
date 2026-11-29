"""Admin authorization tests for privileged Climate Advisor REST API views."""

from __future__ import annotations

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


_ADMIN_POST_VIEWS = [
    api.ClimateAdvisorForceReclassifyView,
    api.ClimateAdvisorSendBriefingView,
    api.ClimateAdvisorRespondSuggestionView,
    api.ClimateAdvisorCancelOverrideView,
    api.ClimateAdvisorResumeFromPauseView,
    api.ClimateAdvisorCancelFanOverrideView,
    api.ClimateAdvisorToggleAutomationView,
    api.ClimateAdvisorInvestigateView,
    api.ClimateAdvisorDeleteReportView,
    api.ClimateAdvisorSubmitGithubIssueView,
]

_ADMIN_GET_VIEWS = [
    api.ClimateAdvisorEventLogView,
    api.ClimateAdvisorInvestigationReportsView,
]


@pytest.mark.parametrize("view_cls", _ADMIN_POST_VIEWS)
@pytest.mark.parametrize("user", [None, SimpleNamespace(is_admin=False)])
def test_privileged_post_views_reject_non_admin_and_missing_user(view_cls, user) -> None:
    import asyncio

    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {})
    req = _make_request(hass, user=user, method="POST")

    resp = asyncio.run(view_cls().post(req))
    assert resp.status == 403


@pytest.mark.parametrize("view_cls", _ADMIN_GET_VIEWS)
@pytest.mark.parametrize("user", [None, SimpleNamespace(is_admin=False)])
def test_sensitive_get_views_reject_non_admin_and_missing_user(view_cls, user) -> None:
    import asyncio

    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {})
    req = _make_request(hass, user=user, method="GET")

    resp = asyncio.run(view_cls().get(req))
    assert resp.status == 403


@pytest.mark.parametrize("view_cls", _ADMIN_POST_VIEWS)
def test_privileged_post_views_allow_admin_user(view_cls) -> None:
    import asyncio

    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {})
    req = _make_request(hass, user=SimpleNamespace(is_admin=True), method="POST")

    resp = asyncio.run(view_cls().post(req))
    # Admin passes authorization and reaches the normal "not_loaded" (503) check.
    assert resp.status == 503


@pytest.mark.parametrize("view_cls", _ADMIN_GET_VIEWS)
def test_sensitive_get_views_allow_admin_user(view_cls) -> None:
    import asyncio

    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {})
    req = _make_request(hass, user=SimpleNamespace(is_admin=True), method="GET")

    resp = asyncio.run(view_cls().get(req))
    assert resp.status == 503


def test_readonly_zones_view_remains_accessible_to_non_admin_user() -> None:
    import asyncio

    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {})
    req = _make_request(hass, user=SimpleNamespace(is_admin=False), method="GET")

    resp = asyncio.run(api.ClimateAdvisorZonesView().get(req))
    assert resp.status == 200


def test_non_mapping_synthetic_request_compatibility_and_non_admin_rejection() -> None:
    import asyncio

    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {})

    synthetic = SimpleNamespace(app={"hass": hass}, query={}, method="POST", path="/test", remote="t")
    resp = asyncio.run(api.ClimateAdvisorToggleAutomationView().post(synthetic))
    assert resp.status == 503

    synthetic_non_admin = SimpleNamespace(
        app={"hass": hass},
        query={},
        method="POST",
        path="/test",
        remote="t",
        hass_user=SimpleNamespace(is_admin=False),
    )
    denied = asyncio.run(api.ClimateAdvisorToggleAutomationView().post(synthetic_non_admin))
    assert denied.status == 403
