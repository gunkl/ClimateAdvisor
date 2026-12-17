"""UX review cleanup (pre-1.0): wording guards that hold in all 17 languages.

* no bare "v4" in occupant text: the Standard model is named "Standard model (v4)" (a label) or just "the Standard
  model" in a sentence, and engine-neutral wording is used where the sentence is about any engine (chart look-ahead
  row, which also shows for the Radiator / underfloor model);
* no issue numbers in occupant text (they stay in code comments and docs);
* the engine names read the same in the dropdown, the dashboard and the HA catalog;
* the Radiator / underfloor model's fit reason is a code with its own sentence in every language;
* ja / zh: no ASCII space after the full stop, no half-width parenthesis next to a full-width one.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from custom_components.climate_advisor import emitter_shadow

PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"
FRONTEND = PKG / "frontend"
LANGS = json.loads((FRONTEND / "i18n" / "index.json").read_text(encoding="utf-8"))["languages"]
AREAS = json.loads((FRONTEND / "i18n" / "index.json").read_text(encoding="utf-8"))["areas"]

# a bare engine id: not inside a placeholder / key / path, and not part of a longer token
BARE_V4 = re.compile(r"(?<![A-Za-z0-9_{#.:/-])v4(?![A-Za-z0-9_}/-]|[.:]\S)")
# the only places the id may be written in a sentence: the label's tag, "Standard model (v4)" / "（v4）"
TAG = re.compile(r"\s?[（(]v4[）)]")
ISSUE_NUMBER = re.compile(r"#\d{3,5}|Issue\s+#?\d|\bissue\s+\d{3,5}", re.IGNORECASE)


def _walk(node: object, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _walk(value, f"{path}.{key}")
    elif isinstance(node, str):
        yield path, node


def _catalogs(lang: str) -> Iterator[tuple[str, str]]:
    for area in AREAS:
        yield from _walk(json.loads((FRONTEND / "i18n" / area / f"{lang}.json").read_text(encoding="utf-8")), area)
    ha = json.loads((PKG / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
    yield from _walk(ha, "ha")


@pytest.mark.parametrize("lang", LANGS)
def test_no_bare_v4_in_occupant_text(lang: str) -> None:
    bad = [(k, v) for k, v in _catalogs(lang) if BARE_V4.search(TAG.sub("", v))]
    assert not bad, bad[:5]


def test_the_chart_look_ahead_row_is_engine_neutral_in_english() -> None:
    """The row shows under the Radiator / underfloor model too, so it must not name another engine."""
    chart = json.loads((FRONTEND / "i18n" / "dashboard" / "en.json").read_text(encoding="utf-8"))
    for key in (
        "label", "help", "subhelp", "btn_title", "btn_title_none", "none_span", "none_view", "none_yet",
    ):  # fmt: skip
        text = chart[f"dashboard.chart.lead.{key}"]
        assert "v4" not in text and "Standard model" not in text, (key, text)
    assert "Standard model" not in chart["dashboard.chart.empty.v4_other_leads"]
    assert (
        chart["dashboard.chart.lead.label"]
        in chart["dashboard.chart.empty.v4_other_leads"].replace("“", "").replace("”", "")
        or chart["dashboard.chart.lead.label"].split(":")[0] in chart["dashboard.chart.empty.v4_other_leads"]
    )


def test_the_english_chart_table_in_chart_v2_has_no_bare_v4() -> None:
    src = (FRONTEND / "chart_v2.js").read_text(encoding="utf-8")
    table = src[src.index("/* EN-BEGIN */") : src.index("/* EN-END */")]
    assert not [line for line in table.splitlines() if BARE_V4.search(TAG.sub("", line.split(": ", 1)[-1]))]


@pytest.mark.parametrize("lang", LANGS)
def test_no_issue_numbers_in_occupant_text(lang: str) -> None:
    bad = [(k, v[:80]) for k, v in _catalogs(lang) if ISSUE_NUMBER.search(v)]
    assert not bad, bad[:5]


@pytest.mark.parametrize("lang", ["ja", "zh-Hans", "zh-Hant"])
def test_cjk_text_has_no_ascii_space_after_the_full_stop_and_no_mixed_parentheses(lang: str) -> None:
    spaced = [k for k, v in _catalogs(lang) if "。 " in v]
    assert not spaced, spaced
    mixed = [k for k, v in _catalogs(lang) if re.search(r"（v4）\(|\)（|）\(", v)]
    assert not mixed, mixed


@pytest.mark.parametrize("lang", LANGS)
def test_the_rooms_advice_note_has_a_valve_variant_in_every_language(lang: str) -> None:
    # Issue #1930: the Rooms table caption no longer names register advice; the advice note keeps the valve variant
    dash = json.loads((FRONTEND / "i18n" / "dashboard" / f"{lang}.json").read_text(encoding="utf-8"))
    assert (
        dash["dashboard.rooms.advice_note_valve"].strip()
        and dash["dashboard.rooms.advice_note_valve"] != dash["dashboard.rooms.advice_note"]
    )


@pytest.mark.parametrize("lang", LANGS)
def test_the_standard_model_has_one_name_in_the_dropdown_the_dashboard_and_ha(lang: str) -> None:
    dash = json.loads((FRONTEND / "i18n" / "dashboard" / f"{lang}.json").read_text(encoding="utf-8"))
    settings = json.loads((FRONTEND / "i18n" / "settings" / f"{lang}.json").read_text(encoding="utf-8"))
    ha = json.loads((PKG / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
    name = dash["dashboard.debug.engine_v4_name"]
    assert dash["dashboard.chart.series.engine_v4"] == dash["dashboard.debug.engine_v4_name"] == name
    assert settings["settings.enum.primary_engine.v4"] == settings["settings.enum.shadow_engine.v4"] == name
    assert ha["selector"]["prediction_engine"]["options"]["v4"] == name
    assert "forced air" not in name.lower() or lang != "en"


@pytest.mark.parametrize("lang", LANGS)
def test_the_engine_help_says_where_the_radiator_model_appears(lang: str) -> None:
    """A forced-air user sees the help but not the option: the help names the setting that unlocks it."""
    ha = json.loads((PKG / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
    settings = json.loads((FRONTEND / "i18n" / "settings" / f"{lang}.json").read_text(encoding="utf-8"))
    core = ha["options"]["step"]["core"]["title"]
    label = ha["options"]["step"]["core"]["data"]["heating_system"]
    dd = ha["options"]["step"]["advanced"]["data_description"]
    for text in (dd["primary_engine"], dd["shadow_engine"]):  # the options flow: Core Settings
        assert core in text and label in text, (lang, text[-160:])
    group = settings["settings.group.equipment.title"]  # the dashboard Settings page: the Equipment group
    for key in ("settings.primary_engine.description", "settings.shadow_engine.description"):
        assert group in settings[key] and core not in settings[key], (lang, settings[key][-160:])
    texts = [dd["primary_engine"], dd["shadow_engine"], *(settings[k] for k in (
        "settings.primary_engine.description", "settings.shadow_engine.description"))]  # fmt: skip
    if lang == "en":
        assert all("is available for radiator" not in t for t in texts)


CODES = ("under_min_days", "diverged", "no_skill", "under_ok_days", "no_heat", "few_starts")


@pytest.mark.parametrize("lang", LANGS)
def test_every_fit_reason_code_and_grade_has_a_sentence_in_every_language(lang: str) -> None:
    dash = json.loads((FRONTEND / "i18n" / "dashboard" / f"{lang}.json").read_text(encoding="utf-8"))
    for code in CODES:
        assert dash[f"dashboard.debug.emitter.reason.{code}"].strip(), code
    for grade in ("low", "ok"):
        assert dash[f"dashboard.debug.emitter.v.confidence.{grade}"].strip(), grade
    assert "{reason}" in dash["dashboard.debug.emitter.v.no_model_reason"]
    assert {"{when}", "{confidence}", "{reason}"} <= set(
        re.findall(r"\{\w+\}", dash["dashboard.debug.emitter.v.model_reason"])
    )


def test_reason_code_covers_every_reason_the_fit_can_store() -> None:
    texts = {
        "under 3 days of samples": "under_min_days",
        "too few samples": "under_min_days",
        "too few anchors": "under_min_days",
        "fit diverged": "diverged",
        "non-finite initial cost": "diverged",
        "does not beat no-change at 4 h by 10 %": "no_skill",
        "under 10 days of samples": "under_ok_days",
        "heating not yet observed": "no_heat",
        "too few accepted thermostat starts in heating": "few_starts",
    }
    for text, code in texts.items():
        assert emitter_shadow.reason_code(text) == code, text
    assert emitter_shadow.reason_code("") is None and emitter_shadow.reason_code(None) is None
    assert emitter_shadow.reason_code("something new") is None  # an unknown text shows no reason, never English prose
    assert set(texts.values()) == set(CODES)


def test_the_summary_carries_the_reason_code_next_to_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from custom_components.climate_advisor import predictor_emitter

    def model(reason: str) -> SimpleNamespace:
        fit = {"reason": reason, "span_days": 2.0, "n_anchors": 9}
        return SimpleNamespace(confidence="none", fitted_at="2026-01-02T03:15:00+00:00", primary="x", fit=fit)

    monkeypatch.setattr(predictor_emitter, "emitter_diagnostics", lambda _m: {})
    for reason, code in (
        ("fit diverged", "diverged"),
        ("does not beat no-change at 4 h by 10 %", "no_skill"),
        ("", None),
    ):
        monkeypatch.setattr(predictor_emitter, "from_dict", lambda _d, r=reason: model(r))
        summary = emitter_shadow.model_summary({"schema_version": 1})
        assert summary["has_model"] is True
        assert summary["reason_code"] == code and summary["reason"] == (reason or None)


def test_the_emitter_chip_is_announced_as_the_radiator_model_not_the_standard_model() -> None:
    """chart_v2.js predAria: an ``emitter:`` line picks ``aria.what_emitter``, before the Standard model fallbacks."""
    src = (FRONTEND / "chart_v2.js").read_text(encoding="utf-8")
    body = src[src.index("const predAria = s => {") :]
    body = body[: body.index("};")]
    assert body.index("aria.what_emitter") < body.index("aria.what_hist") < body.index("aria.what_plan")
    assert "s.id.startsWith('emitter:') ? 'aria.what_emitter'" in body
    en = json.loads((FRONTEND / "i18n" / "dashboard" / "en.json").read_text(encoding="utf-8"))
    assert en["dashboard.chart.aria.what_emitter"] == "Radiator / underfloor model forecast with plan"
    assert "(v4)" not in en["dashboard.chart.aria.what_plan"] + en["dashboard.chart.aria.what_hist"]


def test_the_accuracy_page_names_the_comparison_engine_not_its_raw_id() -> None:
    src = (FRONTEND / "pa_view.js").read_text(encoding="utf-8")
    assert "shadow: shadowId === 'none' ? 'none' : engineLabel(shadowId)" in src
    assert "shadow: shadowId }" not in src
