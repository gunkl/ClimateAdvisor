"""Behavioral security tests for shared dashboard escaping and server-side issue_url validation (Issue #1762)."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import api
from custom_components.climate_advisor.const import CONF_GITHUB_REPO, CONF_GITHUB_TOKEN
from tools.sim_harness.ha_stubs import set_loaded_zones

_ESCAPE_JS = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor" / "frontend" / "escape.js"


def test_shared_escape_js_escapes_html_and_validates_github_urls() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")

    script = (
        f"const fs = require('fs');\n"
        f"eval(fs.readFileSync({json.dumps(str(_ESCAPE_JS))}, 'utf8'));\n"
        "console.log(JSON.stringify({\n"
        "  html: globalThis.CAEscape.html('<img src=\"x\" onerror=\\'alert(1)\\'> & test'),\n"
        "  goodUrl: globalThis.CAEscape.githubUrl('https://github.com/gunkl/ClimateAdvisor/issues/42'),\n"
        "  httpUrl: globalThis.CAEscape.githubUrl('http://github.com/gunkl/ClimateAdvisor/issues/42'),\n"
        "  jsUrl: globalThis.CAEscape.githubUrl('javascript:alert(1)'),\n"
        "}));\n"
    )
    res = subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)
    out = json.loads(res.stdout)
    assert out["html"] == "&lt;img src=&quot;x&quot; onerror=&#39;alert(1)&#39;&gt; &amp; test"
    assert out["goodUrl"] == "https://github.com/gunkl/ClimateAdvisor/issues/42"
    assert out["httpUrl"] == ""
    assert out["jsUrl"] == ""


@pytest.mark.parametrize(
    ("raw_url", "expected_url"),
    [
        ("https://github.com/gunkl/ClimateAdvisor/issues/99", "https://github.com/gunkl/ClimateAdvisor/issues/99"),
        ("http://github.com/gunkl/ClimateAdvisor/issues/99", ""),
        ("javascript:alert(1)", ""),
        ("https://evil.example/gunkl/ClimateAdvisor/issues/99", ""),
    ],
)
def test_submit_github_issue_view_validates_issue_url_on_server(
    monkeypatch: pytest.MonkeyPatch, raw_url: str, expected_url: str
) -> None:
    coord = MagicMock()
    coord.zone_label = "Main"
    coord.config = {CONF_GITHUB_TOKEN: "ghp_test", CONF_GITHUB_REPO: "gunkl/ClimateAdvisor"}

    hass = MagicMock()
    hass.config.language = "en"
    set_loaded_zones(hass, {"entry_1": coord})

    req = MagicMock()
    req.app = {"hass": hass}
    req.method = "POST"
    req.path = "/api/climate_advisor/submit_github_issue"
    req.remote = "127.0.0.1"
    req.query = {"entry_id": "entry_1"}
    req.json = AsyncMock(return_value={"title": "Test", "body": "Body"})

    fake_resp = MagicMock()
    fake_resp.status = 201
    fake_resp.json = AsyncMock(return_value={"html_url": raw_url, "number": 99})
    fake_session = MagicMock()
    fake_session.post = AsyncMock(return_value=fake_resp)

    module = types.ModuleType("homeassistant.helpers.aiohttp_client")
    module.async_get_clientsession = MagicMock(return_value=fake_session)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.aiohttp_client", module)

    resp = asyncio.run(api.ClimateAdvisorSubmitGithubIssueView().post(req))

    assert resp.status == 200
    assert resp.json_data["success"] is True
    assert resp.json_data["issue_url"] == expected_url
    assert resp.json_data["issue_number"] == 99
