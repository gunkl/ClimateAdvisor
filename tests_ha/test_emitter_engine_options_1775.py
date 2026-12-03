"""Issue #1775 (phase 3) against real Home Assistant: the engine selectors of Configure -> Advanced.

Occupant view: a home that chose radiators or underfloor heating is offered the "Radiator / underfloor model" as its
prediction engine and as the comparison line; a forced-air home never is. The two must differ. If the heating system
is switched back to forced air while the radiator model is chosen, the form shows the engine in effect (the default)
and nothing is lost until the form is saved. The label is translated in every shipped language.

Real Home Assistant: the options FlowManager, the schema and selector validation, the translation files.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import voluptuous as vol
from homeassistant.data_entry_flow import FlowResultType

pytestmark = pytest.mark.house

_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"


async def _open_advanced(house) -> dict:
    options = house.hass.config_entries.options
    result = await options.async_init(house.ca_entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await options.async_configure(result["flow_id"], {"next_step_id": "advanced"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "advanced"
    return result


def _field(result, name: str):
    return next(k for k in result["data_schema"].schema if str(k) == name)


def _offered(result, name: str) -> list[str]:
    return list(result["data_schema"].schema[_field(result, name)].config["options"])


def _default(result, name: str):
    return _field(result, name).default()


def _values(result) -> dict:
    """What the form shows now: every field's default."""
    return {str(k): k.default() for k in result["data_schema"].schema if k.default is not vol.UNDEFINED}


async def _house(make_house, **ca_config):
    return await make_house(units="us", profile="scripted", initial_indoor_f=72.0, ca_config=ca_config)


async def test_a_forced_air_zone_is_never_offered_the_radiator_model(make_house) -> None:
    house = await _house(make_house)
    form = await _open_advanced(house)
    assert _offered(form, "primary_engine") == ["v3", "v4"]
    assert _offered(form, "shadow_engine") == ["none", "v3", "v4"]
    with pytest.raises(vol.Invalid):  # HA's own selector validation refuses a value that is not offered
        form["data_schema"]({**_values(form), "primary_engine": "emitter"})


@pytest.mark.parametrize("system", ["radiators", "underfloor"])
async def test_a_radiators_or_underfloor_zone_is_offered_it_as_primary_and_comparison(make_house, system) -> None:
    house = await _house(make_house, heating_system=system)
    form = await _open_advanced(house)
    assert _offered(form, "primary_engine") == ["v3", "v4", "emitter"]
    assert _offered(form, "shadow_engine") == ["none", "v3", "v4", "emitter"]
    assert _default(form, "primary_engine") == "v4" and _default(form, "shadow_engine") == "none"


async def test_choosing_it_as_primary_saves_and_the_comparison_must_differ(make_house) -> None:
    house = await _house(make_house, heating_system="radiators")
    options = house.hass.config_entries.options

    async def submit(form: dict, primary: str, shadow: str) -> dict:
        return await options.async_configure(
            form["flow_id"], {**_values(form), "primary_engine": primary, "shadow_engine": shadow}
        )

    form = await _open_advanced(house)
    same = await submit(form, "emitter", "emitter")
    assert same["type"] is FlowResultType.FORM and same["errors"] == {"shadow_engine": "shadow_same_as_primary"}
    assert house.ca_entry.data.get("primary_engine") != "emitter"  # nothing saved
    saved = await submit(same, "emitter", "v4")
    assert saved["type"] is FlowResultType.MENU
    assert (house.ca_entry.data["primary_engine"], house.ca_entry.data["shadow_engine"]) == ("emitter", "v4")
    # the comparison alone
    form = await _open_advanced(house)
    assert _default(form, "primary_engine") == "emitter" and _default(form, "shadow_engine") == "v4"
    saved = await submit(form, "v4", "emitter")
    assert saved["type"] is FlowResultType.MENU
    assert (house.ca_entry.data["primary_engine"], house.ca_entry.data["shadow_engine"]) == ("v4", "emitter")


async def test_after_switching_to_forced_air_the_form_shows_the_engine_in_effect_and_keeps_the_choice(
    make_house,
) -> None:
    house = await _house(make_house, heating_system="radiators", primary_engine="emitter", shadow_engine="v4")
    house.hass.config_entries.async_update_entry(
        house.ca_entry, data={**house.ca_entry.data, "heating_system": "forced_air"}
    )
    form = await _open_advanced(house)
    assert _offered(form, "primary_engine") == ["v3", "v4"]
    assert _default(form, "primary_engine") == "v4" and _default(form, "shadow_engine") == "none"
    assert house.ca_entry.data["primary_engine"] == "emitter", "opening the form changes nothing"
    # back on radiators the stored choice is what the form shows again
    house.hass.config_entries.async_update_entry(
        house.ca_entry, data={**house.ca_entry.data, "heating_system": "underfloor"}
    )
    form = await _open_advanced(house)
    assert _default(form, "primary_engine") == "emitter" and _default(form, "shadow_engine") == "v4"


def test_the_engine_label_is_translated_in_every_language() -> None:
    langs = json.loads((_PKG / "frontend" / "i18n" / "index.json").read_text(encoding="utf-8"))["languages"]
    assert len(langs) == 17
    english = json.loads((_PKG / "translations" / "en.json").read_text(encoding="utf-8"))
    assert english["selector"]["prediction_engine"]["options"]["emitter"] == "Radiator / underfloor model"
    seen = {}
    for lang in langs:
        ha = json.loads((_PKG / "translations" / f"{lang}.json").read_text(encoding="utf-8"))
        label = ha["selector"]["prediction_engine"]["options"].get("emitter")
        assert label, lang
        settings = json.loads((_PKG / "frontend" / "i18n" / "settings" / f"{lang}.json").read_text(encoding="utf-8"))
        assert (
            settings["settings.enum.primary_engine.emitter"] == label == settings["settings.enum.shadow_engine.emitter"]
        )
        dash = json.loads((_PKG / "frontend" / "i18n" / "dashboard" / f"{lang}.json").read_text(encoding="utf-8"))
        assert dash["dashboard.chart.series.engine_emitter"] == label
        seen[lang] = label
    assert all(seen[lang] != seen["en"] for lang in langs if lang != "en"), "every language has its own wording"
