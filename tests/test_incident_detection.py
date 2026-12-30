"""Tests for coordinator.watch.detect_incidents (simulation feedback loop).

Covers:
- comfort_violation incident detection and emit
- comfort_violation deduplication (one incident per 30-min window)
- rapid_override_after_automation incident detection
- simulate.py: ODE ceiling guard fires with ode_enabled=true
- simulate.py: track=integration assertions are skipped (not failed)
- simulate.py: override_cleared assertion on occupancy_change_with_override scenario
"""

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Import path setup — tools/ must be on sys.path for simulate imports
# ---------------------------------------------------------------------------
_TOOLS_DIR = Path(__file__).parent.parent / "tools"
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from simulate import run_scenario_production as run_scenario  # noqa: E402

# ── HA module stubs (must happen before importing climate_advisor) ──
if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

# ---------------------------------------------------------------------------
# Coordinator stub helpers
# ---------------------------------------------------------------------------


def _make_coordinator_stub(config: dict | None = None):
    """Build a minimal coordinator-like object for testing detect_incidents.

    Binds _emit_event from the real ClimateAdvisorCoordinator class and gives it the real watch part.
    """
    import importlib

    coord_mod = importlib.import_module("custom_components.climate_advisor.coordinator")
    ClimateAdvisorCoordinator = coord_mod.ClimateAdvisorCoordinator
    from custom_components.climate_advisor.watch_live import WatchLive

    coord = MagicMock()
    coord.config = {
        "comfort_heat": 70,
        "comfort_cool": 75,
        **(config or {}),
    }
    coord._event_log = []
    coord.data = {}
    coord.automation_engine = MagicMock()
    coord.automation_engine._occupancy_mode = "home"
    coord.automation_engine._natural_vent_active = False
    coord.automation_engine._manual_override_active = False

    # Bind real methods
    coord._emit_event = types.MethodType(ClimateAdvisorCoordinator._emit_event, coord)
    coord.watch = WatchLive(coord)
    # Issue #481: detect_incidents()/_emit_incident() now resolve the active
    # comfort band via _resolve_active_comfort_band() (which routes through
    # select_comfort_band() when a real DayClassification is present). Since `coord` is a
    # bare MagicMock (not a real coordinator), binding the REAL _resolve_active_comfort_band
    # here would read coord.current_classification as an auto-generated MagicMock attribute
    # (truthy, not None) and feed it into select_comfort_band() — exercising the real,
    # wall-clock-dependent sleep-window branch these tests aren't about and were never
    # written to control. These tests are specifically about detect_incidents()'s
    # own threshold/dedup/tolerance logic, so stub this exact seam to return the static
    # comfort_heat/comfort_cool this test file's config dicts already set — preserving the
    # pre-#481 test semantics for the behavior under test here. select_comfort_band()'s own
    # sleep/away/vacation-aware resolution is covered separately by
    # tools/simulations/pending/issue-481-sleep-band-no-false-undertemp-incident.json.
    coord._resolve_active_comfort_band = lambda: (
        coord.config.get("comfort_heat"),
        coord.config.get("comfort_cool"),
    )
    # Issue #918: detect_incidents() now reads indoor temp via
    # self.readings.indoor_temp() (fresh) instead of self.data["indoor_temp"] (cached, up to
    # 30-min stale) — see coordinator.py for why. `coord` is a bare MagicMock, so stub this
    # seam the same way _resolve_active_comfort_band is stubbed above: these tests are about
    # detect_incidents()'s own threshold/dedup/tolerance logic, not about the real
    # sleep-window-aware sensor resolution (covered separately by
    # tests/test_incident_detection.py::TestSleepWakeBoundaryFreshness). Each test sets
    # coord.readings.indoor_temp.return_value directly instead of coord.data["indoor_temp"].
    coord.readings.indoor_temp = MagicMock(return_value=None)
    # Issue #1049 (change 8): comfort incidents carry the thermostat context; the real part builds it.
    coord.hass = MagicMock()
    coord.hass.states.get.return_value = None
    # Issue #411: shared nat-vent-tolerance comfort-deviation gate, consumed by both
    # detect_incidents (above) and coordinator.py's comfort_violations_minutes
    # accumulation (tested separately below via direct calls on this same bound method).
    coord._is_nat_vent_tolerated_deviation = types.MethodType(
        ClimateAdvisorCoordinator._is_nat_vent_tolerated_deviation, coord
    )
    # Issue #1258: the swing tolerance joins the nat-vent one in the shared gate; bind its real methods.
    for _name in (
        "_learned_swings",
        "_thermostat_hvac_mode",
        "_is_within_thermostat_hysteresis",
        "_is_tolerated_comfort_deviation",
        "_is_expected_control_deviation",  # Issue #1678
        "_is_loop_tolerated_deviation",
        "_remote_loop_view",
        "_is_wake_step_recovery",
    ):
        setattr(coord, _name, types.MethodType(getattr(ClimateAdvisorCoordinator, _name), coord))
    return coord


def _utc_now_str(offset_minutes: int = 0) -> str:
    """Return an ISO timestamp offset from now by offset_minutes (positive = past)."""
    t = datetime.now(UTC) - timedelta(minutes=offset_minutes)
    return t.isoformat()


# ---------------------------------------------------------------------------
# TestComfortViolationIncident
# ---------------------------------------------------------------------------


class TestComfortViolationIncident:
    def test_incident_detected_comfort_violation(self) -> None:
        """Indoor temp above comfort_cool + 0.5 → comfort_violation incident emitted."""
        coord = _make_coordinator_stub({"comfort_cool": 75})
        coord.readings.indoor_temp.return_value = 76.5
        coord.data = {"outdoor_temp": 85.0, "hvac_mode": "off"}

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            now = datetime.now(UTC)
            mock_dt.now.return_value = now

            coord.watch.detect_incidents()

        incident_events = [
            e
            for e in coord._event_log
            if e.get("type") == "incident_detected" and e.get("incident_class") == "comfort_violation"
        ]
        assert len(incident_events) == 1, "expected exactly one comfort_violation incident"
        assert incident_events[0]["indoor_f"] == 76.5

    def test_incident_detected_comfort_violation_dedup(self) -> None:
        """Calling detect_incidents twice within 30 min emits only 1 incident."""
        coord = _make_coordinator_stub({"comfort_cool": 75})
        coord.readings.indoor_temp.return_value = 76.5
        coord.data = {"outdoor_temp": 85.0, "hvac_mode": "off"}

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            now = datetime.now(UTC)
            mock_dt.now.return_value = now

            coord.watch.detect_incidents()
            # Call again 5 minutes later (still within 30-min dedup window)
            mock_dt.now.return_value = now + timedelta(minutes=5)
            coord.watch.detect_incidents()

        incident_events = [
            e
            for e in coord._event_log
            if e.get("type") == "incident_detected" and e.get("incident_class") == "comfort_violation"
        ]
        assert len(incident_events) == 1, f"dedup failed: expected 1 incident but got {len(incident_events)}"

    def test_no_incident_when_indoor_within_comfort(self) -> None:
        """Indoor temp at comfort_cool — no incident emitted."""
        coord = _make_coordinator_stub({"comfort_cool": 75})
        coord.readings.indoor_temp.return_value = 75.0
        coord.data = {"outdoor_temp": 80.0, "hvac_mode": "cool"}

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = datetime.now(UTC)
            coord.watch.detect_incidents()

        incident_events = [e for e in coord._event_log if e.get("type") == "incident_detected"]
        assert len(incident_events) == 0, "no incident expected within comfort range"

    def test_no_incident_when_nat_vent_active_and_deviation_in_tolerance(self) -> None:
        """Issue #411: in-tolerance deviation while nat-vent is actively cycling must NOT
        emit a comfort_violation incident.

        Occupant impact (before fix): WHF nat-vent is designed to let indoor oscillate
        slightly past the comfort_cool edge as part of normal cycling (see
        nat_vent_temperature_check()'s hysteresis band) — this is the system successfully
        exercising control, not a comfort failure (CLAUDE.md "Goal-Oriented Comfort Model").
        Before the fix, this momentary, expected dip was reported as a false comfort_violation
        alarm exactly as observed in the #411 activity log.
        """
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        # Within CONF_NAT_VENT_HYSTERESIS_F (default 1.0F) of the ceiling: 75.5 <= 75+1.0
        coord.readings.indoor_temp.return_value = 75.6
        coord.data = {"outdoor_temp": 72.0, "hvac_mode": "off"}

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = datetime.now(UTC)
            coord.watch.detect_incidents()

        incident_events = [e for e in coord._event_log if e.get("type") == "incident_detected"]
        assert incident_events == [], (
            f"in-tolerance nat-vent cycling dip must not be reported as an incident; got: {incident_events}"
        )

    def test_incident_still_fires_when_nat_vent_active_but_deviation_exceeds_tolerance(self) -> None:
        """A genuine, sustained deviation during nat-vent (beyond the hysteresis tolerance)
        must still fire comfort_violation — the nat-vent-aware gate only suppresses
        deviations WITHIN the designed cycling tolerance, not real comfort failures.
        """
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        # Far beyond hysteresis tolerance (default 1.0F): 79 >> 75+1.0
        coord.readings.indoor_temp.return_value = 79.0
        coord.data = {"outdoor_temp": 85.0, "hvac_mode": "off"}

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = datetime.now(UTC)
            coord.watch.detect_incidents()

        incident_events = [
            e
            for e in coord._event_log
            if e.get("type") == "incident_detected" and e.get("incident_class") == "comfort_violation"
        ]
        assert len(incident_events) == 1, (
            "a genuine sustained violation during nat-vent must still emit comfort_violation"
        )
        assert incident_events[0]["nat_vent_active"] is True

    def test_no_undertemp_incident_when_nat_vent_active_and_deviation_in_tolerance(self) -> None:
        """Same gate applied to the comfort_undertemp (low side) branch."""
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        # Within hysteresis (1.0F) below comfort_heat: 69.5 >= 70-1.0
        coord.readings.indoor_temp.return_value = 69.4
        coord.data = {"outdoor_temp": 60.0, "hvac_mode": "off"}

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = datetime.now(UTC)
            coord.watch.detect_incidents()

        incident_events = [e for e in coord._event_log if e.get("type") == "incident_detected"]
        assert incident_events == [], (
            f"in-tolerance nat-vent cycling dip (low side) must not be reported; got: {incident_events}"
        )

    def test_undertemp_incident_still_fires_beyond_tolerance_during_nat_vent(self) -> None:
        """A genuine sustained undertemp deviation during nat-vent still fires comfort_undertemp."""
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        # Far below hysteresis tolerance: 65 << 70-1.0
        coord.readings.indoor_temp.return_value = 65.0
        coord.data = {"outdoor_temp": 55.0, "hvac_mode": "off"}

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = datetime.now(UTC)
            coord.watch.detect_incidents()

        incident_events = [
            e
            for e in coord._event_log
            if e.get("type") == "incident_detected" and e.get("incident_class") == "comfort_undertemp"
        ]
        assert len(incident_events) == 1, "a genuine sustained undertemp violation during nat-vent must still fire"


# ---------------------------------------------------------------------------
# TestSleepWakeBoundaryFreshness — Issue #918
# ---------------------------------------------------------------------------


def _make_boundary_coordinator_stub(config: dict | None = None):
    """Build a coordinator stub with the REAL indoor-temp resolver bound (unlike
    _make_coordinator_stub() above, which stubs readings.indoor_temp to avoid exercising the
    real sleep-window path). This stub exists specifically to exercise that real path —
    it binds readings.indoor_temp/readings.indoor_reading so _in_sleep_window() and
    the sleep_indoor_temp_entity swap actually run against mocked hass.states.
    """
    import importlib

    coord_mod = importlib.import_module("custom_components.climate_advisor.coordinator")
    ClimateAdvisorCoordinator = coord_mod.ClimateAdvisorCoordinator
    from custom_components.climate_advisor.readings_live import ReadingsLive
    from custom_components.climate_advisor.watch_live import WatchLive

    coord = MagicMock()
    coord.hass = MagicMock()
    coord.hass.states = MagicMock()
    coord.config = {
        "climate_entity": "climate.test_thermostat",
        "indoor_temp_source": "sensor",
        "indoor_temp_entity": "sensor.primary_indoor",
        "sleep_indoor_temp_entity": "sensor.bedroom_indoor",
        "temp_unit": "fahrenheit",
        "sleep_time": "20:30",
        "wake_time": "06:30",
        "comfort_heat": 68,
        "comfort_cool": 78,
        **(config or {}),
    }
    coord._event_log = []
    coord.data = {}
    coord.automation_engine = MagicMock()
    coord.automation_engine._occupancy_mode = "home"
    coord.automation_engine._natural_vent_active = False
    coord.automation_engine._manual_override_active = False

    coord._emit_event = types.MethodType(ClimateAdvisorCoordinator._emit_event, coord)
    coord.watch = WatchLive(coord)
    coord._is_nat_vent_tolerated_deviation = types.MethodType(
        ClimateAdvisorCoordinator._is_nat_vent_tolerated_deviation, coord
    )
    # Issue #1258: the swing tolerance joins the nat-vent one in the shared gate; bind its real methods.
    for _name in (
        "_learned_swings",
        "_thermostat_hvac_mode",
        "_is_within_thermostat_hysteresis",
        "_is_tolerated_comfort_deviation",
        "_is_expected_control_deviation",  # Issue #1678
        "_is_loop_tolerated_deviation",
        "_remote_loop_view",
        "_is_wake_step_recovery",
    ):
        setattr(coord, _name, types.MethodType(getattr(ClimateAdvisorCoordinator, _name), coord))
    # Real methods under test for this class — the whole point is to exercise the
    # sleep-window-aware resolution, not stub around it.
    coord.readings = ReadingsLive(coord)
    # The comfort band itself is not what this class is testing (Issue #481 already
    # covers sleep-aware band resolution) — hold it static so only the indoor-reading
    # side varies between assertions.
    coord._resolve_active_comfort_band = lambda: (
        coord.config.get("comfort_heat"),
        coord.config.get("comfort_cool"),
    )
    return coord


def _make_ha_state(state_value: str) -> SimpleNamespace:
    return SimpleNamespace(state=state_value, attributes={})


class TestSleepWakeBoundaryFreshness:
    """Regression tests for Issue #918: detect_incidents() previously read
    indoor temp from self.data["indoor_temp"] (cached, up to 30 min stale — refreshed only
    once per the coordinator's 30-minute update_interval) while _resolve_active_comfort_band()
    resolved the sleep/wake-aware comfort band FRESH on every call. Right at the sleep_time/
    wake_time boundary this compared a stale, wrong-sensor indoor reading against an
    already-updated comfort band, producing false comfort_undertemp/comfort_violation
    incidents. Confirmed against real production telemetry: a comfort_undertemp incident
    fired 11 minutes after wake_time using a stale bedroom-sensor reading (65F) while the
    real primary sensor already read 68F.
    """

    def test_wake_boundary_uses_fresh_indoor_not_stale_cached_sleep_value(self) -> None:
        """11 minutes after wake_time, self.data["indoor_temp"] still holds the stale
        bedroom-sensor value cached at the last 30-min refresh (while still asleep).
        readings.indoor_temp() must read the live primary sensor instead, which is already
        back above the daytime floor — no false incident should fire.
        """
        coord = _make_boundary_coordinator_stub()

        def _states_get(entity_id):
            if entity_id == "sensor.primary_indoor":
                return _make_ha_state("68.0")
            if entity_id == "sensor.bedroom_indoor":
                return _make_ha_state("65.0")
            return None

        coord.hass.states.get.side_effect = _states_get
        # Stale value left over from the last 30-min refresh cycle (while still in the
        # sleep window) — must NOT be read by the fixed code.
        coord.data = {"indoor_temp": 65.0, "outdoor_temp": 60.0, "hvac_mode": "heat"}

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
            patch("custom_components.climate_advisor.readings_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = datetime(2026, 1, 1, 6, 41)  # 11 min after wake_time
            coord.watch.detect_incidents()

        undertemp_events = [
            e
            for e in coord._event_log
            if e.get("type") == "incident_detected" and e.get("incident_class") == "comfort_undertemp"
        ]
        assert undertemp_events == [], (
            f"false comfort_undertemp using stale sleep-sensor value; got: {undertemp_events}"
        )
        coord.hass.states.get.assert_any_call("sensor.primary_indoor")

    def test_sleep_boundary_uses_fresh_indoor_not_stale_cached_daytime_value(self) -> None:
        """Inverse case: 11 minutes after sleep_time, self.data["indoor_temp"] still holds
        the stale, warm daytime-sensor value cached at the last 30-min refresh. The bedroom
        sensor already reads below the comfort floor — readings.indoor_temp() must pick that up
        immediately, not lag up to 30 minutes behind the sleep-window switch.
        """
        coord = _make_boundary_coordinator_stub()

        def _states_get(entity_id):
            if entity_id == "sensor.primary_indoor":
                return _make_ha_state("72.0")
            if entity_id == "sensor.bedroom_indoor":
                return _make_ha_state("66.0")
            return None

        coord.hass.states.get.side_effect = _states_get
        # Stale warm value left over from the last 30-min refresh cycle (while still in
        # the daytime window) — must NOT be what the emitted incident reports.
        coord.data = {"indoor_temp": 72.0, "outdoor_temp": 58.0, "hvac_mode": "off"}

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
            patch("custom_components.climate_advisor.readings_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = datetime(2026, 1, 1, 20, 41)  # 11 min after sleep_time
            coord.watch.detect_incidents()

        undertemp_events = [
            e
            for e in coord._event_log
            if e.get("type") == "incident_detected" and e.get("incident_class") == "comfort_undertemp"
        ]
        assert len(undertemp_events) == 1, f"expected a fresh comfort_undertemp incident; got: {undertemp_events}"
        assert undertemp_events[0]["indoor_f"] == 66.0, (
            "incident must report the fresh bedroom-sensor reading, not the stale cached daytime value"
        )
        coord.hass.states.get.assert_any_call("sensor.bedroom_indoor")


# ---------------------------------------------------------------------------
# TestIsNatVentToleratedDeviation — direct unit tests of the shared gate helper
# ---------------------------------------------------------------------------


class TestIsNatVentToleratedDeviation:
    """Direct unit tests of coordinator._is_nat_vent_tolerated_deviation(), the shared
    gate helper used by BOTH detect_incidents() (tested above) AND the
    comfort_violations_minutes accumulation in _async_update_data() (coordinator.py
    ~L1667-1682). Testing the shared helper directly (rather than only through each
    consumer) confirms both consumers see identical tolerance semantics, per the
    project's "extract N independent decision sites into one choke point" pattern.
    """

    def test_false_when_nat_vent_not_active(self) -> None:
        """Nat-vent inactive -> never tolerated, regardless of how close to the band edge."""
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = False
        assert coord._is_nat_vent_tolerated_deviation(75.5, 70.0, 75.0) is False

    def test_false_when_automation_engine_missing(self) -> None:
        """No automation_engine reference -> never tolerated (defensive default)."""
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine = None
        assert coord._is_nat_vent_tolerated_deviation(75.5, 70.0, 75.0) is False

    def test_true_within_hysteresis_above_ceiling(self) -> None:
        """Nat-vent active, indoor within hysteresis band above comfort_cool -> tolerated."""
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        # Default hysteresis 1.0F: comfort_cool(75) + 1.0 = 76 is the tolerated ceiling.
        assert coord._is_nat_vent_tolerated_deviation(75.9, 70.0, 75.0) is True

    def test_false_beyond_hysteresis_above_ceiling(self) -> None:
        """Nat-vent active but indoor beyond the hysteresis tolerance -> not tolerated."""
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        assert coord._is_nat_vent_tolerated_deviation(76.5, 70.0, 75.0) is False

    def test_true_within_hysteresis_below_floor(self) -> None:
        """Nat-vent active, indoor within hysteresis band below comfort_heat -> tolerated."""
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        # comfort_heat(70) - 1.0 = 69 is the tolerated floor.
        assert coord._is_nat_vent_tolerated_deviation(69.1, 70.0, 75.0) is True

    def test_false_beyond_hysteresis_below_floor(self) -> None:
        """Nat-vent active but indoor beyond the hysteresis tolerance below the floor -> not tolerated."""
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        assert coord._is_nat_vent_tolerated_deviation(68.5, 70.0, 75.0) is False

    def test_true_within_the_comfort_band_itself(self) -> None:
        """Indoor comfortably within [comfort_heat, comfort_cool] -> trivially tolerated."""
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        assert coord._is_nat_vent_tolerated_deviation(72.0, 70.0, 75.0) is True


# ---------------------------------------------------------------------------
# TestComfortViolationsMinutesNatVentGate — comfort_violations_minutes accumulation
# ---------------------------------------------------------------------------


class TestComfortViolationsMinutesNatVentGate:
    """Issue #411 blast-radius finding: comfort_violations_minutes (coordinator.py
    ~L1667-1682) is a PERSISTED, aggregated metric feeding comfort_score in learning.py —
    a higher-impact instance of the same nat-vent-blind-spot bug as the incident detector
    above. It must use the SAME _is_nat_vent_tolerated_deviation() gate, not a separate
    copy, so an in-tolerance nat-vent cycling dip does not silently degrade a user's
    reported comfort compliance over time (CLAUDE.md "Goal-Oriented Comfort Model",
    Issue #74: violations should only count when the system had control and failed).

    These tests exercise the accumulation logic directly (mirroring the exact
    conditional in coordinator.py) rather than driving the full _async_update_data()
    coroutine, which requires extensive unrelated setup (weather entity, forecast
    object, briefing state) — the accumulation guard itself is what's under test, and
    it calls the same bound _is_nat_vent_tolerated_deviation() verified above.
    """

    def _accumulate(
        self,
        coord,
        indoor_temp: float,
        comfort_low: float,
        comfort_high: float,
        elapsed_minutes: float,
        today_record,
    ) -> None:
        """Mirrors the exact conditional at coordinator.py ~L1677-1682."""
        if (indoor_temp < comfort_low or indoor_temp > comfort_high) and not coord._is_nat_vent_tolerated_deviation(
            indoor_temp, comfort_low, comfort_high
        ):
            today_record.comfort_violations_minutes += elapsed_minutes

    def test_no_accumulation_when_nat_vent_active_and_in_tolerance(self) -> None:
        """In-tolerance deviation while nat-vent active -> comfort_violations_minutes
        must NOT accumulate.
        """
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        today_record = SimpleNamespace(comfort_violations_minutes=0.0)

        self._accumulate(
            coord,
            indoor_temp=75.6,
            comfort_low=70.0,
            comfort_high=75.0,
            elapsed_minutes=30.0,
            today_record=today_record,
        )

        assert today_record.comfort_violations_minutes == 0.0, (
            "in-tolerance nat-vent cycling deviation must not accumulate comfort_violations_minutes"
        )

    def test_accumulates_when_nat_vent_active_but_beyond_tolerance(self) -> None:
        """A genuine, sustained violation during nat-vent still accumulates minutes —
        the gate only suppresses in-tolerance cycling, not real comfort failures.
        """
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = True
        today_record = SimpleNamespace(comfort_violations_minutes=0.0)

        self._accumulate(
            coord,
            indoor_temp=80.0,
            comfort_low=70.0,
            comfort_high=75.0,
            elapsed_minutes=30.0,
            today_record=today_record,
        )

        assert today_record.comfort_violations_minutes == 30.0, (
            "a genuine sustained violation during nat-vent must still accumulate comfort_violations_minutes"
        )

    def test_accumulates_unchanged_when_nat_vent_not_active(self) -> None:
        """Regression guard: with nat-vent NOT active, behavior is unchanged from
        before the fix — any deviation outside the comfort band accumulates minutes.
        """
        coord = _make_coordinator_stub({"comfort_cool": 75, "comfort_heat": 70})
        coord.automation_engine._natural_vent_active = False
        today_record = SimpleNamespace(comfort_violations_minutes=0.0)

        self._accumulate(
            coord,
            indoor_temp=75.6,
            comfort_low=70.0,
            comfort_high=75.0,
            elapsed_minutes=30.0,
            today_record=today_record,
        )

        assert today_record.comfort_violations_minutes == 30.0, (
            "without nat-vent active, even a small deviation must accumulate as before the fix"
        )


# ---------------------------------------------------------------------------
# TestRapidOverrideAfterAutomation
# ---------------------------------------------------------------------------


class TestRapidOverrideAfterAutomation:
    def test_rapid_override_detection(self) -> None:
        """override_detected within 60s after classification_applied → rapid_override_after_automation."""
        coord = _make_coordinator_stub()
        coord.data = {}

        now = datetime.now(UTC)
        auto_ts = (now - timedelta(seconds=35)).isoformat()
        override_ts = (now - timedelta(seconds=5)).isoformat()

        # Seed event log with classification_applied, then override_detected 30s later
        coord._event_log.append({"time": auto_ts, "type": "classification_applied"})
        coord._event_log.append({"time": override_ts, "type": "override_detected"})

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = now
            coord.watch.detect_incidents()

        rapid_events = [
            e
            for e in coord._event_log
            if e.get("type") == "incident_detected" and e.get("incident_class") == "rapid_override_after_automation"
        ]
        assert len(rapid_events) >= 1, "expected rapid_override_after_automation incident"
        assert rapid_events[0].get("gap_seconds") == 30

    def test_no_rapid_override_when_gap_exceeds_60s(self) -> None:
        """override_detected more than 60s after automation event → no rapid_override incident."""
        coord = _make_coordinator_stub()
        coord.data = {}

        now = datetime.now(UTC)
        auto_ts = (now - timedelta(seconds=120)).isoformat()
        override_ts = (now - timedelta(seconds=10)).isoformat()

        coord._event_log.append({"time": auto_ts, "type": "classification_applied"})
        coord._event_log.append({"time": override_ts, "type": "override_detected"})

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = now
            coord.watch.detect_incidents()

        rapid_events = [
            e
            for e in coord._event_log
            if e.get("type") == "incident_detected" and e.get("incident_class") == "rapid_override_after_automation"
        ]
        assert len(rapid_events) == 0, "no rapid_override incident expected for 110s gap"


# ---------------------------------------------------------------------------
# TestSimulateNewFeatures  — runs simulate.py on scenario JSON files
# ---------------------------------------------------------------------------


def _make_scenario(
    tmp_path: Path,
    name: str,
    events: list,
    assertions: list,
    config: dict | None = None,
    **extra,
) -> Path:
    import json

    scenario: dict = {
        "name": name,
        "description": f"Test: {name}",
        "source": "test",
        "config": config or {"comfort_heat": 70, "comfort_cool": 74},
        "events": events,
        "assertions": assertions,
        **extra,
    }
    p = tmp_path / f"{name}.json"
    p.write_text(json.dumps(scenario))
    return p


class TestSimulateNewFeatures:
    def test_track_integration_assertion_is_skipped(self, tmp_path: Path) -> None:
        """Assertion with track='integration' is skipped (not failed), even with unknown expect value."""
        events = [
            {
                "time": "2026-05-20T08:00:00",
                "type": "classification",
                "day_type": "warm",
                "hvac_mode": "off",
            }
        ]
        assertions = [
            {
                "at": "2026-05-20T08:00:00",
                "expect": "some_production_only_outcome",
                "track": "integration",
                "reason": "Requires production HA listener — not simulated",
            }
        ]
        p = _make_scenario(tmp_path, "track_integration_skip", events, assertions)
        result = run_scenario(p)

        assert len(result["assertions"]) == 1
        assert result["assertions"][0].get("skipped") is True, "integration-track assertion should be marked skipped"
        # Skipped assertions must not cause a FAIL
        assert result["passed"] is not False, "skipped integration assertion must not cause overall FAIL"

    def test_override_cleared_passes_after_bug_220_fix(self, tmp_path: Path) -> None:
        """away_occupancy_override_cleared scenario: override_cleared assertion PASSES after fix.

        Fix #220: _handle_occupancy_away() now calls clear_manual_override(), and
        _handle_occupancy_away() in simulate.py clears manual_override_active.
        The scenario documents that occupancy-away transitions must clear overrides.
        """
        # Issue #243: this scenario was de-duplicated — the canonical copy lives in golden/ (the
        # pending/ duplicate was removed). Point at the golden copy.
        bspec_path = (
            Path(__file__).parent.parent / "tools" / "simulations" / "golden" / "away_occupancy_override_cleared.json"
        )
        assert bspec_path.exists(), f"Expected BSpec not found: {bspec_path}"

        result = run_scenario(bspec_path, state="golden")

        assert result["passed"] is True, (
            f"away_occupancy_override_cleared should PASS after bug #220 is fixed. Assertions: {result['assertions']}"
        )


# ---------------------------------------------------------------------------
# Issue #1049 (change 8): comfort incidents say what the thermostat was doing
# ---------------------------------------------------------------------------


class TestComfortIncidentThermostatContext:
    """Occupant: "house too cold" alert used to state only temperatures; it now also says the
    thermostat was Off and what Climate Advisor last tried (the reported #1048 household)."""

    def _engine(self, coord, *, mode="heat", setpoint=72.0, result=None):
        ae = coord.automation_engine
        ae.climate_entity = "climate.test"
        ae._last_commanded_hvac_mode = mode
        ae._pending_setpoint_single = setpoint
        ae._hvac_write_record = SimpleNamespace(result=result)
        return ae

    def test_undertemp_incident_carries_thermostat_context(self) -> None:
        from custom_components.climate_advisor.automation import HvacCommandResult

        coord = _make_coordinator_stub({"comfort_heat": 70})
        coord.readings.indoor_temp.return_value = 66.0
        coord.data = {"outdoor_temp": 40.0, "hvac_mode": "off"}
        self._engine(coord, result=HvacCommandResult.EXECUTED)
        coord.hass.states.get.return_value = SimpleNamespace(state="off", attributes={"hvac_action": "off"})

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = datetime.now(UTC)
            coord.watch.detect_incidents()

        inc = [e for e in coord._event_log if e.get("incident_class") == "comfort_undertemp"]
        assert len(inc) == 1
        assert inc[0]["thermostat_mode"] == "off"
        assert inc[0]["thermostat_action"] == "off"
        assert inc[0]["last_commanded_mode"] == "heat"
        assert inc[0]["last_commanded_setpoint_f"] == 72.0  # internal degrees F
        assert inc[0]["last_command_result"] == "sent"

    def test_overtemp_incident_carries_thermostat_context(self) -> None:
        coord = _make_coordinator_stub({"comfort_cool": 75})
        coord.readings.indoor_temp.return_value = 78.0
        coord.data = {"outdoor_temp": 90.0, "hvac_mode": "off"}
        self._engine(coord, mode="cool", setpoint=74.0, result=None)
        coord.hass.states.get.return_value = SimpleNamespace(state="heat", attributes={})

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = datetime.now(UTC)
            coord.watch.detect_incidents()

        inc = [e for e in coord._event_log if e.get("incident_class") == "comfort_violation"]
        assert len(inc) == 1
        assert inc[0]["thermostat_mode"] == "heat"
        assert inc[0]["last_commanded_mode"] == "cool"
        assert inc[0]["last_command_result"] == "not_sent"

    def test_no_command_ever_sent_omits_last_command(self) -> None:
        coord = _make_coordinator_stub({"comfort_heat": 70})
        coord.readings.indoor_temp.return_value = 66.0
        coord.hass.states.get.return_value = SimpleNamespace(state="off", attributes={})
        coord.automation_engine.climate_entity = "climate.test"
        coord.automation_engine._last_commanded_hvac_mode = None

        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.watch_live.dt_util", mock_dt),
        ):
            mock_dt.now.return_value = datetime.now(UTC)
            coord.watch.detect_incidents()

        inc = [e for e in coord._event_log if e.get("incident_class") == "comfort_undertemp"]
        assert inc and "last_commanded_mode" not in inc[0]
        assert inc[0]["thermostat_mode"] == "off"
