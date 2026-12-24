"""Issue #1928: one warning look across the dashboard.

A note about one item is the shared warning triangle (``ND.warnIcon`` in ``nd_core.js``) beside that item; only
banners that need the viewer to act stay boxes, and they start with the decorative ``ND.warnMark``. This test fails when
new code adds a warning box outside the allowed action-banner sites. The Node checks (``tests/warn_icon_1928.mjs``)
run the shipped helper; they run here when Node exists and in CI's i18n step (validate.yml).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "custom_components" / "climate_advisor" / "frontend"
VENDOR = {"chart.umd.min.js", "chartjs-plugin-zoom.min.js", "hammer.min.js", "intl-messageformat.iife.js"}
WARNING_KEY = "dashboard.core.warning"

# A warning box in frontend script: a "banner warn"/"banner bad" class, a note-box, or a warning-tinted background.
BOX = re.compile(r"banner\s+(?:warn|bad)\b|note-box|--warnbg|--badbg")

# The only places a warning box may be built, and how many times. Each is an action banner (the viewer must act or be
# told an action failed) or a reviewed exception. Adding a site here needs a reason.
ALLOWED_BOXES = {
    # Issue #1930: the Rooms dashboard card defines the colour names (--warnbg, --badbg, light and dark) for the shared
    # renderer inside its shadow root; it builds no box
    "ca_rooms_card.js": 4,
    # the AI limits check before a run (Cancel / Run anyway) and the two AI-failure notices (role="alert")
    "nd_analysis.js": 3,
    # the shared triangle's own fill colour (Issue #1930: the helper moved to ca_warn.js; nd_core.js delegates)
    "ca_warn.js": 1,
    # the Night card's "Not validated yet" box: shown only on the labelled sample plan; the card runs standalone without
    # nd_core.js (it uses only the page's CSS tokens, which its header comment lists), so it cannot use ND.warnIcon
    "nd_night_card.js": 2,
}

# Selectors in the dashboard stylesheet allowed a warning-tinted background.
ALLOWED_CSS = {".banner.warn", ".banner.bad", ".badge.changed", ".badge.sample", ".night .note-box"}


def _js() -> dict[str, str]:
    return {
        p.name: p.read_text(encoding="utf-8")
        for p in sorted(FRONTEND.glob("*.js"))
        if p.name not in VENDOR and ".min." not in p.name
    }


def _between(text: str, start: str, end: str) -> str:
    return text[text.index(start) : text.index(end, text.index(start))]


def test_no_warning_box_outside_the_allowed_action_banners() -> None:
    found = {name: len(BOX.findall(text)) for name, text in _js().items()}
    found = {k: v for k, v in found.items() if v}
    assert found == ALLOWED_BOXES, (
        "A note about one item uses ND.warnIcon(text) next to the item; only action banners may be boxes "
        f"(claude.md, Issue #1928). Found {found}, allowed {ALLOWED_BOXES}"
    )


def test_every_allowed_analysis_box_is_an_alert_banner_with_the_triangle() -> None:
    src = _js()["nd_analysis.js"].splitlines()
    sites = [i for i, ln in enumerate(src) if BOX.search(ln)]
    assert len(sites) == 3
    for i in sites:
        assert "alert" in src[i], src[i]
        assert "ND.warnMark()" in src[i] + src[i + 1], src[i]  # the triangle starts the banner (same or next line)


def test_the_helper_box_hits_are_the_triangle_itself() -> None:
    helper = _js()["ca_warn.js"]
    svg = _between(helper, "var WARN_SVG", "var INFO_SVG")
    assert len(BOX.findall(svg)) == ALLOWED_BOXES["ca_warn.js"]


def test_the_stylesheet_tints_only_the_allowed_selectors() -> None:
    html = (FRONTEND / "new_dashboard.html").read_text(encoding="utf-8")
    style = html[html.index("<style") : html.index("</style>")]
    tinted = set()
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", style):
        if re.search(r"background(?:-color)?\s*:\s*var\(--(?:warnbg|badbg)\)", m.group(2)):
            sel = m.group(1).strip().splitlines()[-1].strip()
            tinted.update(s.strip() for s in sel.split(","))
    assert tinted <= ALLOWED_CSS, tinted - ALLOWED_CSS


def test_the_shared_helper_exists_and_escapes_its_text() -> None:
    """Issue #1930: the helper lives in ca_warn.js (shared with the Rooms view and its dashboard card); ND.warnIcon and
    ND.warnMark delegate to it, and the page loads it before nd_core.js."""
    core = _js()["nd_core.js"]
    assert "ND.warnMark = function () { return window.CAWarn.mark(); };" in core
    assert "ND.warnIcon = function (text) { return window.CAWarn.icon(text); };" in core
    html = (FRONTEND / "new_dashboard.html").read_text(encoding="utf-8")
    assert html.index("<script>CAPage.script('ca_warn.js');</script>") < html.index(
        "<script>CAPage.script('nd_core.js');</script>"
    )
    helper = _js()["ca_warn.js"]
    wrap = _between(helper, "function wrap(", "var CAWarn")
    assert '<button type="button" class="wi-btn"' in wrap and "aria-describedby" in wrap
    assert 'role="tooltip"' in wrap and " hidden>" in wrap and "esc(text)" in wrap
    assert f"I().t('{WARNING_KEY}')" in helper
    assert "I().esc(s == null ? '' : String(s))" in helper
    mark = _between(helper, "mark: function", "css:")
    assert 'aria-hidden="true"' in mark and "<button" not in mark
    # tap toggles, Escape and a click elsewhere close, one open at a time, events from inside a shadow root
    bind = _between(helper, "function follow(", "})();")
    for frag in ("'mouseover'", "'focusin'", "'click'", "e.key === 'Escape'", "hide(open)"):
        assert frag in bind, frag
    assert "composedPath" in helper
    # floats above the page, kept inside the viewport
    place = _between(helper, "function place(", "function show(")
    assert "Math.min(280" in place and "vw - wd - 8" in place
    assert ".wi-tip{position:fixed" in helper


def test_action_banners_start_with_the_triangle_and_info_banners_do_not() -> None:
    core = _js()["nd_core.js"]
    render = _between(core, "ND.renderBanners = function", "ND.loadExtra")
    assert "(b.level === 'info' ? '' : ND.warnMark())" in render


def test_item_notes_are_triangles_beside_their_item() -> None:
    nd = _js()["nd_analysis.js"]
    activity = _between(nd, "function activityHtml(", "async function runActivity(")
    assert "ND.warnIcon(CAI18N.tw(resp.whf_warning_msg))" in activity
    assert "(c === 'event' ? whf : '')" in activity  # on the Event column heading
    report = _between(nd, "function renderReport(", "function formatReport(")
    for frag in ("T('rep.truncated_empty')", "T('rep.truncated')", "csn, ecn]", "ND.warnIcon(x)", "rep-top"):
        assert frag in report, frag


def test_the_rule_is_in_claude_md() -> None:
    text = (ROOT / "claude.md").read_text(encoding="utf-8")
    assert "ND.warnIcon" in text and "ND.warnMark" in text and "test_warning_triangle_1928" in text


def test_the_button_name_is_translated_in_every_language() -> None:
    langs = json.loads((FRONTEND / "i18n" / "index.json").read_text(encoding="utf-8"))["languages"]
    for lang in langs:
        cat = json.loads((FRONTEND / "i18n" / "dashboard" / f"{lang}.json").read_text(encoding="utf-8"))
        assert cat.get(WARNING_KEY, "").strip(), lang


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_warn_icon_node_checks_pass() -> None:
    r = subprocess.run(  # noqa: S603
        ["node", str(ROOT / "tests" / "warn_icon_1928.mjs")],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr + r.stdout


def test_the_node_check_is_wired_into_ci() -> None:
    workflow = (ROOT / ".github" / "workflows" / "validate.yml").read_text(encoding="utf-8")
    assert "node tests/warn_icon_1928.mjs" in workflow
