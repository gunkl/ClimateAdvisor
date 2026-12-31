"""DRY review B: one copy of each rule, and the dashboard shows what Python decided.

* F2: the settings payload carries ``effective`` on the two engine rows (``prediction_engines.primary_id`` /
  ``shadow_id``) and the Settings tab shows it (a Python / JS agreement run through Node when it is installed).
* F3: ``observations.learning_health(for_display=True)`` sends ``skips`` / ``skipped`` / ``last_skip``; the Analysis
  card and the investigator context read them.
* F5: ``rooms.main_indoor_entity`` is the one main-entity rule, and the live room offset reads the main sensor the
  way the resolver (and so the Rooms panel's ``indoor_sensors``) does.
* Nit: ``is_emitter_system`` has one copy.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor import prediction_engines, room_balance, rooms
from custom_components.climate_advisor.api import ClimateAdvisorConfigView
from custom_components.climate_advisor.const import (
    OBS_TYPE_HVAC_HEAT,
    OBS_TYPE_PASSIVE_DECAY,
    REJECT_ABANDONED,
    REJECT_STRETCH_ENDED,
)
from custom_components.climate_advisor.indoor_temp import read_indoor_sensors_f
from tests.test_learning_display_1775 import _health_coord
from tests.test_room_tracker_1353 import NOW, ROOM, _state, _tracker

ROOT = Path(__file__).resolve().parent.parent
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")


def _node(tmp_path: Path, payload: dict) -> str:
    path = tmp_path / "payload.json"
    path.write_text(json.dumps(payload))
    r = subprocess.run(  # noqa: S603
        ["node", str(ROOT / "tests" / "py_js_agreement_dryb.mjs"), str(path)],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr + r.stdout
    return str(json.loads(r.stdout.strip().splitlines()[-1])["text"])


# --- F2: effective engine
def _settings(config: dict) -> dict[str, dict]:
    coord = MagicMock()
    coord.config = config
    coord.sensor_health.outdoor_reason = None
    coord.predictions.effective_engines.side_effect = lambda: {
        "primary_engine": prediction_engines.primary_id(config),
        "shadow_engine": prediction_engines.shadow_id(config),
    }
    from tests.test_api import _make_view_request

    resp = asyncio.run(ClimateAdvisorConfigView().get(_make_view_request(coord)))
    return {s["key"]: s for s in resp.json_data["settings"]}


SCENARIOS = [
    # (config, effective primary, effective comparison)
    ({"heating_system": "forced_air", "primary_engine": "v4", "shadow_engine": "v3"}, "v4", "v3"),
    ({"heating_system": "forced_air", "primary_engine": "emitter", "shadow_engine": "v4"}, "v4", "none"),
    ({"heating_system": "forced_air", "primary_engine": "v4", "shadow_engine": "emitter"}, "v4", "none"),
    ({"heating_system": "radiators", "primary_engine": "emitter", "shadow_engine": "v4"}, "emitter", "v4"),
    ({"heating_system": "radiators", "primary_engine": "emitter", "shadow_engine": "emitter"}, "emitter", "none"),
    ({"heating_system": "forced_air", "primary_engine": "v3", "shadow_engine": "v3"}, "v3", "none"),
    ({"heating_system": "forced_air", "primary_engine": "emitter", "shadow_engine": "emitter"}, "v4", "none"),
    ({"heating_system": "forced_air", "primary_engine": "v9", "shadow_engine": "none"}, "v4", "none"),
]


@pytest.mark.parametrize(("config", "primary", "shadow"), SCENARIOS)
def test_the_settings_payload_carries_the_effective_engines(config, primary, shadow):
    by_key = _settings(config)
    assert by_key["primary_engine"]["effective"] == primary == prediction_engines.primary_id(config)
    assert by_key["shadow_engine"]["effective"] == shadow == prediction_engines.shadow_id(config)
    assert by_key["primary_engine"]["value"] == config["primary_engine"], "the stored value is never rewritten"
    assert "effective" not in by_key["heating_system"]


@needs_node
def test_the_settings_tab_shows_what_python_decided(tmp_path):
    for config, primary, shadow in SCENARIOS:
        text = _node(tmp_path, {"mode": "settings", "settings": list(_settings(config).values())})
        stored_primary, stored_shadow = config["primary_engine"], config["shadow_engine"]
        if stored_shadow not in ("none", shadow) and stored_shadow == stored_primary:
            assert "is the same as the prediction engine" in text, (config, text)
        elif stored_shadow not in ("none", shadow):
            assert "applies again" in text, (config, text)
        if stored_primary not in ("v3", "v4", "emitter"):
            assert "In use:" not in text and "applies again" not in text, (config, text)  # unknown id: no false promise
        elif stored_primary != primary:
            assert "In use: Standard model" in text, (config, text)
        elif stored_primary == primary and stored_shadow in ("none", shadow):
            assert "In use:" not in text, (config, text)


# --- post-wave M4: which settings rows apply is decided once, in Python
_ROW_LABELS = {
    "main_sensor_location": "Main Sensor Location",
    "second_main_sensor_location": "Extra Thermostat Sensor Location",
    "second_heating_system": "Extra heating system",
    "heat_source": "Heat source",
}
_ROW_BASE = {
    "climate_entity": "climate.main",
    "heating_system": "forced_air",
    "main_sensor_location": "remote",
    "second_main_sensor_location": "remote",
    "second_heating_system": "radiators",
    "heat_source": "both",
}
ROW_SCENARIOS = [
    {"indoor_temp_source": "sensor", "indoor_temp_entity": "sensor.room"},
    {"indoor_temp_source": "input_number", "indoor_temp_entity": "input_number.room"},
    {"indoor_temp_source": "sensor"},  # no entity picked: the location is not in effect (main_sensor_remote)
    {"indoor_temp_source": "climate_fallback", "indoor_temp_entity": "sensor.room"},
    {"indoor_temp_source": "sensor", "indoor_temp_entity": "sensor.room", "second_climate_entity": "climate.split"},
    {"indoor_temp_source": "climate_fallback", "second_climate_entity": "climate.split"},
    {"indoor_temp_source": "sensor", "indoor_temp_entity": "sensor.room", "second_climate_entity": "climate.main"},
]


@pytest.mark.parametrize("extra", ROW_SCENARIOS)
def test_the_settings_payload_marks_the_rows_that_do_not_apply(extra):
    from custom_components.climate_advisor.indoor_temp import main_sensor_remote, settings_row_applies

    config = {**_ROW_BASE, **extra}
    by_key = _settings(config)
    for key in _ROW_LABELS:
        assert by_key[key].get("applies", True) is settings_row_applies(key, config), (key, config)
    # the runtime reads a location setting exactly when the row applies (both are "remote" here)
    assert main_sensor_remote(config, "main") is settings_row_applies("main_sensor_location", config)
    assert main_sensor_remote(config, "second") is settings_row_applies("second_main_sensor_location", config)


@needs_node
def test_the_settings_tab_hides_exactly_the_rows_python_says_do_not_apply(tmp_path):
    from custom_components.climate_advisor.indoor_temp import settings_row_applies

    for extra in ROW_SCENARIOS:
        config = {**_ROW_BASE, **extra}
        text = _node(tmp_path, {"mode": "settings", "settings": list(_settings(config).values())})
        for key, label in _ROW_LABELS.items():
            assert (f"| {label}|" in text) is settings_row_applies(key, config), (key, config, text)


# --- F3: skipped / last_skip
def _passive_log():
    return {
        OBS_TYPE_PASSIVE_DECAY: [
            {"reason_code": "ols_bad_fit"},
            {"reason_code": REJECT_ABANDONED},  # stored before 0.9.106: an end
            {"reason_code": REJECT_ABANDONED, "reason": "hvac_started"},  # new: a real skip
            {"reason_code": "poor_fit_stub"},  # a code the display does not count
            {"reason_code": REJECT_STRETCH_ENDED},
            {"reason_code": REJECT_STRETCH_ENDED},
        ],
        OBS_TYPE_HVAC_HEAT: [{"reason_code": "cycle_too_short"}, {"reason_code": REJECT_ABANDONED}],
    }


def test_the_display_health_decides_skipped_and_the_last_real_skip_once():
    h = _health_coord(_passive_log(), committed=["passive"]).observations.learning_health(for_display=True)
    passive = h[OBS_TYPE_PASSIVE_DECAY]
    assert passive["ended"] == 3
    assert passive["skips"] == {"ols_bad_fit": 1, REJECT_ABANDONED: 1}
    assert passive["skipped"] == 2
    assert passive["attempts"] - passive["committed"] == passive["skipped"], "attempts is net of the ends"
    assert passive["last_skip"] == {"reason_code": "poor_fit_stub"}, "the newest non-end, though ends came after it"
    assert passive["last_rejection"] == {"reason_code": REJECT_STRETCH_ENDED}
    heat = h[OBS_TYPE_HVAC_HEAT]  # a legacy abandoned on a non-stretch type is a real skip
    assert (heat["ended"], heat["skipped"], heat["last_skip"]) == (0, 2, {"reason_code": REJECT_ABANDONED})


def test_no_skip_means_no_last_skip_and_the_sensor_attribute_keeps_its_shape():
    coord = _health_coord({OBS_TYPE_PASSIVE_DECAY: [{"reason_code": REJECT_STRETCH_ENDED}]})
    display = coord.observations.learning_health(for_display=True)[OBS_TYPE_PASSIVE_DECAY]
    assert (display["skipped"], display["last_skip"], display["skips"]) == (0, None, {})
    sensor = coord.observations.learning_health()[OBS_TYPE_PASSIVE_DECAY]
    assert not {"ended", "skips", "skipped", "last_skip"} & sensor.keys()


@needs_node
def test_the_analysis_card_shows_the_numbers_python_computed(tmp_path):
    h = _health_coord(_passive_log(), committed=["passive"]).observations.learning_health(for_display=True)
    text = _node(tmp_path, {"mode": "health", "health": h})
    passive = h[OBS_TYPE_PASSIVE_DECAY]
    assert f"ended normally: {passive['ended']} · skipped: {passive['skipped']} · last skipped: " in text, text
    heat = h[OBS_TYPE_HVAC_HEAT]
    assert f"{heat['committed']} kept, {heat['skipped']} skipped" in text, text
    assert "Measurements by type" in text


def test_the_investigator_context_reads_the_servers_numbers():
    from custom_components.climate_advisor import ai_skills_context as asc

    h = _health_coord(_passive_log(), committed=["passive"]).observations.learning_health(for_display=True)
    coord = MagicMock()
    coord.observations.learning_health.return_value = h
    coord.learning.get_thermal_model.return_value = {"k_active_heat": 1.0, "k_active_cool": 1.0}
    coord.observations.pipeline_summary.return_value = {"pending": [], "rejection_log_counts": {}}
    coord.predictions.decision_rates_summary.return_value = []
    ctx = asyncio.run(asc.build_thermal_pipeline_context(MagicMock(), coord))
    block = ctx.split("passive_decay:")[1].split("solar_gain")[0]
    assert "1 committed, 2 rejected" in block
    assert "stretches that ended normally (fitted from the chart log, not rejections): 3" in block
    assert "operational interruptions: 1" in block, block


# --- F5: the main entity and unit
def test_one_main_entity_rule():
    sensor = {"indoor_temp_source": "sensor", "indoor_temp_entity": "sensor.hall", "climate_entity": "climate.x"}
    assert rooms.main_indoor_entity(sensor) == "sensor.hall"
    assert rooms.main_indoor_entity({**sensor, "indoor_temp_source": "input_number"}) == "sensor.hall"
    assert rooms.main_indoor_entity({**sensor, "indoor_temp_source": "climate_fallback"}) == "climate.x"
    assert rooms.main_indoor_entity({"climate_entity": "climate.x"}) == "climate.x"
    assert rooms.main_indoor_entity({"indoor_temp_source": "sensor"}) == ""
    assert rooms.main_indoor_entity({}) == ""
    assert not hasattr(room_balance, "main_entity_id"), "the balance panel uses rooms.main_indoor_entity"


def test_the_live_offset_reads_the_main_sensor_like_the_resolver(monkeypatch):
    """A main sensor whose unit differs from the zone's: the live offset and the panel's ``indoor_sensors`` agree."""
    main = _state(70.0, unit="°C")  # the zone is Fahrenheit: the resolver reads the number in the zone's unit
    states = {ROOM["sensor"]: _state(72.0), "sensor.hall": main}
    tracker = _tracker(monkeypatch, states, unit="fahrenheit")
    tracker.async_start()
    live_offset = tracker.reading(ROOM["id"]).offset_f
    chart = read_indoor_sensors_f(
        hass=SimpleNamespace(states=SimpleNamespace(get=states.get)),
        unit="fahrenheit",
        climate_entity="climate.house",
        indoor_temp_entity="sensor.hall",
        now=NOW,  # the states are stamped NOW; the real clock would make them stale after 12 h
    )
    assert chart["sensor.hall"] == pytest.approx(70.0)
    assert live_offset == pytest.approx(72.0 - chart["sensor.hall"])


# --- nit: one is_emitter_system
def test_is_emitter_system_has_one_copy():
    from custom_components.climate_advisor import emitter_shadow

    assert not hasattr(emitter_shadow, "is_emitter_system")
    engine = prediction_engines.ENGINES["emitter"]
    for config in (
        None,
        {},
        {"heating_system": "radiators"},
        {"heating_system": "underfloor"},
        {"heating_system": "x"},
    ):
        assert engine.available(config) is prediction_engines.is_emitter_system(config)
