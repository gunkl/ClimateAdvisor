"""Issue #1230 R6a, reworked for the classic dashboard's removal (Issue #1762): the panel opens the one dashboard.

Occupant: opening Climate Advisor shows the dashboard. An old bookmark, a cached panel URL, ``?classic=1`` or the
"classic" choice an older version stored in this browser all land on it, with deep links (``#analysis``,
``#settings/...``) still working. The redirect rule runs for real in a browser (tests/ui/entry.spec.js); here the
exact rule and the "classic is gone" invariants are pinned.
"""

from __future__ import annotations

import re
from pathlib import Path

from custom_components.climate_advisor.const import PANEL_FRONTEND_PATH, PANEL_URL
from tools.sim_harness.build_coordinator import build_headless_multi_zone

ROOT = Path(__file__).resolve().parent.parent
FE = ROOT / "custom_components" / "climate_advisor" / "frontend"
ENTRY = (FE / "entry.html").read_text(encoding="utf-8")
STUB = (FE / "index.html").read_text(encoding="utf-8")
CORE = (FE / "nd_core.js").read_text(encoding="utf-8")
NEW = (FE / "new_dashboard.html").read_text(encoding="utf-8")


def test_entry_redirects_to_the_dashboard_keeping_hash_and_query():
    assert "var target = 'new_dashboard.html' + carryQuery(location.search) + (location.hash || '');" in ENTRY
    # a leftover classic=1 is dropped from the carried query, every other parameter (v=, zone=, lang=) stays
    assert "p !== 'classic=1'" in ENTRY
    # hash and query carried over, no history entry, no flash (nothing but a plain placeholder rendered)
    assert "location.hash" in ENTRY
    assert "location.replace(target)" in ENTRY
    assert "<noscript>" in ENTRY  # still reachable without script
    assert not re.search(r'(?:src|href)="https?://', ENTRY)


def test_classic_dashboard_is_gone_everywhere_in_the_frontend():
    """No page, script or link names the removed page or its stored choice (an older stored 'classic' is ignored)."""
    for page in (*FE.glob("*.html"), *FE.glob("*.js")):
        if page.name == "intl-messageformat.iife.js" or ".min." in page.name:
            continue
        text = page.read_text(encoding="utf-8")
        assert "index.html" not in text, page.name
        if page.name != "new_dashboard.html":  # it keeps one inert hidden anchor, see below
            assert "back-classic" not in text, page.name
        if page.name not in ("entry.html", "nd_core.js"):  # these two say why / remove the old stored choice
            assert "climate_advisor_dashboard" not in text, page.name
    assert "localStorage" not in ENTRY  # the stored choice is not read any more
    assert "PREF_KEY" not in CORE and "removeItem('climate_advisor_dashboard')" in CORE  # one-time clean-up
    # an older cached nd_core.js still looks this element up: it must stay (inert, hidden) for a few releases
    assert '<a id="back-classic" hidden></a>' in NEW


def test_index_html_is_a_redirect_only_stub():
    """The old URL (bookmarks, copy-over installs) forwards to the dashboard and renders nothing."""
    assert "location.replace('entry.html' + location.search + location.hash)" in STUB
    for forbidden in (
        "innerHTML",
        "fetch(",
        "XMLHttpRequest",
        "localStorage",
        "<script src",
        "/api/",
        "document.write",
    ):
        assert forbidden not in STUB, forbidden
    assert len(STUB.splitlines()) < 20


def test_panel_opens_entry_and_the_dashboard_is_served():
    zones, fake_hass, _ = build_headless_multi_zone(zone_count=1)
    assert len(zones) == 1
    url = fake_hass.data["_panels"][PANEL_FRONTEND_PATH]["config"]["url"]
    assert re.fullmatch(rf"{re.escape(PANEL_URL)}/entry\.html\?v=[0-9a-f]{{8}}", url)
    # the static path is the whole frontend folder, so entry and the dashboard are served
    src = (ROOT / "custom_components" / "climate_advisor" / "__init__.py").read_text(encoding="utf-8")
    assert "StaticPathConfig(PANEL_URL, str(frontend_path), cache_headers=False)" in src
    for name in ("entry.html", "new_dashboard.html"):
        assert (FE / name).is_file()
