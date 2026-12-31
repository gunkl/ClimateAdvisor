"""Issue #1541: a margin reading never arms the side the day (or the weather) is working against.

Occupant framing: on a cold night the bedtime band (e.g. 64-72) puts the cool-arming threshold (72 - 2 = 70) at the
daytime comfort floor, so a normal house at ~70 at bedtime flipped the thermostat heat -> cool and the AC ran on a
cold night. The mirror: a hot day, the house at ~71 at wake-up flipped cool -> heat. Now:

- a day with a native family (cold/cool -> heating, hot/warm -> cooling) keeps its family when the reading is only
  inside the margin of the AGAINST-grain edge; a real breach of that edge still switches at once;
- a mild day follows passive drift with the CURRENT outdoor reading (outdoor below indoor: no margin cooling;
  above: no margin heating); outdoor unknown keeps the plain margin rule;
- a comfort restore refreshes the band the reactive check judges against.

Leaf tests drive the pure leaf; the engine tests drive the real ``AutomationEngine`` / the production harness.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from custom_components.climate_advisor.comfort_band import ComfortBand
from custom_components.climate_advisor.comfort_family_decision import (
    ComfortFamilyInputs,
    ComfortFamilyOutcome,
    decide_comfort_family,
)
from custom_components.climate_advisor.const import OUTDOOR_SENSOR_STALE_HOURS
from tests.test_comfort_settling_guard import (
    _AUTOMATION,
    _apply,
    _classification,
    _Clock,
    _make_engine,
    _mode,
    _reactive,
    _run,
)

_NOW = datetime(2026, 8, 31, 12, 0, 0)
H = "heating"
C = "cooling"
_GOLDEN = Path(__file__).resolve().parent.parent / "tools" / "simulations" / "golden"


def _decide(indoor, *, current, native, outdoor=None, floor=64.0, ceiling=72.0, **kw):
    params = {
        "current_family": current,
        "default_family": H if current is None else current,
        "indoor": indoor,
        "floor": floor,
        "ceiling": ceiling,
        "margin_f": 2.0,
        "natural_vent_active": False,
        "whf_owns_hvac": False,
        "now": _NOW,
        "native_family": native,
        "outdoor": outdoor,
    }
    params.update(kw)
    return decide_comfort_family(ComfortFamilyInputs(**params))


class TestLeafNativeFamilyDays:
    def test_cold_day_heat_current_indoor_at_the_cool_margin_stays_heat(self):
        d = _decide(70.5, current=H, native=H)  # 72 - 2 = 70: inside the cool margin
        assert d.outcome is ComfortFamilyOutcome.HOLD and d.target_family == H and not d.breach

    def test_hot_day_cool_current_indoor_at_the_heat_margin_stays_cool(self):
        d = _decide(65.5, current=C, native=C)  # 64 + 2 = 66: inside the heat margin
        assert d.outcome is ComfortFamilyOutcome.HOLD and d.target_family == C and not d.breach

    def test_cold_day_ceiling_breach_still_switches_at_once(self):
        d = _decide(72.5, current=H, native=H)
        assert d.outcome is ComfortFamilyOutcome.SWITCH and d.target_family == C and d.breach

    def test_hot_day_floor_breach_still_switches_at_once(self):
        d = _decide(63.5, current=C, native=C)
        assert d.outcome is ComfortFamilyOutcome.SWITCH and d.target_family == H and d.breach

    def test_native_side_still_arms_from_its_margin(self):
        assert _decide(65.5, current=C, native=H).target_family == H  # cold day, heat margin, cool current
        assert _decide(70.5, current=H, native=C).target_family == C  # hot day, cool margin, heat current

    def test_unknown_family_adopts_the_default_not_the_against_grain_side(self):
        d = _decide(70.5, current=None, native=H, default_family=H)
        assert d.target_family == H


class TestLeafMildDayPassiveDrift:
    def test_outdoor_below_indoor_does_not_margin_arm_cooling(self):
        d = _decide(70.5, current=H, native=None, outdoor=55.0)
        assert d.outcome is ComfortFamilyOutcome.HOLD and d.target_family == H

    def test_outdoor_above_indoor_does_not_margin_arm_heating(self):
        d = _decide(65.5, current=C, native=None, outdoor=80.0)
        assert d.outcome is ComfortFamilyOutcome.HOLD and d.target_family == C

    def test_outdoor_above_indoor_still_margin_arms_cooling(self):
        assert _decide(70.5, current=H, native=None, outdoor=80.0).target_family == C

    def test_outdoor_below_indoor_still_margin_arms_heating(self):
        assert _decide(65.5, current=C, native=None, outdoor=50.0).target_family == H

    def test_outdoor_unknown_keeps_the_plain_margin_rule(self):
        assert _decide(70.5, current=H, native=None, outdoor=None).target_family == C
        assert _decide(65.5, current=C, native=None, outdoor=None).target_family == H

    def test_breaches_switch_whatever_the_outdoor_says(self):
        assert _decide(72.5, current=H, native=None, outdoor=55.0).target_family == C
        assert _decide(63.5, current=C, native=None, outdoor=80.0).target_family == H


class TestLeafSingleFamilyUnchanged:
    def test_heat_only_and_cool_only(self):
        assert _decide(70.5, current=C, native=C, supports_cool=False).target_family == H
        assert _decide(65.5, current=H, native=H, supports_heat=False).target_family == C

    def test_lockout_masks_a_side_before_the_margin_logic(self):
        """#1699: a locked-out cool side (supports_cool False) answers heating at once, even on a hot day."""
        d = _decide(70.5, current=C, native=C, supports_cool=False)
        assert d.outcome is ComfortFamilyOutcome.SWITCH and d.target_family == H


# ---------------------------------------------------------------------------
# Engine: the outdoor reading reaches the leaf; the shell honours the rule
# ---------------------------------------------------------------------------


class TestEngineThreadsOutdoor:
    def test_mild_day_outdoor_below_indoor_keeps_heat_in_the_cool_margin(self):
        engine = _make_engine(indoor=73.0, mode="heat")  # band 68-74: 73 is inside the cool margin
        engine._last_outdoor_temp = 50.0
        _apply(engine, _Clock(), "mild", 73.0)
        assert _mode(engine) == "heat"

    def test_mild_day_outdoor_above_indoor_arms_cool_in_the_cool_margin(self):
        engine = _make_engine(indoor=73.0, mode="heat")
        engine._last_outdoor_temp = 85.0
        _apply(engine, _Clock(), "mild", 73.0)
        assert _mode(engine) == "cool"

    def test_mild_day_outdoor_unknown_arms_cool_as_before(self):
        engine = _make_engine(indoor=73.0, mode="heat")
        _apply(engine, _Clock(), "mild", 73.0)
        assert _mode(engine) == "cool"

    def test_mild_day_outdoor_above_indoor_keeps_cool_in_the_heat_margin(self):
        engine = _make_engine(indoor=69.0, mode="cool")  # band 68-74: 69 is inside the heat margin (up to 70)
        engine._last_outdoor_temp = 85.0
        _apply(engine, _Clock(), "mild", 69.0)
        assert _mode(engine) == "cool", "the house is drifting warmer: no margin heating"

    def test_mild_day_outdoor_below_indoor_arms_heat_in_the_heat_margin(self):
        engine = _make_engine(indoor=69.0, mode="cool")
        engine._last_outdoor_temp = 50.0
        _apply(engine, _Clock(), "mild", 69.0)
        assert _mode(engine) == "heat"

    def test_mild_day_outdoor_unknown_arms_heat_in_the_heat_margin(self):
        engine = _make_engine(indoor=69.0, mode="cool")
        _apply(engine, _Clock(), "mild", 69.0)
        assert _mode(engine) == "heat"


class TestStaleOutdoorIsIgnored:
    """The cached outdoor reading is never cleared, so its age is checked (OUTDOOR_SENSOR_STALE_HOURS)."""

    def _engine(self, age_h: float):
        engine = _make_engine(indoor=73.0, mode="heat")  # cool margin of 68-74
        clock = _Clock()
        with patch(f"{_AUTOMATION}.dt_util.now", side_effect=clock):
            engine.update_outdoor_temp(50.0)  # the real writer stamps the arrival time
        clock.advance(hours=age_h)
        return engine, clock

    def test_fresh_reading_suppresses_margin_cooling(self):
        engine, clock = self._engine(1.0)
        _apply(engine, clock, "mild", 73.0)
        assert _mode(engine) == "heat"

    def test_stale_reading_keeps_the_plain_margin_rule(self):
        engine, clock = self._engine(OUTDOOR_SENSOR_STALE_HOURS + 1.0)
        _apply(engine, clock, "mild", 73.0)
        assert _mode(engine) == "cool", "a stale outdoor value must not steer the selector"

    def test_lockouts_still_read_the_cached_value(self):
        engine, _clock = self._engine(OUTDOOR_SENSOR_STALE_HOURS + 1.0)
        assert engine._last_outdoor_temp == 50.0


class TestSuppressedMarginReason:
    def test_native_day_names_the_grain(self):
        d = _decide(70.5, current=H, native=H)
        assert d.reason.msg.key == "activity.reason_cf_margin_against_grain"

    def test_mild_day_names_the_drift(self):
        d = _decide(70.5, current=H, native=None, outdoor=55.0)
        assert d.reason.msg.key == "activity.reason_cf_margin_against_drift"

    def test_a_true_gap_keeps_the_hysteresis_reason(self):
        d = _decide(68.0, current=H, native=H)
        assert d.reason.msg.key == "activity.reason_cf_hysteresis_gap"


# ---------------------------------------------------------------------------
# Harness: bedtime on a cold night with a realistic 0.5 F thermostat swing
# ---------------------------------------------------------------------------


def _run_golden_with_swing(monkeypatch, name, swing=0.5):
    from tools.sim_harness import fake_hass as _fh  # noqa: PLC0415
    from tools.sim_harness.run_production import run_production_scenario  # noqa: PLC0415

    monkeypatch.setattr(_fh, "THERMOSTAT_ACTION_DEADBAND_F", swing)
    scenario = json.loads((_GOLDEN / f"{name}.json").read_text(encoding="utf-8"))
    return run_production_scenario(scenario)


def _family_switches(result):
    return [p for et, p, *_ in result.event_log if et == "comfort_family_switch"]


class TestBedtimeColdNightHarness:
    def test_bedtime_keeps_heat_with_a_realistic_thermostat_swing(self, monkeypatch):
        r = _run_golden_with_swing(monkeypatch, "cool_all_day_heat_all_day")
        cool_writes = [
            a for a in r.action_log if a.get("domain") == "climate" and a.get("data", {}).get("hvac_mode") == "cool"
        ]
        assert cool_writes == [], "no cool write on the cold day, bedtime included"
        sleep_heat = [
            a
            for a in r.action_log
            if a.get("data", {}).get("hvac_mode") == "heat" and a.get("data", {}).get("temperature") == 64.0
        ]
        assert sleep_heat, "bedtime arms heat at the 64 F sleep floor"
        assert not [p for p in _family_switches(r) if p.get("resolved_family") == "cooling" and not p.get("breach")], (
            "no heating -> cooling margin switch"
        )

    def test_wake_mirror_on_a_hot_day_keeps_cool(self, monkeypatch):
        from tools.sim_harness import fake_hass as _fh  # noqa: PLC0415
        from tools.sim_harness.run_production import run_production_scenario  # noqa: PLC0415

        monkeypatch.setattr(_fh, "THERMOSTAT_ACTION_DEADBAND_F", 0.5)
        scenario = {
            "name": "wake_mirror_1541",
            "config": {
                "comfort_heat": 70,
                "comfort_cool": 75,
                "setback_heat": 62,
                "setback_cool": 80,
                "sleep_time": "22:30",
                "wake_time": "06:30",
                "sleep_heat": 64,
                "sleep_cool": 78,
            },
            "events": [
                {"time": "2026-07-14T21:00:00", "type": "temp_update", "indoor_f": 77.0, "outdoor_f": 80.0},
                {
                    "time": "2026-07-14T21:01:00",
                    "type": "classification",
                    "day_type": "hot",
                    "hvac_mode": "cool",
                    "windows_recommended": False,
                },
                {"time": "2026-07-14T22:30:00", "type": "bedtime"},
                {"time": "2026-07-14T23:30:00", "type": "temp_update", "indoor_f": 75.0, "outdoor_f": 72.0},
                {"time": "2026-07-15T01:30:00", "type": "temp_update", "indoor_f": 72.5, "outdoor_f": 70.0},
                {"time": "2026-07-15T03:30:00", "type": "temp_update", "indoor_f": 71.0, "outdoor_f": 68.0},
                {"time": "2026-07-15T06:29:00", "type": "temp_update", "indoor_f": 71.0, "outdoor_f": 69.0},
                {"time": "2026-07-15T06:30:00", "type": "wakeup"},
            ],
            "assertions": [],
        }
        r = run_production_scenario(scenario)
        heat_writes = [
            a for a in r.action_log if a.get("domain") == "climate" and a.get("data", {}).get("hvac_mode") == "heat"
        ]
        assert heat_writes == [], (
            "waking at 71 F (inside the heat margin of the 70 F floor) on a hot day must not arm heat"
        )


# ---------------------------------------------------------------------------
# Restores refresh the band the reactive check judges by
# ---------------------------------------------------------------------------


class TestRestoreRefreshesTheBand:
    def _scene(self):
        engine = _make_engine(indoor=71.0, mode="cool")  # home band 68-74: 71 is mid-band, the restore keeps cool
        engine._occupancy_mode = "home"
        engine._current_classification = _classification("mild")
        # The previous period armed an AWAY band (62/80); the occupant has just come home.
        engine._last_comfort_band = ComfortBand(floor=62.0, ceiling=80.0, active="ceiling", reason="away")
        return engine

    def test_home_restore_sets_the_band_it_applied(self):
        engine = self._scene()
        clock = _Clock()
        with patch(f"{_AUTOMATION}.dt_util.now", side_effect=clock):
            _run(engine._set_temperature_for_mode(engine._current_classification, reason="occupancy home"))
            expected = engine._resolved_comfort_band(engine._current_classification)
        assert engine._last_comfort_band == expected
        assert (engine._last_comfort_band.floor, engine._last_comfort_band.ceiling) == (68.0, 74.0)

    def test_reading_inside_the_restored_heat_margin_arms_heat_on_the_next_tick(self):
        engine = self._scene()
        clock = _Clock()
        with patch(f"{_AUTOMATION}.dt_util.now", side_effect=clock):
            _run(engine._set_temperature_for_mode(engine._current_classification, reason="occupancy home"))
        assert _mode(engine) == "cool"
        clock.advance(minutes=15)  # past the 600 s dwell lock
        _reactive(engine, clock, 69.0)  # inside the restored 68 floor's heat margin (70), mid-band of the stale 62/80
        assert _mode(engine) == "heat", "the reactive check must judge by the restored band, not the away band"
