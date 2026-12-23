"""Issue #1930: the Rooms card for any Home Assistant dashboard (``custom:climate-advisor-rooms-card``).

The integration adds the card's script to every dashboard page once per Home Assistant run, with the version in the
URL, through the REAL ``async_setup_entry()`` (``build_headless_multi_zone``). The card element itself is checked in
Node (``tests/rooms_card_1930.mjs``, with a fake ``hass`` and a stand-in renderer), run here when Node exists and in
CI's i18n step.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from custom_components.climate_advisor.const import PANEL_URL, ROOMS_CARD_FILE, VERSION
from tools.sim_harness._loop import run_coro
from tools.sim_harness.build_coordinator import async_unload_entry_like_ha, build_headless_multi_zone

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "custom_components" / "climate_advisor"
FRONTEND = PKG / "frontend"
CARD = FRONTEND / ROOMS_CARD_FILE
CARD_URL = f"{PANEL_URL}/{ROOMS_CARD_FILE}?v={VERSION}"
CARD_KEY_PREFIX = "dashboard.rooms_card."


def test_card_script_is_registered_once_with_the_version_across_two_zones() -> None:
    _zones, fake_hass, _scheduler = build_headless_multi_zone(zone_count=2)
    assert fake_hass.data.get("_extra_js_urls") == [CARD_URL]
    assert "?v=" + VERSION in CARD_URL


def test_card_script_is_not_registered_again_after_the_last_zone_unloads_and_returns() -> None:
    """Once per Home Assistant run: unloading every zone and setting one up again adds nothing."""
    zones, fake_hass, _scheduler = build_headless_multi_zone(zone_count=1)
    entry = zones["zone_0"]["entry"]
    run_coro(async_unload_entry_like_ha(fake_hass, entry))
    from custom_components.climate_advisor import _ROOMS_CARD_HASS_DATA_KEY, _register_rooms_card

    assert fake_hass.data.get(_ROOMS_CARD_HASS_DATA_KEY) is True  # kept, unlike the panel flag
    _register_rooms_card(fake_hass)  # what the next zone's setup runs
    assert fake_hass.data.get("_extra_js_urls") == [CARD_URL]


def test_the_card_file_is_served_from_the_panel_folder() -> None:
    assert CARD.is_file()
    text = CARD.read_text(encoding="utf-8")
    assert "customElements.define(type, class extends ZoneCard" in text
    assert "'climate-advisor-rooms-card'" in text


def test_the_card_file_names_no_outside_address() -> None:
    """No external URLs: everything the card loads comes from its own folder on the Home Assistant server."""
    text = CARD.read_text(encoding="utf-8")
    assert not re.search(r"https?:|//[a-z0-9.-]+\.[a-z]{2,}", text, re.I), "the card must not name an outside address"
    assert "import " not in text.replace("import.meta.url", ""), "no imports: plain JS, no build step"


def test_manifest_and_const_versions_agree() -> None:
    manifest = json.loads((PKG / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == VERSION
    assert "frontend" in manifest.get("after_dependencies", [])


def test_every_card_word_is_in_all_languages() -> None:
    langs = json.loads((FRONTEND / "i18n" / "index.json").read_text(encoding="utf-8"))["languages"]
    en = json.loads((FRONTEND / "i18n" / "dashboard" / "en.json").read_text(encoding="utf-8"))
    keys = {k for k in en if k.startswith(CARD_KEY_PREFIX)}
    assert len(keys) == 10
    text = CARD.read_text(encoding="utf-8")
    for key in keys:  # referenced by its full name in the card (statically)
        assert f"'{key}'" in text, key
    for lang in langs:
        cat = json.loads((FRONTEND / "i18n" / "dashboard" / f"{lang}.json").read_text(encoding="utf-8"))
        missing = keys - set(cat)
        assert not missing, (lang, missing)


@pytest.mark.parametrize("card", ["rooms", "schedule"])
def test_readme_shows_the_card_yaml(card: str) -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"type: custom:climate-advisor-{card}-card" in readme
    assert "entry_id:" in readme


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_rooms_card_node_checks_pass() -> None:
    r = subprocess.run(  # noqa: S603, S607
        ["node", str(ROOT / "tests" / "rooms_card_1930.mjs")], capture_output=True, text=True, timeout=120
    )
    assert r.returncode == 0, r.stderr + r.stdout


def test_the_node_check_is_wired_into_ci() -> None:
    workflow = (ROOT / ".github" / "workflows" / "validate.yml").read_text(encoding="utf-8")
    assert "node tests/rooms_card_1930.mjs" in workflow
