"""Issue #1345: Heat Threshold / Cool Threshold sensors.

Occupant story: someone runs Climate Advisor in observe-only mode beside their own controller and wants to graph
the band Climate Advisor would hold the house to. The two band edges must be sensors (HA keeps history for states,
not attributes), they must follow the band actually in force (comfort, Prefer Savings, sleep, away, vacation, a
time-of-use widening) and they must equal the status API's ``ca_target_heat`` / ``ca_target_cool`` -- if they ever
drifted apart, the graph would show a band the thermostat is not armed with.

Every test drives the real sensor classes and the real status view (Issue #452 stub pattern).
"""

from __future__ import annotations

import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor.comfort_band import BAND_CONTEXTS, select_comfort_band  # noqa: E402
from custom_components.climate_advisor.const import (  # noqa: E402
    CEILING_ESCALATION_SAVINGS_MARGIN_F,
    VACATION_SETBACK_EXTRA,
)
from custom_components.climate_advisor.current_hold import active_thresholds_for
from custom_components.climate_advisor.engine_inputs import TouAvWindow  # noqa: E402
from custom_components.climate_advisor.sensor import (  # noqa: E402
    ClimateAdvisorCoolThresholdSensor,
    ClimateAdvisorHeatThresholdSensor,
)
from custom_components.climate_advisor.temperature import display_temp  # noqa: E402
from tests.test_api import _make_classification, _status_get_with_climate_state  # noqa: E402

DAY = datetime(2026, 7, 21, 14, 0, 0)  # outside the 22:30-07:00 sleep window
NIGHT = datetime(2026, 7, 21, 2, 0, 0)  # inside it

_CONFIG = {
    "comfort_heat": 68.0,
    "comfort_cool": 74.0,
    "sleep_heat": 64.0,
    "sleep_cool": 72.0,
    "setback_heat": 60.0,
    "setback_cool": 80.0,
    "sleep_time": "22:30",
    "wake_time": "07:00",
}


def _coordinator(
    config: dict | None = None,
    *,
    occupancy_mode: str = "home",
    classification=None,
    no_classification: bool = False,
    tou_expansion_f: float = 0.0,
):
    coord = MagicMock()
    coord.config = dict(config or _CONFIG)
    coord.data = {}
    coord._occupancy_mode = occupancy_mode
    coord.current_classification = (
        None if no_classification else (classification if classification is not None else _make_classification())
    )
    ae = MagicMock()
    ae._active_tou_av_window.return_value = TouAvWindow(expansion_f=tou_expansion_f)
    coord.automation_engine = ae
    return coord


def _entry():
    entry = MagicMock()
    entry.entry_id = "zone1"
    entry.title = "Downstairs"
    return entry


def _read(coord, now):
    """(heat, cool, heat attrs, cool attrs) from the real sensors at ``now``."""
    from homeassistant.util import dt as dt_util

    heat = ClimateAdvisorHeatThresholdSensor(coord, _entry())
    cool = ClimateAdvisorCoolThresholdSensor(coord, _entry())
    with patch.object(dt_util, "now", return_value=now):
        return heat.native_value, cool.native_value, heat.extra_state_attributes, cool.extra_state_attributes


def _api(coord, now, unit: str = "fahrenheit"):
    """(ca_target_heat, ca_target_cool) from the real status view for the same state."""
    from homeassistant.util import dt as dt_util

    state = MagicMock()
    state.state = "cool"
    state.attributes = {"temperature": 71, "target_temp_low": None, "target_temp_high": None}
    cfg = {**coord.config, "temp_unit": unit}
    kwargs = {
        "occupancy_mode": coord._occupancy_mode,
        "tou_expansion_f": coord.automation_engine._active_tou_av_window().expansion_f,
    }
    if coord.current_classification is None:
        kwargs["no_classification"] = True
    else:
        kwargs["classification"] = coord.current_classification
    with patch.object(dt_util, "now", return_value=now):
        body = _status_get_with_climate_state(cfg, state, **kwargs)
    return body["ca_target_heat"], body["ca_target_cool"]


# (id, coordinator kwargs, config overlay, now, expected heat, expected cool, expected context, provisional)
_CASES = [
    ("comfort", {}, {}, DAY, 68.0, 74.0, "comfort", False),
    (
        "prefer_savings",
        {},
        {"aggressive_savings": True},
        DAY,
        68.0 - CEILING_ESCALATION_SAVINGS_MARGIN_F,
        74.0 + CEILING_ESCALATION_SAVINGS_MARGIN_F,
        "prefer_savings",
        False,
    ),
    ("sleep", {}, {}, NIGHT, 64.0, 72.0, "sleep", False),
    ("sleep_ignores_savings", {}, {"aggressive_savings": True}, NIGHT, 64.0, 72.0, "sleep", False),
    ("away", {"occupancy_mode": "away"}, {}, DAY, 60.0, 80.0, "away", False),
    (
        "vacation",
        {"occupancy_mode": "vacation"},
        {},
        DAY,
        60.0 - VACATION_SETBACK_EXTRA,
        80.0 + VACATION_SETBACK_EXTRA,
        "vacation",
        False,
    ),
    (
        "tou_away_cool_day",
        {"occupancy_mode": "away", "tou_expansion_f": 3.0, "classification": _make_classification(hvac_mode="cool")},
        {},
        DAY,
        60.0,
        83.0,
        "tou_expansion",
        False,
    ),
    (
        "tou_vacation_heat_day",
        {
            "occupancy_mode": "vacation",
            "tou_expansion_f": 3.0,
            "classification": _make_classification(hvac_mode="heat"),
        },
        {},
        DAY,
        60.0 - VACATION_SETBACK_EXTRA - 3.0,
        80.0 + VACATION_SETBACK_EXTRA,
        "tou_expansion",
        False,
    ),
    # A TOU window while home is a no-op for the band (select_comfort_band ignores it): still "comfort".
    ("tou_home_is_noop", {"tou_expansion_f": 3.0}, {}, DAY, 68.0, 74.0, "comfort", False),
    ("restart_day", {"no_classification": True}, {}, DAY, 68.0, 74.0, "comfort", True),
    ("restart_night", {"no_classification": True}, {}, NIGHT, 64.0, 72.0, "sleep", True),
]


@pytest.mark.parametrize(
    ("kwargs", "overlay", "now", "heat_f", "cool_f", "context", "provisional"),
    [c[1:] for c in _CASES],
    ids=[c[0] for c in _CASES],
)
class TestThresholdContexts:
    def test_sensor_values_and_context(self, kwargs, overlay, now, heat_f, cool_f, context, provisional):
        coord = _coordinator({**_CONFIG, **overlay}, **kwargs)
        heat, cool, heat_attrs, cool_attrs = _read(coord, now)
        assert heat == pytest.approx(heat_f) and cool == pytest.approx(cool_f)
        for attrs in (heat_attrs, cool_attrs):
            assert attrs == {"context": context, "provisional": provisional}

    @pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
    def test_sensors_equal_status_api(self, kwargs, overlay, now, heat_f, cool_f, context, provisional, unit):
        """Parity (#402/#1080 sibling-drift guard): sensor °F, shown in the user's unit, == the API field."""
        coord = _coordinator({**_CONFIG, **overlay}, **kwargs)
        heat, cool, _, _ = _read(coord, now)
        api_heat, api_cool = _api(coord, now, unit)
        assert display_temp(heat, unit) == pytest.approx(api_heat)
        assert display_temp(cool, unit) == pytest.approx(api_cool)


def _entity_name(key: str) -> str:
    import json
    import pathlib

    strings = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor" / "strings.json"
    return json.loads(strings.read_text(encoding="utf-8"))["entity"]["sensor"][key]["name"]


class TestThresholdSensorShape:
    def test_entity_metadata(self):
        from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
        from homeassistant.const import UnitOfTemperature
        from homeassistant.helpers.entity import EntityCategory

        coord = _coordinator()
        for cls, key, name in (
            (ClimateAdvisorHeatThresholdSensor, "heat_threshold", "Heat Threshold"),
            (ClimateAdvisorCoolThresholdSensor, "cool_threshold", "Cool Threshold"),
        ):
            s = cls(coord, _entry())
            assert s._attr_unique_id == f"zone1_{key}"
            # Issue #1341 (D6): the name is HA's translated entity name, never a hard-coded ``_attr_name``.
            assert not hasattr(s, "_attr_name") and s._attr_has_entity_name
            assert s._attr_translation_key == key
            assert _entity_name(key) == name
            assert s._attr_native_unit_of_measurement == UnitOfTemperature.FAHRENHEIT
            assert s._attr_device_class == SensorDeviceClass.TEMPERATURE
            assert s._attr_state_class == SensorStateClass.MEASUREMENT
            assert s._attr_entity_category == EntityCategory.DIAGNOSTIC
            assert getattr(s, "_attr_entity_registry_enabled_default", True) is True

    def test_celsius_zone_keeps_native_fahrenheit(self):
        """A Celsius zone still reports °F natively (config is internal °F); HA converts for display."""
        coord = _coordinator({**_CONFIG, "temp_unit": "celsius"})
        heat, cool, _, _ = _read(coord, DAY)
        assert (heat, cool) == (68.0, 74.0)

    def test_never_the_thermostat_setpoint(self):
        """Unlike Target Temperature, the thresholds ignore the thermostat's live setpoint (observe-only)."""
        coord = _coordinator()
        coord.data = {"effective_target_temp": 71.0, "current_setpoint": 71.0}
        heat, cool, _, _ = _read(coord, DAY)
        assert (heat, cool) == (68.0, 74.0)

    def test_resolver_fault_reads_unavailable_not_crash(self, caplog):
        coord = _coordinator()
        coord.config = None  # resolver cannot run
        heat, cool, heat_attrs, _ = _read(coord, DAY)
        assert heat is None and cool is None
        assert heat_attrs == {"context": None, "provisional": None}
        assert "Threshold unavailable" in caplog.text

    def test_registered_in_async_setup_entry(self):
        import asyncio

        from custom_components.climate_advisor import sensor as sensor_mod

        entry = _entry()
        entry.runtime_data = _coordinator()  # Issue #1639: the platform reads the zone's coordinator from its entry
        added: list = []
        asyncio.run(sensor_mod.async_setup_entry(MagicMock(), entry, added.extend))
        names = [type(e).__name__ for e in added]
        assert names.count("ClimateAdvisorHeatThresholdSensor") == 1
        assert names.count("ClimateAdvisorCoolThresholdSensor") == 1
        assert len(added) == 25  # README "Entities": 25 sensors (+1 switch)


class TestSymmetry:
    """Both edges come from ONE band (one resolver call), never two independent paths."""

    def test_single_resolver_call_feeds_both_edges(self):
        from custom_components.climate_advisor import current_hold

        coord = _coordinator()
        with patch.object(current_hold, "resolve_active_band", wraps=current_hold.resolve_active_band) as spy:
            result = active_thresholds_for(coord, now=DAY)
        assert spy.call_count == 1
        assert (result["heat"], result["cool"]) == (68.0, 74.0)

    @pytest.mark.tz_sensitive
    def test_every_select_comfort_band_branch_labels_a_known_context(self):
        c = _make_classification(hvac_mode="cool")
        seen = set()
        for occ in ("home", "guest", "away", "vacation"):
            for sleep in (False, True):
                for savings in (False, True):
                    for tou in (0.0, 2.0):
                        band = select_comfort_band(
                            c,
                            _CONFIG,
                            occupancy_mode=occ,
                            in_sleep_window=sleep,
                            aggressive_savings=savings,
                            tou_expansion_f=tou,
                        )
                        assert band.context in BAND_CONTEXTS, band
                        seen.add(band.context)
        # Issue #1985: a thermostat set to Off while nobody is home, held at the safe temperatures
        from custom_components.climate_advisor.safety_hold import SafetyHold

        held = select_comfort_band(
            c,
            _CONFIG,
            occupancy_mode="vacation",
            in_sleep_window=False,
            aggressive_savings=False,
            safety_hold=SafetyHold(heat=True, cool=True),
        )
        seen.add(held.context)
        # Issue #1986: a zone that holds back for a linked zone
        waits = select_comfort_band(
            c,
            _CONFIG,
            occupancy_mode="home",
            in_sleep_window=False,
            aggressive_savings=False,
            safety_hold=SafetyHold(reasons=("linked",), back_heat_f=1.0),
        )
        seen.add(waits.context)
        # Issues #2004 / #2008: a running "Start early" at home labels its band early_start.
        from datetime import UTC, datetime, timedelta  # noqa: PLC0415

        from custom_components.climate_advisor import early_start as es  # noqa: PLC0415
        from custom_components.climate_advisor.comfort_periods import EARLY_KEY  # noqa: PLC0415

        at = datetime(2026, 1, 13, 5, 30, tzinfo=UTC)
        target = es.EarlyTarget(es.SOURCE_WAKE, at + timedelta(minutes=30), _CONFIG["comfort_heat"] + 2.0, 90.0)
        start = es.EarlyStart(es.STATE_RUNNING, target, mode=es.MODE_HEAT, start_at=at)
        band = select_comfort_band(
            c,
            {**_CONFIG, EARLY_KEY: es.EarlyStarts((start,), lambda: at)},
            occupancy_mode="home",
            in_sleep_window=False,
            aggressive_savings=False,
            at=at,
        )
        assert band.context in BAND_CONTEXTS and band.floor == target.floor, band
        seen.add(band.context)
        # Issue #1981: an empty house kept ready for an arrival labels its band arrival.
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        from custom_components.climate_advisor.arrival_window import ARRIVAL_KEY, ArrivalSpan  # noqa: PLC0415

        # Noon at home, so the day band applies whatever the zone (Issue #2037: 05:30 UTC is night in Chicago)
        at = datetime(2026, 1, 13, 12, 0, tzinfo=dt_util.as_local(at).tzinfo)
        span = ArrivalSpan(at, at + timedelta(hours=4), at + timedelta(hours=6), True, lambda: at)
        band = select_comfort_band(
            c,
            {**_CONFIG, ARRIVAL_KEY: span},
            occupancy_mode="away",
            in_sleep_window=False,
            aggressive_savings=False,
            at=at,
        )
        assert band.context in BAND_CONTEXTS and band.floor == _CONFIG["comfort_heat"], band
        seen.add(band.context)
        # Issue #1984 (part B): a "Lower" high-cost period at home labels its band tou_peak_lower.
        from custom_components.climate_advisor.engine_inputs import DURING_LOWER, TouPeak  # noqa: PLC0415

        band = select_comfort_band(
            c,
            _CONFIG,
            occupancy_mode="home",
            in_sleep_window=False,
            aggressive_savings=False,
            tou_peak=TouPeak(during=DURING_LOWER, schedule_id="s", lower_by_f=4.0),
        )
        assert band.context in BAND_CONTEXTS, band
        seen.add(band.context)
        # Issue #1984 (part C): a high-cost period set to Off labels its band tou_peak_off.
        from custom_components.climate_advisor.engine_inputs import DURING_OFF  # noqa: PLC0415

        band = select_comfort_band(
            c,
            _CONFIG,
            occupancy_mode="home",
            in_sleep_window=False,
            aggressive_savings=False,
            tou_peak=TouPeak(during=DURING_OFF, schedule_id="s"),
        )
        assert band.context in BAND_CONTEXTS, band
        seen.add(band.context)
        assert seen == set(BAND_CONTEXTS)
