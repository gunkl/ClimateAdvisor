"""Issue #1353 (R3a PR 5): the Rooms panel's rendering logic and its catalog words.

The Node checks (``tests/rooms_panel_1353.mjs``) run here when Node exists and in CI's i18n step (validate.yml). The
Playwright specs (``tests/ui/rooms-panel-1353.spec.js``) drive the real page and are not in CI.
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


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_rooms_panel_node_checks_pass() -> None:
    r = subprocess.run(
        ["node", str(ROOT / "tests" / "rooms_panel_1353.mjs")], capture_output=True, text=True, timeout=120
    )  # noqa: S603, S607
    assert r.returncode == 0, r.stderr + r.stdout


def test_the_node_check_is_wired_into_ci() -> None:
    workflow = (ROOT / ".github" / "workflows" / "validate.yml").read_text(encoding="utf-8")
    assert "node tests/rooms_panel_1353.mjs" in workflow


def _arg_names(text: str) -> set[str]:
    """The message's argument names (Issue #1587 step 4: parsed, so a one-word select branch is not taken for one)."""
    from custom_components.climate_advisor import i18n

    names: set[str] = set()

    def walk(nodes) -> None:
        for node in nodes:
            if node[0] != "lit" and len(node) > 1 and isinstance(node[1], str):
                names.add(node[1])
            for part in node[2:]:
                if isinstance(part, dict):
                    for branch in part.values():
                        walk(branch)

    walk(i18n.parse_message(text))
    return names


def _catalog(lang: str) -> dict[str, str]:
    path = FRONTEND / "i18n" / "dashboard" / f"{lang}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_every_rooms_word_is_translated_with_the_same_arguments_in_every_language() -> None:
    langs = json.loads((FRONTEND / "i18n" / "index.json").read_text(encoding="utf-8"))["languages"]
    en = {k: v for k, v in _catalog("en").items() if k.startswith("dashboard.rooms.")}
    # #1353 step 4: + top_title, top_item, pattern.grows_on_long_runs, pattern.steady; #1587 steps 2-3: + 2;
    # #1587 step 4: + 12 blower.*; #1587 step 5: + blower.runs_on, runs_off, balancing, would_help;
    # #1903: + 54 steer.* (the Steering section); #1903 follow-up: + steer.history_gap, steer.history_push_none
    # Analysis redesign: - 14 (cell, top_title, top_item, the two offset columns, steer.on/off/push/push_none,
    # note.clamped, history_note, history_push_none, chart_push_title/label) + 17 (gap, two row tags, the steering
    # sentence: steer.lab, 5 steer.now.*, 3 steer.why.*; steer.count, off_note, offset_def, legend, blower.learned)
    # #1930 (shared rooms renderer): - 28 (the steering box and tags, the old columns, caption, trend, sub/how, empty
    # and learning words) + 58 (timeline, key, table, Learning, pill, caution, signals section, room_line, how_between)
    # #2177: + blower.now_hvac
    assert len(en) == 158
    for lang in langs:
        cat = _catalog(lang)
        for key, english in en.items():
            text = cat[key]
            assert text.strip(), (lang, key)
            assert _arg_names(text) == _arg_names(english), (lang, key)
            if lang != "en" and len(english) > 25:  # short words may be the same in a language (Comfort, Trend)
                assert text != english, (lang, key, "not translated")


def test_the_panel_says_it_is_advice_in_the_markup_and_the_catalog() -> None:
    html = (FRONTEND / "new_dashboard.html").read_text(encoding="utf-8")
    assert 'id="analysis-rooms"' in html and 'aria-labelledby="an-rooms-h"' in html
    assert "<script>CAPage.script('nd_rooms.js');</script>" in html
    # #1930: the shared renderer (and its tooltip helper) load before the panel that uses them
    assert html.index("<script>CAPage.script('ca_warn.js');</script>") < html.index(
        "<script>CAPage.script('nd_core.js');</script>"
    )
    assert html.index("<script>CAPage.script('ca_rooms_view.js');</script>") < html.index(
        "<script>CAPage.script('nd_rooms.js');</script>"
    )
    note = _catalog("en")["dashboard.rooms.advice_note"]
    assert "never moves a register" in note and "Advice only" in note


def test_the_panel_only_reads_the_rooms_endpoint() -> None:
    source = (FRONTEND / "nd_rooms.js").read_text(encoding="utf-8")
    assert re.findall(r"ND\.(?:api|post)\('([^']+)'", source) == ["rooms"]
    assert "ND.post" not in source
    # #1930: the renderer only draws what it is given; it never calls the API
    view = (FRONTEND / "ca_rooms_view.js").read_text(encoding="utf-8")
    assert "ND." not in view and "fetch(" not in view
