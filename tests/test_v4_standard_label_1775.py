"""The v4 engine's occupant-facing name is "Standard model (v4)" (Issue #1775, display only).

The engine id, option values and every key stay ``v4``; only the shown text changed. The pickers use the roomy
"Standard model (forced air / heat pump) (v4)" so the two engines read as a pair ("Radiator / underfloor model").
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.climate_advisor import prediction_engines as pe

PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"
LANGS = json.loads((PKG / "frontend" / "i18n" / "index.json").read_text(encoding="utf-8"))["languages"]


def _area(area: str, lang: str) -> dict[str, str]:
    return json.loads((PKG / "frontend" / "i18n" / area / f"{lang}.json").read_text(encoding="utf-8"))


def test_engine_label_and_ids() -> None:
    assert pe.ENGINES["v4"].label == "Standard model (v4)"
    assert pe.ENGINES["v4"].id == "v4"
    assert pe.ENGINES["v3"].label == "v3"
    # the stored values are untouched; the radiator / underfloor model is offered only with its heating system (phase 3)
    assert [i for i, _ in pe.options(False)] == ["v3", "v4"]
    assert [i for i, _ in pe.options(False, {"heating_system": "radiators"})] == ["v3", "v4", "emitter"]


def test_engine_state_text_uses_the_label() -> None:
    state = pe.engine_state(object(), {"primary_engine": "v4"})
    assert {e["id"]: e["label"] for e in state["engines"]}["v4"] == "Standard model (v4)"


def test_english_picker_labels_and_pairing() -> None:
    full = "Standard model (forced air / heat pump) (v4)"
    settings = _area("settings", "en")
    assert settings["settings.enum.primary_engine.v4"] == full
    assert settings["settings.enum.shadow_engine.v4"] == full
    assert settings["settings.enum.primary_engine.v3"] == "v3"
    ha = json.loads((PKG / "strings.json").read_text(encoding="utf-8"))
    assert ha["selector"]["prediction_engine"]["options"] == {
        "none": "None",
        "v3": "v3",
        "v4": full,
        "emitter": "Radiator / underfloor model",
    }
    dash = _area("dashboard", "en")
    assert dash["dashboard.debug.group.emitter"].startswith("Radiator / underfloor model")
    assert "Radiator / underfloor model {emitter} · Standard model (v4) {v4}" in dash["dashboard.debug.emitter.v.bias"]


@pytest.mark.parametrize("lang", LANGS)
def test_every_locale_shows_the_new_name(lang: str) -> None:
    settings = _area("settings", lang)
    ha = json.loads((PKG / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
    shown = [
        settings["settings.enum.primary_engine.v4"],
        settings["settings.enum.shadow_engine.v4"],
        ha["selector"]["prediction_engine"]["options"]["v4"],
    ]
    dash = _area("dashboard", lang)
    short = [
        dash[k] for k in ("dashboard.pa.gate.th.v4", "dashboard.chart.series.engine_v4", "dashboard.pa.engine.v4_name")
    ]
    for text in shown + short:
        assert text.strip() not in ("v4", "")  # never the bare id again
        assert "v4" in text  # the recognisable qualifier stays
    assert len({short[0], short[1], short[2]}) == 1  # one compact name everywhere
    assert shown[0] == shown[1] == shown[2]  # one roomy name in every picker
    assert len(shown[0]) > len(short[0])  # the roomy form carries the heating-system qualifier
    assert dash["dashboard.debug.engine_v4_name"] == short[0]
