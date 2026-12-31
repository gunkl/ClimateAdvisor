"""Issue #1230 R1b ("Bug D"): control reads the thermostat's finer companion sensor when proven.

Occupant view: the hallway thermostat reports 69 F in whole degrees while its device also has a 68.54 F sensor. Once
that sensor has proven it is the same reading at finer resolution, comfort decisions see 68.54 instead of 69, so Climate
Advisor reacts to the real temperature. A thermostat without such a sensor, or any doubt about it, behaves exactly as
before. These tests pin the state matrix and the latch; the coordinator path and the engine path must agree.
"""

from __future__ import annotations

import datetime as _dt
import itertools
import sys
import types
from unittest.mock import MagicMock, patch

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor.automation import AutomationEngine  # noqa: E402
from custom_components.climate_advisor.const import INDOOR_SENSOR_STALE_HOURS  # noqa: E402
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator  # noqa: E402
from custom_components.climate_advisor.indoor_temp import (  # noqa: E402
    CompanionSensors,
    _resolve_companion_f,
    resolve_indoor_temp_with_provenance,
)

NOW = _dt.datetime(2026, 11, 6, 12, 0, tzinfo=_dt.UTC)
CLIMATE = "climate.hallway"
COMP = "sensor.hallway_current_temperature"
COMP2 = "sensor.hallway_temperature_2"
DEDICATED = "sensor.dedicated_indoor"
SLEEP = "sensor.bedroom_temp"
SLEEP_F = 66.4
DEDICATED_F = 70.2


def _state(value, attributes=None, age_h=None):
    s = MagicMock()
    s.state = value
    s.attributes = attributes or {}
    age = _dt.timedelta(hours=age_h or 0)
    s.last_reported = NOW - age
    s.last_updated = NOW - age
    return s


def _hass(states):
    hass = MagicMock()
    hass.states.get = lambda eid: states.get(eid)
    return hass


def _states(climate_attr, comp):
    """comp: scenario name -> {entity: state} for the companion(s)."""
    out = {
        CLIMATE: _state("heat", {"current_temperature": climate_attr}),
        DEDICATED: _state(str(DEDICATED_F)),
        SLEEP: _state(str(SLEEP_F)),
    }
    if comp == "fine":
        out[COMP] = _state("68.54")
    elif comp == "inconsistent":
        out[COMP] = _state("71.9")
    elif comp == "unavailable":
        out[COMP] = _state("unavailable")
    elif comp == "stale":
        out[COMP] = _state("68.54", age_h=INDOOR_SENSOR_STALE_HOURS + 1)
    elif comp == "two_both_ok":
        out[COMP] = _state("68.54")
        out[COMP2] = _state("68.6")
    elif comp == "two_one_ok":
        out[COMP] = _state("68.54")
        out[COMP2] = _state("unavailable")
    return out


def _entities(comp):
    return {
        "none": (),
        "two_both_ok": (COMP, COMP2),
        "two_one_ok": (COMP, COMP2),
    }.get(comp, (COMP,))


def _coordinator(states, companion, *, source, setting, sleep_on, unit="fahrenheit"):
    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.hass = _hass(states)
    coord.config = {
        "climate_entity": CLIMATE,
        "indoor_temp_source": source,
        "indoor_temp_entity": DEDICATED,
        "sleep_indoor_temp_entity": SLEEP,
        "temp_unit": unit,
        "thermostat_companion_sensor": setting,
    }
    coord.readings.companion = companion
    coord._sleep_on = sleep_on
    return coord


def _engine(states, companion, *, source, setting, sleep_on, unit="fahrenheit"):
    ae = object.__new__(AutomationEngine)
    ae.hass = _hass(states)
    ae.climate_entity = CLIMATE
    ae.config = {
        "climate_entity": CLIMATE,
        "indoor_temp_source": source,
        "indoor_temp_entity": DEDICATED,
        "sleep_indoor_temp_entity": SLEEP,
        "temp_unit": unit,
        "thermostat_companion_sensor": setting,
    }
    ae.indoor_companion = companion
    return ae


def _both_readings(states, entities, *, source, setting, sleep_on, unit="fahrenheit", frozen_now=None):
    companion = CompanionSensors(entities)
    coord = _coordinator(states, companion, source=source, setting=setting, sleep_on=sleep_on, unit=unit)
    engine = _engine(states, companion, source=source, setting=setting, sleep_on=sleep_on, unit=unit)
    with (
        patch("custom_components.climate_advisor.readings_live._in_sleep_window", return_value=sleep_on),
        patch("custom_components.climate_advisor.automation._in_sleep_window", return_value=sleep_on),
        patch("custom_components.climate_advisor.setpoint_steering._in_sleep_window", return_value=sleep_on),
        patch("custom_components.climate_advisor.indoor_temp.dt_util.utcnow", return_value=NOW),
    ):
        return coord.readings.indoor_reading(), engine.steering._get_indoor_reading(), engine._get_indoor_temp_f()


def _expected(source, comp, climate_attr, setting, sleep_on):
    """(value, source_entity, primary_value, companion_entity)"""
    if source == "sensor":
        primary, primary_entity = DEDICATED_F, DEDICATED
        comp_used = None
    else:
        primary, primary_entity, comp_used = float(climate_attr), CLIMATE, None
        if setting == "auto" and comp in ("fine", "two_one_ok") and climate_attr == 69:
            primary, primary_entity, comp_used = 68.54, COMP, COMP
    if sleep_on:
        return SLEEP_F, SLEEP, primary, comp_used
    return primary, primary_entity, primary, comp_used


MATRIX = list(
    itertools.product(
        ["climate_fallback", "sensor"],
        ["none", "fine", "inconsistent", "unavailable", "stale", "two_both_ok", "two_one_ok"],
        [69, 68.5],
        ["auto", "off"],
        [False, True],
    )
)


@pytest.mark.parametrize(("source", "comp", "climate_attr", "setting", "sleep_on"), MATRIX)
def test_state_matrix_coordinator_and_engine_agree(source, comp, climate_attr, setting, sleep_on):
    states = _states(climate_attr, comp)
    coord_r, engine_r, engine_value = _both_readings(
        states, _entities(comp), source=source, setting=setting, sleep_on=sleep_on
    )
    value, src, primary, comp_used = _expected(source, comp, climate_attr, setting, sleep_on)
    for reading in (coord_r, engine_r):
        assert reading.value == pytest.approx(value)
        assert reading.source_entity == src
        assert reading.primary_value == pytest.approx(primary)
        assert reading.companion_entity == comp_used
    assert engine_value == pytest.approx(value)
    # The coordinator path and the engine path are the same answer (the engine's decisions use the same value).
    assert tuple(coord_r) == tuple(engine_r)


def test_matrix_size():
    assert len(MATRIX) == 112


# ---------------------------------------------------------------------------
# Reasons (provenance)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("comp", "climate_attr", "reason"),
    [
        ("inconsistent", 69, "inconsistent"),
        ("unavailable", 69, "unavailable"),
        ("stale", 69, "stale"),
        ("two_both_ok", 69, "ambiguous"),
        ("fine", 68.5, "not_proven"),
        ("fine", 69, None),
    ],
)
def test_companion_reason(comp, climate_attr, reason):
    reading, _, _ = _both_readings(
        _states(climate_attr, comp), _entities(comp), source="climate_fallback", setting="auto", sleep_on=False
    )
    assert reading.companion_reason == reason


def test_no_candidates_means_no_reason_and_unchanged_reading():
    reading, _, _ = _both_readings(_states(69, "none"), (), source="climate_fallback", setting="auto", sleep_on=False)
    assert (reading.value, reading.companion_entity, reading.companion_reason) == (69.0, None, None)


def test_implausible_companion_falls_back():
    states = _states(69, "fine")
    states[COMP] = _state("12.5")
    reading, _, _ = _both_readings(states, (COMP,), source="climate_fallback", setting="auto", sleep_on=False)
    assert reading.value == 69.0 and reading.companion_reason == "implausible"


def test_climate_unreadable_keeps_todays_failure():
    states = _states(69, "fine")
    states[CLIMATE] = _state("unavailable", {})
    reading, _, _ = _both_readings(states, (COMP,), source="climate_fallback", setting="auto", sleep_on=False)
    assert reading.value is None and reading.reason is not None and reading.companion_entity is None


# ---------------------------------------------------------------------------
# The latch
# ---------------------------------------------------------------------------


LATER = NOW + _dt.timedelta(minutes=6)  # past COMPANION_HOLD_OFF_SECONDS (Issue #1775)


def _resolve(states, companion, now=NOW):
    return resolve_indoor_temp_with_provenance(
        hass=_hass(states),
        source="climate_fallback",
        unit="fahrenheit",
        indoor_temp_entity=None,
        climate_entity=CLIMATE,
        now=now,
        companion=companion,
    )


class TestLatch:
    def test_not_used_until_a_fraction_is_seen_beside_a_whole_reading_then_stays(self):
        companion = CompanionSensors((COMP,))
        # Companion reads a whole number: no evidence it is finer yet.
        r = _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("69.0")}, companion)
        assert (r.value, r.companion_entity, r.companion_reason) == (69.0, None, "not_proven")
        assert not companion.proven
        # A fraction appears while the thermostat shows a whole degree: latched and used from this reading on.
        r = _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("68.54")}, companion)
        assert (r.value, r.companion_entity) == (68.54, COMP)
        assert companion.proven == {COMP}
        # Back to a whole companion reading: still used (latched, no flapping).
        r = _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("69.0")}, companion)
        assert (r.value, r.companion_entity) == (69.0, COMP)

    def test_fractional_climate_attribute_never_latches(self):
        companion = CompanionSensors((COMP,))
        r = _resolve({CLIMATE: _state("heat", {"current_temperature": 68.5}), COMP: _state("68.54")}, companion)
        assert r.companion_entity is None and r.value == 68.5
        assert not companion.proven

    def test_inconsistent_fraction_never_latches(self):
        companion = CompanionSensors((COMP,))
        r = _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("72.3")}, companion)
        assert r.companion_entity is None and not companion.proven

    def test_latched_companion_still_checked_for_consistency_each_reading(self):
        companion = CompanionSensors((COMP,))
        _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("68.54")}, companion)
        bad = {CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("73.4")}
        _resolve(bad, companion)  # held for the hold-off (Issue #1775) ...
        r = _resolve(bad, companion, now=LATER)  # ... then clearly wrong: back to the thermostat
        assert (r.value, r.companion_reason) == (69.0, "inconsistent")
        r = _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("68.7")}, companion)
        assert (r.value, r.companion_entity) == (68.7, COMP)

    def test_no_companion_object_is_the_old_behavior(self):
        r = _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("68.54")}, None)
        assert (r.value, r.source_entity, r.companion_entity, r.companion_reason) == (69.0, CLIMATE, None, None)


def test_celsius_install():
    """20 C whole on the thermostat, 20.3 C companion: used, and stored/returned as F."""
    states = {
        CLIMATE: _state("heat", {"current_temperature": 20}),
        COMP: _state("20.3"),
    }
    reading, engine_r, _ = _both_readings(
        states, (COMP,), source="climate_fallback", setting="auto", sleep_on=False, unit="celsius"
    )
    assert reading.value == pytest.approx(68.54, abs=0.005)
    assert reading.companion_entity == COMP and tuple(reading) == tuple(engine_r)


def test_celsius_consistency_uses_degrees_f():
    states = {CLIMATE: _state("heat", {"current_temperature": 20}), COMP: _state("21.2")}  # 70.16 F vs 68 F
    reading, _, _ = _both_readings(
        states, (COMP,), source="climate_fallback", setting="auto", sleep_on=False, unit="celsius"
    )
    assert reading.companion_reason == "inconsistent" and reading.value == pytest.approx(68.0)


# ---------------------------------------------------------------------------
# Coordinator funnel: announce once per change, label, no flapping
# ---------------------------------------------------------------------------


def _funnel_coord(states, companion):
    coord = _coordinator(states, companion, source="climate_fallback", setting="auto", sleep_on=False)
    coord._startup_coalesce_active = False
    coord.sensor_health.refresh  # noqa: B018 - bound method exists
    return coord


class TestFunnel:
    def _tick(self, coord, caplog, now=NOW):
        caplog.clear()
        with (
            patch("custom_components.climate_advisor.readings_live._in_sleep_window", return_value=False),
            patch("custom_components.climate_advisor.sensor_health_live._in_sleep_window", return_value=False),
            patch("custom_components.climate_advisor.indoor_temp.dt_util.utcnow", return_value=now),
            patch.object(ClimateAdvisorCoordinator, "_emit_event", MagicMock()),
        ):
            coord.sensor_health.refresh()
        return [
            r.getMessage() for r in caplog.records if r.levelname == "INFO" and "room temperature" in r.getMessage()
        ]

    def test_announces_once_per_transition_and_never_per_call(self, caplog):
        import logging

        caplog.set_level(logging.DEBUG)
        companion = CompanionSensors((COMP,))
        states = {CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("68.54")}
        coord = _funnel_coord(states, companion)
        assert len(self._tick(coord, caplog)) == 1  # companion in use: the startup "using" line
        assert self._tick(coord, caplog) == []  # steady: silent
        assert self._tick(coord, caplog) == []
        assert coord.sensor_health._companion_in_use == COMP
        states[COMP] = _state("unavailable")
        assert self._tick(coord, caplog) == []  # a blip inside the hold-off is not a switch (Issue #1775)
        msgs = self._tick(coord, caplog, LATER)  # companion -> thermostat reading
        assert len(msgs) == 1 and "finer sensor unavailable" in msgs[0]
        assert self._tick(coord, caplog, LATER) == []  # still out: silent, even if the reason changes
        states[COMP] = _state("68.6", age_h=INDOOR_SENSOR_STALE_HOURS + 1)
        assert self._tick(coord, caplog, LATER) == []
        states[COMP] = _state("68.6")
        msgs = self._tick(coord, caplog, LATER)  # and back: exactly one more
        assert len(msgs) == 1 and "finer sensor available again" in msgs[0]
        assert coord.sensor_health._companion_in_use == COMP

    def test_nothing_announced_during_startup_coalesce_then_once(self, caplog):
        import logging

        caplog.set_level(logging.DEBUG)
        states = {CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("68.54")}
        coord = _funnel_coord(states, CompanionSensors((COMP,)))
        coord._startup_coalesce_active = True
        assert self._tick(coord, caplog) == []
        assert coord.sensor_health._companion_in_use == COMP  # the label already reflects it
        coord._startup_coalesce_active = False
        assert len(self._tick(coord, caplog)) == 1
        assert self._tick(coord, caplog) == []

    def test_ambiguity_noted_once(self, caplog):
        import logging

        caplog.set_level(logging.DEBUG)
        states = _states(69, "two_both_ok")
        coord = _funnel_coord(states, CompanionSensors((COMP, COMP2)))
        for _ in range(3):
            self._tick(coord, caplog)
        ambiguous = [r for r in caplog.records if "several temperature sensors" in r.getMessage()]
        assert coord.sensor_health._companion_in_use is None
        assert len(ambiguous) <= 1


def test_settings_label_names_the_companion():
    from custom_components.climate_advisor.api import _temp_source_display

    coord = types.SimpleNamespace(sensor_health=types.SimpleNamespace(indoor_reason=None, companion_in_use=COMP))
    text = _temp_source_display(
        coord, "indoor_temp_source", "climate_fallback", "Thermostat's built-in sensor", {"climate_entity": CLIMATE}
    )
    assert text == f"Thermostat (finer sensor — {COMP})"
    coord.sensor_health.companion_in_use = None
    assert (
        _temp_source_display(
            coord, "indoor_temp_source", "climate_fallback", "Thermostat's built-in sensor", {"climate_entity": CLIMATE}
        )
        == "Thermostat's built-in sensor"
    )
    # A dedicated sensor source is never relabelled.
    assert "finer" not in _temp_source_display(
        types.SimpleNamespace(sensor_health=types.SimpleNamespace(indoor_reason=None, companion_in_use=COMP)),
        "indoor_temp_source",
        "sensor",
        "Dedicated sensor",
        {"indoor_temp_entity": DEDICATED},
    )


def test_swing_resolution_and_primary_entity_follow_the_companion():
    states = _states(69, "fine")
    coord = _coordinator(states, CompanionSensors((COMP,)), source="climate_fallback", setting="auto", sleep_on=False)
    with (
        patch("custom_components.climate_advisor.readings_live._in_sleep_window", return_value=False),
        patch("custom_components.climate_advisor.indoor_temp.dt_util.utcnow", return_value=NOW),
    ):
        assert coord.readings.primary_indoor_entity() == COMP
        assert coord.swing._reading_resolution_f() == 0.0
    off = _coordinator(states, CompanionSensors((COMP,)), source="climate_fallback", setting="off", sleep_on=False)
    with (
        patch("custom_components.climate_advisor.readings_live._in_sleep_window", return_value=False),
        patch("custom_components.climate_advisor.indoor_temp.dt_util.utcnow", return_value=NOW),
    ):
        assert off.readings.primary_indoor_entity() == CLIMATE
        assert off.swing._reading_resolution_f() == 1.0


# ---------------------------------------------------------------------------
# Issue #1775: persisted latch, resolution-based proof, hold-off
# ---------------------------------------------------------------------------


def _tenths_states(attr_c, comp_c):
    return {CLIMATE: _state("heat", {"current_temperature": attr_c}), COMP: _state(str(comp_c))}


def _feed(companion, pairs, *, unit="fahrenheit"):
    """Resolve once per (thermostat attribute, companion state) pair; returns the last reading."""
    r = None
    for attr, comp in pairs:
        r = resolve_indoor_temp_with_provenance(
            hass=_hass(_tenths_states(attr, comp)),
            source="climate_fallback",
            unit=unit,
            indoor_temp_entity=None,
            climate_entity=CLIMATE,
            now=NOW,
            companion=companion,
        )
    return r


class TestProofByResolution1775:
    def test_genuinely_finer_companion_proves_against_a_half_degree_attribute(self):
        companion = CompanionSensors((COMP,))
        pairs = [(68.5, 68.54), (69.0, 68.9), (69.5, 69.26), (70.0, 69.8), (70.5, 70.16)]
        r = _feed(companion, pairs[:-1])
        assert r.companion_entity is None and not companion.proven  # a fraction was seen: path 1 is closed
        r = _feed(companion, pairs[-1:])
        assert r.companion_entity == COMP and COMP in companion.proven  # proven by the grid rule

    def test_hundredth_degree_companion_proves_against_a_tenth_celsius_attribute(self):
        companion = CompanionSensors((COMP,))
        pairs = [(20.1, 20.14), (20.2, 20.21), (20.3, 20.33), (20.4, 20.42), (20.5, 20.5 + 0.03)]
        r = _feed(companion, pairs[:-1], unit="celsius")
        assert r.companion_entity is None  # 4 attribute values: not enough evidence yet
        r = _feed(companion, pairs[-1:], unit="celsius")
        assert r.companion_entity == COMP

    def test_whole_celsius_companion_beside_a_tenth_celsius_attribute_is_not_proven(self):
        companion = CompanionSensors((COMP,))
        # Sparse samples (20.1, 20.3, 20.6 ...) make the attribute look 0.2 C-stepped; the whole-degree companion is
        # still coarser, never finer.
        attrs = (20.1, 20.3, 20.6, 20.7, 20.9, 21.0, 20.8)
        _feed(companion, [(a, round(a)) for a in attrs], unit="celsius")
        assert not companion.proven

    def test_whole_fahrenheit_companion_beside_a_half_degree_attribute_is_not_proven(self):
        companion = CompanionSensors((COMP,))
        _feed(companion, [(a, round(a)) for a in (68.5, 69.0, 69.5, 70.0, 70.5, 71.0, 70.5, 69.5)])
        assert not companion.proven

    def test_same_resolution_companion_is_not_proven(self):
        companion = CompanionSensors((COMP,))
        r = _feed(companion, [(a, a) for a in (69.1, 69.2, 69.3, 69.4, 69.5, 69.6, 69.7)])
        assert r.companion_entity is None and not companion.proven

    def test_frozen_companion_is_not_proven(self):
        companion = CompanionSensors((COMP,))
        _feed(companion, [(a, 69.2) for a in (68.7, 68.9, 69.1, 69.3, 69.5, 69.7, 69.9)])
        assert not companion.proven

    def test_half_celsius_companion_is_not_proven_when_the_attribute_lands_on_a_whole_number(self):
        """Case A: a 0.5 C companion reads 20.5 when the 0.1 C attribute lands on 21.0."""
        companion = CompanionSensors((COMP,))
        _feed(companion, [(20.1, 20.0), (20.3, 20.0), (20.4, 20.0), (20.6, 20.5)], unit="celsius")
        _feed(companion, [(21.0, 20.5)], unit="celsius")
        assert not companion.proven

    def test_whole_celsius_companion_in_fahrenheit_is_not_proven_beside_a_whole_fahrenheit_thermostat(self):
        """Case B: 21 C = 69.8 F beside a whole-F thermostat reading 70, once the steps are known."""
        companion = CompanionSensors((COMP,))
        companion.attr_values.extend([66.0, 67.0, 68.0, 69.0, 70.0])  # whole-degree attribute, step 1 F
        companion.comp_values[COMP] = __import__("collections").deque([64.4, 66.2, 68.0, 71.6], maxlen=16)  # 1.8 F step
        _feed(companion, [(70, 69.8)])
        assert not companion.proven

    def test_plain_whole_degree_attribute_with_fractional_companion_still_proves_at_once(self):
        companion = CompanionSensors((COMP,))
        r = _feed(companion, [(69, 68.54)])
        assert r.companion_entity == COMP and companion.proven == {COMP}

    def test_finer_companion_that_sits_on_the_attribute_grid_is_not_proven(self):
        """Enough history and a finer step, but the reading that completes it sits on the attribute's grid: no proof."""
        companion = CompanionSensors((COMP,))
        _feed(companion, [(68.5, 68.7), (69.5, 69.9), (70.5, 70.6), (71.5, 71.2), (72.5, 72.5)])
        assert not companion.proven

    def test_repeated_values_and_unreadable_attribute_do_not_break_the_history(self):
        companion = CompanionSensors((COMP,))
        _feed(companion, [(69.1, 69.1)] * 3)
        assert list(companion.attr_values) == [69.1] and list(companion.comp_values[COMP]) == [69.1]
        for bad in ("abc", "nan", None):
            state = _state("heat", {"current_temperature": bad})
            _resolve_companion_f(
                hass=_hass({COMP: _state("69.1")}),
                unit="fahrenheit",
                climate_state=state,
                climate_val_f=69.0,
                companion=companion,
                now=NOW,
            )
        assert list(companion.attr_values) == [69.1]  # nothing unreadable was recorded
        assert not companion.proven

    def test_history_is_capped(self):
        companion = CompanionSensors((COMP,))
        _feed(companion, [(60 + 0.1 * i, 60 + 0.1 * i) for i in range(40)])
        assert len(companion.attr_values) == len(companion.comp_values[COMP]) == 16

    def test_far_sensor_never_proves_however_long_it_runs(self):
        companion = CompanionSensors((COMP,))
        _feed(companion, [(69.0 + 0.1 * (i % 7), 72.0 + 0.1 * (i % 7)) for i in range(30)])  # another room
        assert not companion.proven

    def test_whole_number_rule_still_proves_at_once(self):
        companion = CompanionSensors((COMP,))
        _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("68.54")}, companion)
        assert companion.proven == {COMP}


class TestHoldOff1775:
    def _proven(self):
        companion = CompanionSensors((COMP,))
        _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("68.54")}, companion)
        return companion

    def test_blip_shorter_than_hold_off_keeps_the_companion(self):
        companion = self._proven()
        gone = {CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("unavailable")}
        r = _resolve(gone, companion, now=NOW + _dt.timedelta(minutes=2))
        assert (r.value, r.companion_entity) == (68.54, COMP)
        r = _resolve(_tenths_states(69, 68.6), companion, now=NOW + _dt.timedelta(minutes=3))
        assert (r.value, r.companion_entity) == (68.6, COMP)

    def test_outage_longer_than_hold_off_falls_back(self):
        companion = self._proven()
        gone = {CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("unavailable")}
        _resolve(gone, companion, now=NOW + _dt.timedelta(minutes=1))
        r = _resolve(gone, companion, now=NOW + _dt.timedelta(minutes=7))
        assert (r.value, r.companion_entity, r.companion_reason) == (69.0, None, "unavailable")

    def test_value_hours_old_is_never_served_after_both_sensors_were_gone(self):
        companion = self._proven()
        later = NOW + _dt.timedelta(hours=2)
        both_gone = {CLIMATE: _state("unavailable", {}), COMP: _state("unavailable")}
        r = _resolve(both_gone, companion, now=later)
        assert r.value is None and companion.in_use is None  # the held state is cleared with no thermostat reading
        back = {CLIMATE: _state("heat", {"current_temperature": 69.4}), COMP: _state("unavailable")}
        r = _resolve(back, companion, now=later + _dt.timedelta(seconds=30))
        assert (r.value, r.companion_entity) == (69.4, None)

    def test_old_last_value_is_not_held_even_without_a_gap(self):
        companion = self._proven()
        gone = {CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("unavailable")}
        r = _resolve(gone, companion, now=NOW + _dt.timedelta(minutes=5, seconds=1))
        assert r.companion_entity is None

    def test_inconsistent_reading_is_not_held(self):
        companion = self._proven()
        bad = {CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("73.4")}
        r = _resolve(bad, companion, now=NOW + _dt.timedelta(seconds=30))
        assert (r.value, r.companion_entity, r.companion_reason) == (69.0, None, "inconsistent")

    def test_held_value_must_still_match_the_thermostat(self):
        companion = self._proven()
        moved = {CLIMATE: _state("heat", {"current_temperature": 71}), COMP: _state("unavailable")}
        r = _resolve(moved, companion, now=NOW + _dt.timedelta(seconds=30))
        assert (r.value, r.companion_entity) == (71.0, None)

    def test_unproven_companion_is_never_held(self):
        companion = CompanionSensors((COMP,))
        r = _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("unavailable")}, companion)
        assert r.companion_entity is None


class TestPersistence1775:
    def _coord(self, companion, config=None):
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord.config = config or {"climate_entity": CLIMATE}
        coord.readings.companion = companion
        return coord

    def test_restart_with_persisted_latch_uses_the_companion_at_once(self):
        before = CompanionSensors((COMP,))
        _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("68.54")}, before)
        saved = self._coord(before).readings.to_state()
        assert saved == {COMP: CLIMATE}
        after = CompanionSensors((COMP,))  # a restart: fresh object
        self._coord(after).readings.restore(saved)
        # The companion reads a whole number, the thermostat is whole: no proof evidence in this reading at all.
        r = _resolve({CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("69.0")}, after)
        assert (r.value, r.companion_entity) == (69.0, COMP)

    def test_without_the_latch_a_restart_forgets(self):
        r = _resolve(
            {CLIMATE: _state("heat", {"current_temperature": 69}), COMP: _state("69.0")}, CompanionSensors((COMP,))
        )
        assert r.companion_entity is None

    def test_old_state_without_the_key_loads(self):
        companion = CompanionSensors((COMP,))
        coord = self._coord(companion)
        coord.readings.restore(None)
        coord.readings.restore("garbage")
        assert not companion.proven

    def test_other_thermostat_or_removed_companion_is_dropped(self):
        companion = CompanionSensors((COMP,))
        self._coord(companion).readings.restore({COMP: "climate.other", 5: CLIMATE})
        assert not companion.proven
        companion.proven.add(COMP)
        companion.entities = (COMP2,)  # COMP removed from the device
        assert self._coord(companion).readings.to_state() == {COMP: CLIMATE}  # no discovery has run yet: kept
        companion.discovered = True
        assert self._coord(companion).readings.to_state() == {}
        companion.entities = ()  # a discovery that ran and found nothing prunes too
        companion.proven.add(COMP)
        assert self._coord(companion).readings.to_state() == {}


class TestDiscoveredGate1775:
    def _coord(self, running):
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord.hass = MagicMock()
        coord.hass.is_running = running
        coord.config = {"climate_entity": CLIMATE}
        coord.readings.companion = CompanionSensors()
        return coord

    @pytest.mark.parametrize(
        ("running", "found", "expected"), [(False, (), False), (True, (), True), (False, (COMP,), True)]
    )
    def test_empty_discovery_counts_only_once_ha_is_running(self, running, found, expected):
        coord = self._coord(running)
        with patch(
            "custom_components.climate_advisor.readings_live.discover_companion_temp_sensors", return_value=found
        ):
            coord.readings.companion_temp_sensors()
        assert coord.readings.companion.discovered is expected
