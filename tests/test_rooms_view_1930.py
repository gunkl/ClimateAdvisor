"""Issue #1930: the shared Rooms renderer (ca_rooms_view.js) and its floating tooltips (ca_warn.js).

The Node check (``tests/rooms_view_1930.mjs``) renders a fixture payload shaped like the API's (two seasons, a room
still learning, steering rooms, the bedroom at night, a caution) and checks the output; it runs here when Node exists
and in CI's i18n step. The browser check (``tests/rooms_tooltip_1930.cjs``) hovers tooltips inside the Rooms table in
Chromium and checks that nothing changes size or scrolls; it runs here only when Playwright is installed.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "custom_components" / "climate_advisor" / "frontend"


def _node(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["node", str(ROOT / "tests" / script)],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=180,
    )


@pytest.mark.tz_sensitive  # Issue #1982: the Node process runs in the host's zone (TZ); the card must not follow it
@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_the_renderer_node_checks_pass() -> None:
    r = _node("rooms_view_1930.mjs")
    assert r.returncode == 0, r.stderr + r.stdout


def test_the_tooltip_layout_check_runs_in_ci() -> None:
    """The browser check (tests/rooms_tooltip_1930.cjs) runs in CI with the runner's Chrome, not through pytest:
    pytest may not skip for a missing dependency, and Playwright is not a Python test dependency."""
    wf = (ROOT / ".github" / "workflows" / "validate.yml").read_text(encoding="utf-8")
    assert "node tests/rooms_tooltip_1930.cjs" in wf
    assert "playwright-core@" in wf


def test_the_node_check_is_wired_into_ci() -> None:
    workflow = (ROOT / ".github" / "workflows" / "validate.yml").read_text(encoding="utf-8")
    assert "node tests/rooms_view_1930.mjs" in workflow


def test_the_tooltip_floats_and_the_renderer_uses_no_dashboard_shell() -> None:
    warn = (FRONTEND / "ca_warn.js").read_text(encoding="utf-8")
    assert ".wi-tip{position:fixed" in warn, "a tooltip floats above the page, never inside the layout"
    view = (FRONTEND / "ca_rooms_view.js").read_text(encoding="utf-8")
    # the renderer is shared with the Home Assistant card: it depends only on CAI18N, CAWarn and CSS variables
    assert "ND." not in view
    assert "window.CARoomsView" in view
    # the removed blue steering box and the "outside its target today" line stay gone
    assert "steer-now" not in view and "outside_today" not in view
