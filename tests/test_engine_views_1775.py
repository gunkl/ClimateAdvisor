"""Issue #1775 (phase 3): the Analysis headline miss and the read-only Settings tab follow the engine in force, and the
Prediction accuracy tiles lead with the radiator / underfloor model when it is the main engine.

The Node checks (``tests/engine_views_1775.mjs``) run here when Node exists and in CI's i18n step. The accuracy
view needs a full browser to mount, so its tile choice is pinned from the source, as ``test_prediction_accuracy_page``
does.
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
PA_VIEW = (FRONTEND / "pa_view.js").read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_analysis_and_settings_engine_views_checks_pass() -> None:
    r = subprocess.run(
        ["node", str(ROOT / "tests" / "engine_views_1775.mjs")], capture_output=True, text=True, timeout=120
    )  # noqa: S603, S607
    assert r.returncode == 0, r.stderr + r.stdout


def test_the_accuracy_tiles_lead_with_the_main_engine_including_the_emitter_model() -> None:
    start = PA_VIEW.index("function renderTiles()")
    body = PA_VIEW[start : start + 4000]
    assert "primaryId === 'emitter' ? 'emitter'" in body, "the emitter as the main engine is its own lead"
    assert "selected === 'emitter' ? [emitterLead, v4Miss, v3Miss]" in body
    assert "engineName('emitter')" in body, "the lead tile is named with its role (main engine)"
    assert "T('tile.emitter_where')" in body
    assert "shadowId === 'emitter' ? engineLabel('emitter') : shadowId" in body, "a comparison emitter has its name"


def test_the_new_view_words_are_catalog_text_in_every_language() -> None:
    langs = json.loads((FRONTEND / "i18n" / "index.json").read_text(encoding="utf-8"))["languages"]
    for area, key in (("dashboard", "dashboard.pa.tile.emitter_where"), ("settings", "settings.engine_in_use")):
        en = json.loads((FRONTEND / "i18n" / area / "en.json").read_text(encoding="utf-8"))[key]
        for lang in langs:
            text = json.loads((FRONTEND / "i18n" / area / f"{lang}.json").read_text(encoding="utf-8"))[key]
            assert text.strip(), (area, lang)
            assert set(re.findall(r"\{(\w+)\}", text)) == set(re.findall(r"\{(\w+)\}", en)), (area, lang)
            if lang != "en":
                assert text != en, (area, lang, "not translated")
