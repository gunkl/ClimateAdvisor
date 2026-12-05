"""Issue #1826: the bedroom (sleep-window) sensor is not the room's reading on away / vacation nights.

Occupant story: on vacation the house sits at the setback (60 F / 82 F), the thermostat reads 59 F and the bedroom
sensor ~2 F colder (57.4 F). Climate Advisor used to judge the setback against the bedroom reading because the sleep
window is a clock rule, so it logged false ``comfort_undertemp`` incidents, a false output stall and false violation
minutes, and the Status card, chart and briefing showed the bedroom's temperature for an empty house. Home and guest
keep the bedroom sensor at night; a thermostat that reads falsely high after a furnace shut-down (#1676) is still a
reason to read the bedroom sensor, and a real shortfall on the thermostat still raises the incident.

Real coordinator + engine on the #1194 ``Night`` rig; the pure rules are tested directly.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import operation_timeline as ot
from custom_components.climate_advisor.ai_skills_context import build_state_cross_validation_context
from custom_components.climate_advisor.automation import (
    AutomationEngine,
    _in_sleep_window,
    indoor_resolver_kwargs,
    sleep_sensor_counts,
)
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.indoor_temp import resolve_indoor_temp_with_provenance
from custom_components.climate_advisor.learning import DailyRecord
from tests.test_remote_offset_gates_1194b import BEDROOM, Night
from tests.test_thermostat_recal_1676 import CLIMATE, SLEEP, T0, _active_recal, _hass, _house

_OCCUPANCIES = ["home", "guest", "away", "vacation"]
_SETBACK = {"setback_heat": 63.0, "setback_cool": 79.0}  # vacation = away -/+ 3 = 60 / 82


# --------------------------------------------------------------------------------------------- the pure rule
class TestPredicate:
    @pytest.mark.parametrize("occupancy", _OCCUPANCIES)
    @pytest.mark.parametrize("in_window", [True, False])
    def test_matrix(self, occupancy: str, in_window: bool) -> None:
        expected = in_window and occupancy in ("home", "guest")
        assert sleep_sensor_counts(in_window, occupancy) is expected

    def test_unknown_occupancy_keeps_the_bedroom_sensor(self) -> None:
        assert sleep_sensor_counts(True, None) is True  # a bare engine / no mode yet behaves as before

    @pytest.mark.parametrize(
        ("sleep", "wake", "clock", "in_window"),
        [
            ("22:30", "07:00", "23:30", True),  # wrapping window, before midnight
            ("22:30", "07:00", "03:00", True),  # wrapping window, after midnight
            ("22:30", "07:00", "12:00", False),
            ("01:00", "07:00", "03:00", True),  # bedtime after midnight: no wrap (#1376)
            ("01:00", "07:00", "23:30", False),
        ],
    )
    @pytest.mark.parametrize("occupancy", _OCCUPANCIES)
    def test_with_the_clock_rule(self, sleep, wake, clock, in_window, occupancy) -> None:
        hour, minute = (int(p) for p in clock.split(":"))
        now = datetime(2026, 12, 5, hour, minute, tzinfo=UTC)
        cfg = {"sleep_time": sleep, "wake_time": wake}
        assert _in_sleep_window(now, cfg) is in_window
        assert sleep_sensor_counts(_in_sleep_window(now, cfg), occupancy) is (
            in_window and occupancy in ("home", "guest")
        )


class TestResolverKwargs:
    def _kwargs(self, occupancy: str, **config) -> dict:
        return indoor_resolver_kwargs(
            hass=MagicMock(),
            config={"sleep_indoor_temp_entity": SLEEP, **config},
            climate_entity=CLIMATE,
            unit="fahrenheit",
            in_sleep_window=True,
            occupancy_mode=occupancy,
            companion=MagicMock(),
            recal=MagicMock(),
        )

    @pytest.mark.parametrize("occupancy", _OCCUPANCIES)
    def test_the_sleep_flag_follows_the_occupancy(self, occupancy: str) -> None:
        assert self._kwargs(occupancy)["in_sleep_window"] is (occupancy in ("home", "guest"))

    def test_the_off_settings_still_drop_the_shared_state(self) -> None:
        kw = self._kwargs("home", thermostat_companion_sensor="off", thermostat_recalibration_guard=False)
        assert kw["companion"] is None and kw["recal"] is None
        kw = self._kwargs("home")
        assert kw["companion"] is not None and kw["recal"] is not None

    def test_the_engine_and_the_coordinator_build_the_same_kwargs(self) -> None:
        n = Night("hvac_fan", "heat", config=_SETBACK)
        for occupancy in _OCCUPANCIES:
            n.co._occupancy_mode = occupancy
            n.ae.set_occupancy_mode(occupancy)
            with n.sch.installed():
                engine_kw = n.ae._indoor_resolver_kwargs()
                reading = n.co._get_indoor_temp_with_provenance()
            assert engine_kw["in_sleep_window"] is (occupancy in ("home", "guest"))
            assert (reading.source_entity == BEDROOM) is (occupancy in ("home", "guest"))


class TestResolver:
    def _read(self, occupancy: str, recal=None):
        kw = indoor_resolver_kwargs(
            hass=_hass(_house(climate=59, sleep="57.4")),
            config={"indoor_temp_source": "climate_fallback", "sleep_indoor_temp_entity": SLEEP},
            climate_entity=CLIMATE,
            unit="fahrenheit",
            in_sleep_window=True,
            occupancy_mode=occupancy,
            companion=None,
            recal=recal,
        )
        return resolve_indoor_temp_with_provenance(**kw, now=T0)

    @pytest.mark.parametrize("occupancy", ["away", "vacation"])
    def test_away_and_vacation_read_the_thermostat(self, occupancy: str) -> None:
        reading = self._read(occupancy)
        assert (reading.value, reading.source_entity, reading.remote_context) == (59.0, CLIMATE, None)

    @pytest.mark.parametrize("occupancy", ["home", "guest"])
    def test_home_and_guest_keep_the_bedroom_sensor(self, occupancy: str) -> None:
        reading = self._read(occupancy)
        assert (reading.value, reading.source_entity) == (57.4, SLEEP)
        assert reading.primary_value == 59.0

    def test_a_lying_thermostat_is_still_a_reason_for_the_sleep_sensor_in_vacation(self) -> None:
        """#1676: after a furnace shut-down the thermostat reads falsely high; the sleep sensor is the alternate."""
        kw = indoor_resolver_kwargs(
            hass=_hass(_house(climate=75, sleep="70.5")),
            config={"indoor_temp_source": "climate_fallback", "sleep_indoor_temp_entity": SLEEP},
            climate_entity=CLIMATE,
            unit="fahrenheit",
            in_sleep_window=True,
            occupancy_mode="vacation",
            companion=None,
            recal=_active_recal(),
        )
        reading = resolve_indoor_temp_with_provenance(**kw, now=T0)
        assert (reading.value, reading.source_entity, reading.recal_entity) == (70.5, SLEEP, SLEEP)


# --------------------------------------------------------------------------------------------- the real house
def _vacation_night(direction: str = "heat", bedroom_f: float = 57.4, thermostat_f: float = 59.0) -> Night:
    n = Night("hvac_fan", direction, bedroom_f=bedroom_f, config=_SETBACK)
    n.co._occupancy_mode = "vacation"
    n.ae.set_occupancy_mode("vacation")
    n.thermostat_reports(current_temperature=thermostat_f)
    return n


def _fresh_record(n: Night) -> None:
    n.co._today_record = DailyRecord(date="2026-11-02", day_type="cold", trend_direction="stable")
    n.co._last_violation_check = None


def _scan(n: Night) -> list[dict]:
    n.co._event_log[:] = [e for e in n.co._event_log if e.get("type") != "incident_detected"]
    with n.sch.installed():
        n.co._detect_and_emit_incidents()
    return [
        e
        for e in n.co._event_log
        if e.get("type") == "incident_detected" and e["incident_class"] in ("comfort_undertemp", "comfort_violation")
    ]


class TestVacationNight:
    def test_the_vacation_band_is_judged_against_the_thermostat(self) -> None:
        n = _vacation_night()
        with n.sch.installed():
            assert n.co._resolve_active_comfort_band() == (60.0, 82.0)
            assert n.co._get_indoor_temp() == 59.0
        assert _scan(n) == []  # 59 is inside the thermostat's swing of the 60 F floor; the bedroom's 57.4 is not read

    def test_a_real_shortfall_on_the_thermostat_still_fires_and_names_both_readings(self) -> None:
        n = _vacation_night(thermostat_f=58.0)
        inc = _scan(n)
        assert [e["incident_class"] for e in inc] == ["comfort_undertemp"]
        assert inc[0]["indoor_f"] == 58.0
        assert inc[0]["indoor_primary_f"] == 58.0
        assert inc[0]["indoor_source_role"] == "thermostat"

    def test_the_payload_carries_the_thermostats_own_reading_at_home_too(self) -> None:
        n = Night("hvac_fan", "heat", bedroom_f=61.0, config=_SETBACK)  # home, asleep: the bedroom is the judged room
        n.thermostat_reports(current_temperature=66.0)
        inc = _scan(n)
        assert [e["incident_class"] for e in inc] == ["comfort_undertemp"]
        assert inc[0]["indoor_f"] == 61.0 and inc[0]["indoor_primary_f"] == 66.0
        assert inc[0]["indoor_source_role"] == "sleep_sensor"

    def test_cool_mirror_a_hot_bedroom_does_not_fire_on_a_summer_vacation(self) -> None:
        n = _vacation_night("cool", bedroom_f=83.6, thermostat_f=81.0)  # vacation ceiling 82 (79 + 3)
        assert n.co._get_indoor_temp() == 81.0
        assert _scan(n) == []
        n.thermostat_reports(current_temperature=84.0)
        assert [e["incident_class"] for e in _scan(n)] == ["comfort_violation"]

    def test_away_is_the_same_as_vacation(self) -> None:
        n = Night("hvac_fan", "heat", bedroom_f=57.4, config=_SETBACK)
        n.co._occupancy_mode = "away"
        n.ae.set_occupancy_mode("away")
        n.thermostat_reports(current_temperature=59.5)  # away floor 63 -> well below it: a real shortfall
        assert n.co._get_indoor_temp() == 59.5
        assert [e["incident_class"] for e in _scan(n)] == ["comfort_undertemp"]
        n.thermostat_reports(current_temperature=63.0)
        assert _scan(n) == []

    @staticmethod
    def _violation_minutes(n: Night) -> float:
        """Minutes ``_track_indoor_comfort`` books for one 15-minute cycle read through the real resolver."""
        _fresh_record(n)
        with n.sch.installed():
            # The band the Comfort Score judges is the chart's cached one (not resolved in this rig); hold it at the
            # vacation band the occupant has, so only the indoor side varies.
            n.co._comfort_score_band_now = lambda: (60.0, 82.0)
            n.co._last_violation_check = dt_util.now() - timedelta(minutes=15)
            n.co._track_indoor_comfort(n.co._get_indoor_temp())
        return float(n.co._today_record.comfort_violations_minutes)

    def test_no_violation_minutes_while_the_thermostat_is_inside_its_swing(self) -> None:
        assert self._violation_minutes(_vacation_night()) == 0.0

    def test_violation_minutes_still_count_a_real_shortfall(self) -> None:
        assert self._violation_minutes(_vacation_night(thermostat_f=57.0)) == pytest.approx(15.0)

    @staticmethod
    def _stall_events_after_four_hours(n: Night) -> list[dict]:
        for _ in range(9):  # every 30 minutes, as the coordinator's cycle scans
            _scan(n)
            n.wait(30 * 60)
        return [e for e in n.co._event_log if e.get("type") == "hvac_output_stall"]

    def test_no_output_stall_while_the_thermostat_is_inside_its_swing(self) -> None:
        assert self._stall_events_after_four_hours(_vacation_night()) == []

    def test_a_real_shortfall_with_no_equipment_running_still_stalls(self) -> None:
        assert self._stall_events_after_four_hours(_vacation_night(thermostat_f=56.0)) != []

    def test_status_does_not_claim_the_sleep_sensor_is_active(self) -> None:
        n = _vacation_night()
        with n.sch.installed():
            reading = n.co._get_indoor_temp_with_provenance()
        assert reading.source_entity == n.ce
        assert reading.value == 59.0 and reading.value == reading.primary_value
        home = Night("hvac_fan", "heat", bedroom_f=57.4, config=_SETBACK)
        with home.sch.installed():
            assert home.co._get_indoor_temp_with_provenance().source_entity == BEDROOM

    def test_the_cross_validation_judges_the_vacation_band_and_the_resolved_reading(self) -> None:
        n = _vacation_night()  # the static daytime floor is 66: the old text said "below comfort_heat 66"
        with n.sch.installed():
            text = asyncio.run(build_state_cross_validation_context(n.fh, n.co))
        assert "[FLAG]" not in text and "[OK]" in text
        low = _vacation_night(thermostat_f=57.0)
        with low.sch.installed():
            text = asyncio.run(build_state_cross_validation_context(low.fh, low.co))
        assert "[FLAG]" in text and "60.0" in text  # flagged against the 60 F vacation floor, not the daytime 66 F

    def test_the_cross_validation_reads_the_room_the_incident_scan_reads(self) -> None:
        """At home and asleep that room is the bedroom (61 F), not the thermostat's attribute (66 F)."""
        n = Night("hvac_fan", "heat", bedroom_f=61.0, config=_SETBACK)
        n.thermostat_reports(current_temperature=66.0)
        with n.sch.installed():
            text = asyncio.run(build_state_cross_validation_context(n.fh, n.co))
        assert "[FLAG]" in text and "Indoor 61.0" in text


class TestReturnHome:
    def test_the_bedroom_sensor_comes_back_with_one_announced_switch_each_way(self) -> None:
        n = Night("hvac_fan", "heat", bedroom_f=57.4, config=_SETBACK)
        n.thermostat_reports(current_temperature=59.0)
        n.co._startup_coalesce_active = False
        n.co._emit_event = MagicMock(wraps=n.co._emit_event)
        with n.sch.installed():
            n.co._refresh_indoor_sensor_health()  # at home, asleep: the bedroom sensor (first announcement, no row)
            n.co._occupancy_mode = "vacation"
            n.ae.set_occupancy_mode("vacation")
            n.co._refresh_indoor_sensor_health()
            n.co._refresh_indoor_sensor_health()  # no second row for the same switch
            n.co._occupancy_mode = "home"
            n.ae.set_occupancy_mode("home")
            n.co._refresh_indoor_sensor_health()
        rows = [c.args[1] for c in n.co._emit_event.call_args_list if c.args[0] == "indoor_source_changed"]
        assert [r["reason_key"] for r in rows] == [
            "status.indoor_source.reason_away_thermostat_only",
            "status.indoor_source.reason_sleep_started",
        ]
        assert rows[0]["to_entity"] == n.ce and rows[1]["to_entity"] == BEDROOM

    def test_the_loop_context_stays_by_the_clock_so_a_stranded_offset_is_cleared_on_return(self) -> None:
        n = Night("hvac_fan", "heat", bedroom_f=58.0, config=_SETBACK)
        n.offset_at_cap()
        n.co._occupancy_mode = "vacation"
        n.ae.set_occupancy_mode("vacation")
        with n.sch.installed():
            ctx = n.ae._remote_context()
        assert ctx is not None and ctx.key == f"sleep:{BEDROOM}", "the loop's gate, not its context, owns the answer"
        assert n.co._get_indoor_temp() != 58.0  # while the room's reading is the thermostat's


class TestListenerGate:
    def _coord(self, occupancy: str):
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord.config = {
            "climate_entity": "climate.thermostat",
            "sleep_indoor_temp_entity": "sensor.bedroom_temp",
            "sleep_time": "22:30",
            "wake_time": "06:30",
        }
        coord.automation_engine = MagicMock()
        coord.automation_engine._occupancy_mode = occupancy
        coord._occupancy_mode = occupancy
        coord._refresh_indoor_sensor_health = MagicMock()
        coord._async_run_temp_reactive_checks = AsyncMock()
        coord._async_remote_offset_tick = AsyncMock()
        return coord

    @pytest.mark.parametrize(
        ("occupancy", "runs"), [("home", True), ("guest", True), ("away", False), ("vacation", False)]
    )
    def test_a_bedroom_reading_at_night_wakes_the_checks_only_when_someone_is_home(self, occupancy, runs) -> None:
        from unittest.mock import patch

        coord = self._coord(occupancy)
        with patch(
            "custom_components.climate_advisor.coordinator.dt_util.now", return_value=datetime(2026, 12, 5, 2, 0)
        ):
            asyncio.run(ClimateAdvisorCoordinator._on_sleep_indoor_temp_changed(coord, MagicMock()))
        assert coord._async_run_temp_reactive_checks.called is runs
        coord._refresh_indoor_sensor_health.assert_called_once()  # the health funnel runs before the gate either way


# --------------------------------------------------------------------------------------------- the plan
class TestPlanEdges:
    def _snap(self, gap=2.3):
        import dataclasses

        from tests.timeline_fixtures import make_snapshot

        return dataclasses.replace(make_snapshot("cold", sleep_sensor="bedroom sensor"), sleep_gap_f=gap)

    def _seg(self, occupancy: str) -> ot.Segment:
        t = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)
        return ot.Segment(t, t, 66.0, 72.0, "floor", "sleep", "heat", True, occupancy)

    @pytest.mark.parametrize("occupancy", ["away", "vacation"])
    def test_an_empty_house_holds_no_bedroom_gap(self, occupancy: str) -> None:
        assert ot._sleep_loop_edges(self._snap(), self._seg(occupancy)) == (66.0, 72.0)

    @pytest.mark.parametrize("occupancy", ["home", "guest"])
    def test_an_occupied_night_still_does(self, occupancy: str) -> None:
        assert ot._sleep_loop_edges(self._snap(), self._seg(occupancy)) == pytest.approx((68.3, 72.0))


# --------------------------------------------------------------------------------------------- engine only
def test_a_bare_engine_without_an_occupancy_mode_still_resolves() -> None:
    ae = object.__new__(AutomationEngine)
    ae.hass = MagicMock()
    ae.config = {"sleep_indoor_temp_entity": SLEEP, "sleep_time": "22:30", "wake_time": "06:30"}
    ae.climate_entity = CLIMATE
    ae.indoor_companion = None
    ae.indoor_recal = None
    assert ae._indoor_resolver_kwargs()["in_sleep_window"] in (True, False)


class TestReviewFollowUps:
    @pytest.mark.parametrize(
        ("occupancy", "expected"), [("home", "sensor.bedroom"), ("vacation", None), ("away", None)]
    )
    def test_the_night_plan_targets_the_bedroom_only_when_it_counts(self, occupancy, expected, monkeypatch) -> None:
        from custom_components.climate_advisor import coordinator as coord_mod

        seen: dict = {}

        def _stop(**kw):
            seen.update(kw)
            raise RuntimeError("stop")

        monkeypatch.setattr(coord_mod.v4_shadow, "night_inputs", _stop)
        co = object.__new__(ClimateAdvisorCoordinator)
        co.config = {"sleep_indoor_temp_entity": "sensor.bedroom"}
        co._v4_last_future = {"corrected": [1]}
        co._chart_log = MagicMock()
        co._chart_log.last_entry.return_value = {}
        co._v4_store = MagicMock()
        co._timeline_latch = MagicMock()
        co._timeline_latch.timeline = None
        snap = MagicMock()
        snap.occupancy_mode = occupancy
        snap.band_at = lambda *_a: MagicMock(floor=60.0, ceiling=82.0)
        snap.indoor_primary = None
        snap.thermal_model = {}
        now = datetime(2026, 1, 5, 22, 0, tzinfo=UTC)
        with pytest.raises(RuntimeError, match="stop"):
            co._timeline_night_plan(
                snap, now, now + timedelta(hours=8), MagicMock(), MagicMock(), {"primary": "_ca"}, None
            )
        assert seen["target_sensor"] == expected

    def test_a_failing_health_refresh_cannot_skip_the_occupancy_change(self) -> None:
        n = Night("hvac_fan", "heat", bedroom_f=57.4, config=_SETBACK)
        n.co._refresh_indoor_sensor_health = MagicMock(side_effect=RuntimeError("boom"))
        n.co._compute_occupancy_mode = MagicMock(return_value="vacation")
        with n.sch.installed():
            asyncio.run(n.co._apply_confirmed_occupancy_change("input_boolean.vacation"))
        assert n.co._occupancy_mode == "vacation"

    def test_the_cross_validation_text_follows_the_gate_and_the_active_band(self) -> None:
        low = _vacation_night(thermostat_f=57.0)
        low.co._is_tolerated_comfort_deviation = MagicMock(return_value=False)
        with low.sch.installed():
            text = asyncio.run(build_state_cross_validation_context(low.fh, low.co))
        assert "active band floor" in text and "not tolerated by the comfort tolerance gate" in text
        low.co._is_tolerated_comfort_deviation = MagicMock(side_effect=RuntimeError("x"))
        with low.sch.installed():
            assert "STATE CROSS-VALIDATION" in asyncio.run(build_state_cross_validation_context(low.fh, low.co))
