"""Data coordinator for Climate Advisor.

The coordinator is the central brain. It runs on a schedule, pulls forecast
data, classifies the day, triggers automations, sends briefings, and feeds
data to the learning engine.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import threading
from collections.abc import Callable, Coroutine, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from functools import cached_property
from pathlib import Path
from time import monotonic as _monotonic
from typing import TYPE_CHECKING, Any, ClassVar, cast

if TYPE_CHECKING:
    from .ai_client import AIClient
    from .ai_skills import AISkillRegistry

from homeassistant.const import EVENT_CALL_SERVICE, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import emitter_limiter as el
from . import (
    i18n,
    linked_group_live,  # Issue #1986
    linked_zones,  # Issue #1986
    log_capture,
    process_offload,
    self_measure,
)
from .ai_settings_sync import is_ai_configured
from .arrival_window_live import ArrivalWindowLive
from .automation import AutomationEngine, AutomationEngineCallbacks
from .awake_schedule_live import STATE_KEY as AWAKE_STATE_KEY
from .awake_schedule_live import AwakeScheduleLive
from .away_off_live import AwayOffLive
from .blower_balance_live import BlowerBalanceLive
from .blower_learning import STATE_KEY as BLOWER_BALANCE_STATE_KEY
from .blower_learning import WouldHelp
from .briefing_live import BriefingLive
from .chart_live import ChartLive
from .classifier import DayClassification, ForecastSnapshot, classify_day
from .comfort_period_runtime import ComfortPeriodWatch
from .comfort_score_live import ComfortScoreLive
from .comfort_stall_live import ComfortStallLive
from .const import (
    AI_SHARED_DATA_KEY,
    ATTR_FAN_STATUS,
    ATTR_HVAC_FAN_STATUS,
    ATTR_OUTDOOR_TEMP,
    CONF_AI_ENABLED,
    CONF_FAN_MODE,
    CONF_LINKED_HOUSE_HEATING,
    CONF_OUTDOOR_AIR_BLOCK_ENTITY,
    CONF_SENSOR_POLARITY_INVERTED,
    CONF_THRESHOLD_COOL,
    CONF_THRESHOLD_HOT,
    CONF_THRESHOLD_MILD,
    CONF_THRESHOLD_WARM,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_THRESHOLD_COOL,
    DEFAULT_THRESHOLD_HOT,
    DEFAULT_THRESHOLD_MILD,
    DEFAULT_THRESHOLD_WARM,
    DOMAIN,
    EVENT_LOG_CAP,
    EVENT_LOG_MAX_AGE_HOURS,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    INVESTIGATION_REPORT_HISTORY_CAP,
    INVESTIGATION_REPORTS_FILE,
    OCCUPANCY_HOME,
    REMOTE_OFFSET_CHECK_INTERVAL_S,
    TEMP_SOURCE_CLIMATE_FALLBACK,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
    TEMP_SOURCE_WEATHER_SERVICE,
    THERMOSTAT_SOURCE_SECOND,
    VERSION,
)
from .current_hold import tou_bank_band
from .cycle_recording_live import CycleRecordingLive
from .day_record_live import DayRecordLive
from .debug_live import DebugLive
from .early_start_live import EarlyStartLive
from .emitter_live import EmitterLive
from .engine_inputs import (
    CoordinatorEngineInputs,
    EngineFacts,
    build_engine_facts,
    decide,
    decide_sync,
)
from .equipment_live import EquipmentLive
from .fan_live import FanLive
from .fan_mode_resolver import fan_control_enabled
from .fan_remote_live import FanRemoteLive
from .feature_watch_live import FeatureWatchLive
from .fireplace_live import FireplaceLive
from .heat_sources_live import HeatSourcesLive
from .history_fits_live import HistoryFitsLive
from .humidity_facts import (
    SIGNAL_INDOOR,
    SIGNAL_OUTDOOR,
    humid_overcool_enabled,
)
from .hvac_action import (
    is_blower_only,
    is_hvac_compressor_active,
    is_session_running,
)
from .indoor_temp import (
    main_sensor_remote,
    sleep_sensor_counts,
)
from .learning import (
    SHUTDOWN_KIND_HA_STOP,
    SHUTDOWN_KIND_UNLOAD,
    LearningEngine,
)
from .learning_exclusion import STATE_KEY as THERMAL_LEARNING_STATE_KEY
from .learning_pause_live import LearningPauseLive
from .linked_group import normalize_house, normalize_order
from .linked_group_live import LinkedGroupRunner
from .linked_zones import LINKED_CHOICE_KEYS
from .manual_changes_live import ManualChangesLive
from .observations_live import ObservationsLive
from .occupancy_live import OccupancyLive
from .openings_live import OpeningsLive
from .outdoor_air_live import OutdoorAirLive
from .peak_arrival import PeakArrival
from .pre_cool_live import PreCoolLive
from .predictions_live import PredictionsLive
from .readings_live import ReadingsLive
from .recalibration_live import RecalibrationLive
from .record_text import split_msg_fields
from .room_steering import uses_room_steering
from .room_targets import ComfortTally, restored_tally, room_comfort_from_state, room_comfort_to_state
from .room_tracker import RoomDemandTracker
from .rooms import stored_rooms
from .runtime_today import RuntimeToday
from .schedule_times import (
    CONF_SLEEP_TIME,
    CONF_WAKE_TIME,
    DEFAULT_SCHEDULE_TIMES,
    HELD_KEY,
    RELEASED_BY,
    _in_sleep_window,
    _parse_time,
    apply_schedule_time,
    held_to_state,
    holds_until,
    normalize_schedule_time,
    restore_held,
    schedule_time,
    time_for_next_event,
)
from .sensor_health_live import SensorHealthLive
from .shutdown_guard import _latched, _noop_cancel, _refuse_if_shut_down
from .signals_live import SignalsLive
from .source_learning_live import SourceLearningLive
from .state import StatePersistence
from .status_live import StatusLive
from .storage_paths import resolve_entry_scoped_path, split_shared_list_file
from .sunlight_forecast_live import SunlightForecastLive
from .swing_live import SwingLive
from .target_band_live import TargetBandLive
from .temperature import (
    outdoor_direction_ok_for_thermostat,
    read_state_temp_f,
)
from .temperature_settings import changes as temperature_setting_changes
from .temperature_settings import setting_f as temperature_setting_f
from .thermostat_profile_live import ThermostatProfileLive
from .time_of_use_live import TimeOfUseLive
from .time_utils import instant_after
from .timeline_live import TimelineLive
from .v4_live import V4Live
from .watch_live import WatchLive
from .weather_live import WeatherLive
from .whf_safety_live import WhfSafetyLive, after_thermostat_event, check_after_event
from .window_advice_live import WindowAdviceLive
from .zone_part import PartSlot, async_start_parts, load_parts, save_parts, stop_parts, update_parts, zone_parts

_LOGGER = logging.getLogger(__name__)


# Issue #1415: the one-time split of the old shared investigation-reports file runs in executor threads; two zones
# starting at once must not split it twice (each would copy, one would remove it under the other).
_INVESTIGATION_MIGRATION_LOCK = threading.Lock()


def _instance_tag(coordinator: Any) -> str:
    """Entry id plus object id, so two instances of one zone are told apart in logs (#1102)."""
    return f"{getattr(coordinator, '_entry_id', '') or '?'}#{id(coordinator):x}"


def _coordinator_label(coordinator: Any) -> str:
    """Who-label for shutdown_guard._refuse_if_shut_down's WARNING (Issue #1102)."""
    return f"Climate Advisor coordinator {_instance_tag(coordinator)}"


def _f_text(value: float | None) -> str:
    """A temperature setting for a log line (Issue #1915): ``blank`` for an unset vacation temperature."""
    return "blank" if value is None else f"{value:g}"


_READ_HUMID = object()  # ``_outdoor_direction_ok``: read the humid-air verdict itself (no caller-read verdict)


def _prune_event_log(event_log: list[dict], now: datetime) -> list[dict]:
    """Evict entries older than EVENT_LOG_MAX_AGE_HOURS, then enforce EVENT_LOG_CAP
    as a memory-safety backstop (Issue #432).

    Single source of truth for both live emit (_emit_event) and restore-from-disk
    (async_restore_state) so the two paths can never disagree on retention.
    """
    cutoff = (now - timedelta(hours=EVENT_LOG_MAX_AGE_HOURS)).isoformat()
    pruned = [e for e in event_log if e.get("time", "") >= cutoff]
    if len(pruned) > EVENT_LOG_CAP:
        pruned = pruned[-EVENT_LOG_CAP:]
    return pruned


# Issue #757 Phase 6 Step 4: _DOOR_WINDOW_NAT_VENT_EXIT_EVENT_TYPES (Issue #647) and
# _DOOR_WINDOW_NAT_VENT_REACTIVATED_EVENT_TYPES (Issue #668) were removed here — both
# fed only the now-deleted door/window shadow-comparison axes via
# _evaluate_door_window_fsm()/_evaluate_door_window_fsm_nat_vent_exit(), which had zero
# other consumers.


@dataclass(frozen=True)
class _ThermostatNow:
    """What the thermostat showed in this planning cycle, read once and reused by the later steps."""

    run_entity: str | None  # the source that runs (Issue #1546); mode and target come from the one in use
    run_state: Any
    hvac_action: str
    hvac_mode: str
    target_temp: Any  # as the thermostat reports it, like the low and high below
    target_temp_f: float | None
    target_temp_low: Any
    target_temp_high: Any


def _call_later(obj: Any, delay: float, fn: Any) -> Callable[[], None]:
    """``async_call_later`` unless the coordinator is latched (Issue #1580; mirror of shutdown_guard._call_later)."""
    if _latched(obj):
        _LOGGER.debug("Timer not armed after shutdown: %s (Issue #1580)", getattr(fn, "__name__", "callback"))
        return _noop_cancel
    return async_call_later(obj.hass, delay, fn)


def _track_point_in_time(obj: Any, fn: Any, when: Any) -> Callable[[], None]:
    """``async_track_point_in_time`` unless the coordinator is latched (Issue #1580)."""
    if _latched(obj):
        _LOGGER.debug("Timer not armed after shutdown: %s (Issue #1580)", getattr(fn, "__name__", "callback"))
        return _noop_cancel
    return async_track_point_in_time(obj.hass, fn, when)


async def switch_automation(coordinator: Any, enabled: bool) -> None:
    """The automation switch's one entry (switch entity, dashboard toggle, sim harness):
    ``async_set_automation_enabled``, which first puts the plain target back when a setpoint adjustment is on the
    thermostat (Issue #1694)."""
    await coordinator.async_set_automation_enabled(enabled)


def _overcool_after_thermostat_event(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run the humid-overcool check once the thermostat listener has finished, when ``hvac_action`` changed (#1694).

    After the listener (it has many early returns), so an occupant change in the same event is already recorded and
    closes the overcool gate first. Only with the option on (no extra await otherwise); never on the #1603 re-check.
    """

    @functools.wraps(fn)
    async def wrapped(self: Any, event: Any, **kwargs: Any) -> Any:
        try:
            return await fn(self, event, **kwargs)
        finally:
            if not kwargs.get("recheck"):
                try:
                    data = getattr(event, "data", None) or {}
                    old, new = data.get("old_state"), data.get("new_state")
                    if (
                        old is not None
                        and new is not None
                        and old.attributes.get("hvac_action") != new.attributes.get("hvac_action")
                        and humid_overcool_enabled(getattr(self, "config", None))
                    ):
                        tick = getattr(self, "_async_overcool_tick", None)
                        if callable(tick):
                            await tick()
                except Exception:  # a humid-overcool check must never break the listener it follows
                    _LOGGER.debug("humid overcool post-listener check failed", exc_info=True)

    return wrapped


@contextlib.contextmanager
def _restored_part(name: str) -> Iterator[None]:
    """One part of the saved state: when it cannot be read it is dropped and logged, and the zone loads the rest."""
    try:
        yield
    except Exception:  # noqa: BLE001 - a damaged file never stops a zone from loading
        _LOGGER.warning("Saved state: the %s cannot be read and is dropped", name, exc_info=True)


class ClimateAdvisorCoordinator(DataUpdateCoordinator):
    """Coordinate all Climate Advisor activities."""

    # The zone's features, each owning its rules, state and timers (docs/zone-parts-spec.md). They are restored,
    # started, updated, saved and stopped in this order. The thermostats come first: the wait for one that is out at
    # start is armed before anything else can send a command (Issue #1983). "Start early" comes before the arrival
    # window, which plans around it. Both plan around the high-cost periods, which the cycle resolves before any part is
    # updated (``tou.resolve``).
    ZONE_PARTS: ClassVar[tuple[str, ...]] = (
        "readings",
        "sources",
        "source_learning",
        "away_off",
        "tou",
        "early",
        "arrival",
        "fireplace",
        "cycles",
        "v4",
        "emitter",
        "predictions",
        "recalibration",
        "learning_pause",
        "thermostat",
        "sensor_health",
        "history_fits",
        "observations",
        "watch",
        "comfort_score",
        "comfort_stall",
        "swing",
        "window_advice",
        "weather",
        "sun",
        "timeline",
        "briefing",
        "fan",
        "fan_remote",
        "whf_safety",
        "outdoor_air",
        "day_record",
        "target_band",
        "equipment",
        "signals",
        "debug",
        "status",
        "chart",
        "occupancy",
        "openings",
        "pre_cool",
        "manual_changes",
        "feature_watch",
    )
    readings = PartSlot(ReadingsLive)  # Issues #895 / #1032 / #1690: what the sensors and the thermostat read now
    sources = PartSlot(HeatSourcesLive)  # Issues #1546 / #1983: two thermostats, and the backup takeover
    source_learning = PartSlot(SourceLearningLive)  # Issue #1546 (part 2): each source learned on its own
    away_off = PartSlot(AwayOffLive)  # Issue #1985: a thermostat that is off while nobody is home
    tou = PartSlot(TimeOfUseLive)  # Issue #786: high-cost periods
    early = PartSlot(EarlyStartLive)  # Issues #2004 / #2008: "Start early"
    arrival = PartSlot(ArrivalWindowLive)  # Issue #1981
    fireplace = PartSlot(FireplaceLive)  # Issue #1545
    cycles = PartSlot(CycleRecordingLive)  # Issues #1512 / #1516: heating and cooling runs, and the rates from them
    v4 = PartSlot(V4Live)  # Issue #1230: the Standard model: its files, nightly fit and forecasts
    emitter = PartSlot(EmitterLive)  # Issues #1775 / #1956: radiators and underfloor heating
    predictions = PartSlot(PredictionsLive)  # Issues #137 / #1230: the predicted temperatures and their model
    recalibration = PartSlot(RecalibrationLive)  # Issue #1676: the thermostat reads falsely high after a shutdown
    learning_pause = PartSlot(LearningPauseLive)  # Issue #1545: may Climate Advisor learn now, and the switch for it
    thermostat = PartSlot(ThermostatProfileLive)  # Issues #1566-#1569: what this thermostat was seen to do
    sensor_health = PartSlot(SensorHealthLive)  # Issues #805 / #1033: failures, source changes, missing entities
    history_fits = PartSlot(HistoryFitsLive)  # Issues #137 / #147 / #587: learning from the chart's history
    observations = PartSlot(ObservationsLive)  # Issues #114 / #121 / #587: learning from what happens now
    watch = PartSlot(WatchLive)  # Issues #749 / #1128: household promises, hard invariants and incidents
    comfort_score = PartSlot(ComfortScoreLive)  # Issues #1107 / #1258: minutes out of range, and what is no failure
    comfort_stall = PartSlot(ComfortStallLive)  # Issue #1048: off target for hours with nothing running
    swing = PartSlot(SwingLive)  # Issues #1234 / #1233: the thermostat's swing and the overshoot after a run
    window_advice = PartSlot(WindowAdviceLive)  # Issues #817 / #1692 / #1876: when to open and close the windows
    weather = PartSlot(WeatherLive)  # Issues #1337 / #1860: the daily and hourly forecast, kept through an outage
    sun = PartSlot(SunlightForecastLive)  # Issue #2134: the sunlight source, and what the dashboard says about the sun
    timeline = PartSlot(TimelineLive)  # Issue #1230: the plan of the day, and tonight's bedroom strategy
    briefing = PartSlot(BriefingLive)  # Issue #817: the daily briefing: when it is written, sent and written again
    fan = PartSlot(FanLive)  # Issues #37 / #359 / #361: the fan's changes (ours or theirs), its owner and its Status
    fan_remote = PartSlot(FanRemoteLive)  # Issues #486 / #519: the whole-house fan's wall remote
    whf_safety = PartSlot(WhfSafetyLive)  # Issue #1144: the whole-house fan never in a sealed house or beside the AC
    outdoor_air = PartSlot(OutdoorAirLive)  # Issues #1691 / #1867 / #1914: whether outdoor air may come in
    day_record = PartSlot(DayRecordLive)  # Issues #464 / #912: the day's record, and the runs whose minutes it counts
    target_band = PartSlot(TargetBandLive)  # Issues #514 / #998 / #1404: what the house is held to, now and ahead
    equipment = PartSlot(EquipmentLive)  # Issues #1544 / #1699: which of heating and cooling the zone serves
    signals = PartSlot(SignalsLive)  # Issues #1749 / #1914 / #1940: what is recommended to the home's own automations
    debug = PartSlot(DebugLive)  # the Debug tab and the diagnostics download
    status = PartSlot(StatusLive)  # Issues #321 / #527: Status, "For you" and the next step, in words
    chart = PartSlot(ChartLive)  # the Status chart: its history rows and what the dashboard draws
    occupancy = PartSlot(OccupancyLive)  # who is home, and the delay after everyone left
    openings = PartSlot(OpeningsLive)  # doors and windows: what they read, the delay after opening, what follows
    pre_cool = PartSlot(PreCoolLive)  # Issue #258: the overnight pre-cool: its start, its timer, its status
    feature_watch = PartSlot(FeatureWatchLive)  # Issue #2179: when a feature starts and stops acting, for the record
    manual_changes = PartSlot(ManualChangesLive)  # Issues #1216 / #1603: whose change at the thermostat it was

    runtime_today: RuntimeToday | None = None  # Issue #2066: set by the sensor platform; class default as below
    awake: AwakeScheduleLive | None = None  # Issue #2008; class default for partially built coordinators in tests

    # Issue #1443: the coordinator is the single owner of the facts the engine's decisions read (it passes them in at
    # each decision call, see engine_facts and engine_inputs.decide; no engine copy). Class-level defaults so
    # object.__new__ stubs work.
    # Loop-computed once per cycle; read (never recomputed) by the executor-thread chart path.
    # Issue #1102: shut-down latch. Set once, first thing in async_shutdown(); a dead
    # instance (left reachable by a timer or listener after a reload) refuses to act.
    # Class-level default so coordinators built via object.__new__ in tests still work.
    _shut_down: bool = False
    # Issue #1183: set (never cleared) by _async_homeassistant_stop. A restart never unloads the
    # entry, so _shut_down never engages then; the same refusal check honours this flag instead.
    _ha_stopping: bool = False

    def __init__(self, hass: HomeAssistant, config: dict[str, Any], entry_id: str = "") -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=30),
        )
        self.config = config
        self._comfort_period_watch = ComfortPeriodWatch(self)  # Issue #2004
        # Issue #563 / #1102: config_entry is not passed explicitly, but HA's
        # DataUpdateCoordinator still sets it from the config_entries.current_entry
        # ContextVar during async_setup_entry(), and then registers async_shutdown with
        # config_entry.async_on_unload, so HA calls async_shutdown() a second time on
        # every unload (see async_shutdown()). Outside setup (tests, the simulation
        # harness) it is None. A plain entry_id is kept separately for the entry-scoped
        # files and log labels. Empty string when not supplied (e.g. the simulation
        # harness, which has no real ConfigEntry).
        self._entry_id: str = entry_id
        self._unsub_listeners: list[Any] = []
        # Issue #890: the wake-up / bedtime timers (re-armed when a time changes) and a change held for the next event.
        self._unsub_wake_timer: Any | None = None
        self._unsub_bed_timer: Any | None = None
        self._pending_schedule_times: dict[str, str] = {}
        self.awake = AwakeScheduleLive(self)  # Issue #2008
        self._parts = tuple(zone_parts(self))  # built now, on the event loop
        self._held_schedule_at: dict[str, str] = {}  # when each held change was held (saved with it, Issue #890)
        self._restored_held_schedule_times: Any = None  # the stored waiting changes, applied by async_setup
        # Restart-cause diagnostics (Issue #403): set True when a homeassistant.restart/stop
        # service call is observed before shutdown, so async_shutdown() can distinguish a
        # user-initiated restart from a crash.
        self._user_initiated_shutdown = False

        # Sub-components
        # Issue #796: entry_id threaded through so each zone's persistence,
        # chart log, and learning DB write to their own entry-scoped file
        # instead of colliding on a shared fixed filename — see storage_paths.py.
        self._state_persistence = StatePersistence(Path(hass.config.config_dir), entry_id=self._entry_id)
        # Issue #543: chart_log.load() does blocking file I/O — moved to
        # async_restore_state() where it can be awaited via the executor.
        self.chart.open_file(Path(hass.config.config_dir), self._entry_id)
        self.weather.open_files(Path(hass.config.config_dir), self._entry_id)
        self.predictions.open_files(Path(hass.config.config_dir), self._entry_id)
        self.v4.open_files(Path(hass.config.config_dir), self._entry_id)
        self.emitter.open_files(Path(hass.config.config_dir), self._entry_id)
        self.cycles.open_files(Path(hass.config.config_dir), self._entry_id)
        self.timeline.enable()
        # Issue #1730 phase 4: the install-wide self-measurement (executor job CPU, loop-lag probe, overloaded state)
        # every zone shares.
        self._perf = self_measure.for_hass(hass)
        self._perf_held = False
        self.learning = LearningEngine(
            Path(hass.config.config_dir),
            entry_id=self._entry_id,
            temp_unit=config.get("temp_unit", "fahrenheit"),
            # Issue #1695: the live option, so "Turn on Humid Overcool" is never suggested while it is on.
            humid_overcool_enabled=lambda: humid_overcool_enabled(getattr(self, "config", None)),
        )
        # Issue #757 Phase 6 Step 8: this used to construct two live AutomationEngine
        # instances (_engine_a/_engine_b) behind a runtime-switchable primary/shadow
        # routing (automation_engine/shadow_automation_engine properties, Issue #727/
        # #729) so a second, permanently-dry-run FSM engine could be compared against
        # production (Issue #613) while every subsystem migrated onto FSM dispatch.
        # That migration is complete (Phase 6 Steps 1-7 removed every per-subsystem
        # legacy branch), so both engines had become identical in behavior — this
        # collapses back to the single engine every other part of the codebase
        # (api.py, sensor.py, tests) already expects `coordinator.automation_engine`
        # to be. See #757 for the full migration history.
        self.automation_engine: AutomationEngine = AutomationEngine(
            hass=hass,
            climate_entity=config["climate_entity"],
            weather_entity=config["weather_entity"],
            door_window_sensors=config.get("door_window_sensors", []),
            notify_service=config["notify_service"],
            config=config,
            sensor_polarity_inverted=config.get(CONF_SENSOR_POLARITY_INVERTED, False),
            callbacks=self._build_production_automation_callbacks(),
            role="production",
            # Issue #1443: the engine's facts source. This coordinator passes its facts in at each decision call
            # (engine_inputs.decide); the source only builds a fresh snapshot (engine_facts) for an engine timer or a
            # read-only reader, and is the thermal-model accessor. The engine holds no copy.
            inputs=CoordinatorEngineInputs(self),
        )
        # Issue #1230 R6b: the engine reads the primary engine's thermal-model scalars through this live provider (it
        # never names an engine); None on a bare engine (headless tools) = its own ``_thermal_model``.
        self.automation_engine._control_model_provider = self.predictions.control_thermal_model
        self.automation_engine.set_bedtime_advice_provider(self.window_advice.bedtime_advice_holds_at)  # Issue #1876
        # Issue #1517: and the primary's house model (engine-neutral stepper) for the lead times; None on a v3 zone.
        self.automation_engine._control_stepper_provider = self.predictions.control_house_stepper
        # Issue #1956 (Radiant overshoot control, alpha): the emitter model's live coast, learned numbers and stops.
        self.automation_engine.radiator.set_emitter_alpha_hooks(
            el.EmitterAlphaHooks(
                coast=self.emitter.coast_now,
                k=self.emitter.overshoot_k,
                fraction=self.emitter.early_stop_fraction,
                stepper=self.emitter.stepper,
            )
        )
        # Issue #1556/#1566: and this zone's learned thermostat fan profile for every fan_mode read/write.
        self.automation_engine._fan_profile_provider = self.thermostat.fan_profile
        _LOGGER.debug(
            "Climate Advisor startup: temp_unit=%s, comfort_heat=%.1f, comfort_cool=%.1f",
            config.get("temp_unit", "fahrenheit"),
            config.get("comfort_heat", 0),
            config.get("comfort_cool", 0),
        )

        # Event log ring buffer (Issue #76) — timestamped automation events for debug download
        self._event_log: list[dict] = []

        # AI subsystem (only if AI is enabled; the AI Task entity carries its own credentials, Issue #1336). One
        # client and skill registry serve every zone (install-wide AI settings, Issue #1336): attached from
        # hass.data[AI_SHARED_DATA_KEY] in async_restore_state(), which sets self.ai_client.
        self.ai_client: AIClient | None = None
        # Issue #1353 (R3a PR 5): the zone's room tracker, set by the sensor platform while the zone is loaded; read by
        # the Rooms panel's endpoint for each room's current state. None for a zone with no rooms or while unloaded.
        self.room_tracker: RoomDemandTracker | None = None
        # Issue #1587: today's per-room comfort minutes read back from the state file; the tracker starts from them.
        self._restored_room_comfort: dict[str, ComfortTally] = {}
        self.ai_skills: AISkillRegistry | None = None
        self._investigation_report_history: list[dict] = []
        self._ai_client_config: dict[str, Any] | None = None
        if is_ai_configured(config):
            from .ai_skills import AISkillRegistry as _AISkillRegistry
            from .ai_skills_investigator import register_investigator_skill

            self._ai_client_config = config
            self.ai_skills = _AISkillRegistry()
            # Registers whenever AI is enabled (Issue #563) — the merged skill serves
            # both the always-available narration mode (formerly "activity_report",
            # ungated) and the on-demand investigation mode. CONF_AI_INVESTIGATOR_ENABLED
            # no longer gates registration; api.py's ClimateAdvisorInvestigateView still
            # checks it as a cost-control gate on the on-demand/focus-driven call path.
            register_investigator_skill(self.ai_skills)
            _LOGGER.debug("AI subsystem registered — client build deferred to async_restore_state()")
        else:
            _LOGGER.debug("AI subsystem disabled — enabled: %s", config.get(CONF_AI_ENABLED, False))

        # Startup safety — first update checks HVAC state before applying classification

        # State
        self._current_classification: DayClassification | None = None
        # Issue #817 Part 2: when self._current_classification was last (re)computed from a
        # real forecast fetch — lets _async_plan_day_for_briefing() reuse a same-cycle classification
        # instead of independently re-fetching/re-classifying, which was the source of two
        # back-to-back weather.get_forecasts calls returning different today_high within under
        # a second. Not set on state-restore (_async_restore_state) — a restored classification
        # is intentionally treated as not fresh, so the first briefing after a restart still
        # does a real fetch.
        self._classification_fetched_at: datetime | None = None
        # Issue #1128 (Step 3): the household promises see every command the engine sends.
        self.automation_engine._command_observer = self.watch.observe_command

        # Startup coalescing (Issue #321): suppress override detection for 5 min after restart
        self._startup_coalesce_active: bool = True
        self._startup_timer_fired: bool = False
        self._startup_coalesce_expiry: str | None = None

        # Startup retry state — gentle backoff when weather entity isn't ready
        self._startup_retries_remaining: int = 5
        self._startup_retry_delay: int = 30  # seconds; doubles each attempt
        # Issue #1329: a weather retry timer is scheduled and has not fired yet. Only that timer's refresh consumes a
        # retry; refreshes from door/window or other events in between leave the backoff alone.
        self._weather_retry_pending: bool = False

        # Temperature history for dashboard chart (cleared at end of day)
        self._outdoor_temp_history: list[tuple[str, float]] = []
        self._indoor_temp_history: list[tuple[str, float]] = []

        # Observe-only mode: when disabled, automation still runs but skips actions
        self._automation_enabled: bool = True

        self._last_outdoor_temp: float | None = None  # most recent outdoor reading for gate checks
        # Issue #1230 R1b: the thermostat's finer sensors and their 'finer' latch, shared with the engine.
        self.automation_engine.indoor_companion = self.readings.companion
        # Issue #1676: the thermostat's recalibration after a heating shutdown, shared with the engine the same way.
        self.automation_engine.indoor_recal = self.recalibration.watch
        # Issue #1826: the welcome-home text names the zone when two or more zones exist.
        self.automation_engine.welcome_zone_name = self._welcome_zone_name
        with contextlib.suppress(Exception):
            self.readings.companion_temp_sensors()  # resolve the candidates now so the first reading already knows them

        # GitHub issues cache — separate TTL for open vs closed issues
        self._github_open_cache: list[dict] | None = None
        self._github_open_cache_ts: float = 0.0
        self._github_closed_cache: list[dict] | None = None
        self._github_closed_cache_ts: float = 0.0

        # Occupancy state machine
        self._occupancy_mode: str = OCCUPANCY_HOME

        # Coordinator health observability (Issue #480): durable record of the most
        # recent _async_update_data() failure, persisted to survive HA restarts and
        # Docker log rotation — see async_restore_state()/_build_state_dict() below.
        # This is a side-channel record only; it does not replace HA's own
        # last_update_success/UpdateFailed handling, which still governs entity
        # availability.
        self.last_update_error: str | None = None
        self.last_update_error_time: str | None = None
        self.consecutive_failure_count: int = 0

    def _build_production_automation_callbacks(self) -> AutomationEngineCallbacks:
        """Build the callback bundle wired onto the real, acting AutomationEngine.

        Issue #604 (Block 5, subtask N2): extracted verbatim from the 9 post-hoc
        ``self.automation_engine._x_callback = ...`` assignments this coordinator used
        to make right after construction — same callables, same behavior, just built
        as a named bundle so construction is one step instead of nine. A future shadow
        engine (Block 5 subtask Q) MUST NOT be given this bundle — several of these
        callables reach into real production state or trigger real side effects
        regardless of which engine instance invoked them (see
        docs/02-ARCHITECTURE-REFERENCE.md "Engine Callback Isolation").
        """
        return AutomationEngineCallbacks(
            revisit=self.async_request_refresh,
            sensor_check=self.openings.any_open,
            # Issue #1181: the pause-ENDING read -- open, or dark with its last real reading open.
            sensor_hold_check=self.openings.any_holding_open,
            # Issue #504: lets natural_vent.check_natural_vent_conditions()'s idle_open branch tell
            # whether any currently-open monitored sensor is still within its
            # CONF_SENSOR_DEBOUNCE settle window. Issue #623: its open_timers alone
            # raced against the event listener that populates it — see
            # its delay_pending()'s docstring for why last_changed is also
            # checked.
            sensor_debounce_pending=self.openings.delay_pending,
            # Issue #1227: per-sensor "open and past its own delay" for every HVAC-changing decision.
            sensor_settled_open=self.openings.any_settled_open,
            # Issue #1289: per-sensor "reads open (not dark) and past its own delay" -- the nat-vent START read.
            sensor_open_settled=self.openings.any_open_and_settled,
            emit_event=self._emit_event,
            # the engine ignores the callback's return value, so the task this lambda returns is dropped as before
            request_refresh=cast(Callable[[], None], lambda: self.hass.async_create_task(self.async_request_refresh())),
            push_card_status=self.status.refresh_after_override,
            # Issue #359: post-grace fan check callback — called by engine when any
            # grace period expires.
            post_grace_fan_check=self.fan.on_grace_ended,
            # Issue #1390: re-run the reconcile once its deferred turn-off can land.
            deferred_reconcile=self.fan.on_deferred_reconcile,
            # Issue #423: physical fan ground-truth callbacks for
            # fan_owner._reconcile_physical_drift().
            get_fan_physical_state=self.fan.physical_state,
            is_recent_fan_command=self.fan.is_recent_command,
            # Issue #495: reclassify callback — called by fan_owner.release_hvac_and_reclassify()
            # when a manual/remote WHF session ends, reusing the existing fan-off
            # reassert path (Issue #359 Fix A) so the thermostat converges on CA's
            # current classification rather than a blindly-restored, potentially
            # hours-stale captured mode.
            reclassify=self.fan.on_release_reclassify,
            # Issue #1144: ground-truth snapshot for the WHF safety enforcer.
            get_whf_safety_snapshot=self.whf_safety.snapshot,
            spawn=self._spawn,
        )

    # ---- "the thermostat" of the zone: the one in use when there are two (Issue #1546; ``sources`` owns the rest) ----

    def _guard_climate_state(self) -> Any:
        """The thermostat state the house-protecting reads use: with a second thermostat the most active source
        (``AutomationEngine.zone_guard_state``), else the controlled thermostat's state."""
        if self.sources.router is not None:
            return self.automation_engine.zone_guard_state()
        return self.hass.states.get(self._control_climate_entity())

    def _control_climate_entity(self) -> str:
        """The thermostat Climate Advisor drives now: the engine's lead source with a second thermostat, else the
        main thermostat (``climate_entity``). Mode, setpoint, fan and hvac_action reads of "the thermostat" use it;
        the room temperature and the main source's learning keep reading the main thermostat."""
        if self.sources.router is not None:
            return str(self.automation_engine.climate_entity)
        return str((getattr(self, "config", None) or {}).get("climate_entity", ""))

    async def _async_other_thermostat_ran(self, entity: str, old_state: Any, new_state: Any) -> None:
        """The thermostat not in use changed: the equipment's running times, a session that ran on it ending, and the
        room reading. What the change means for that thermostat (made by hand, or its own) is decided by ``sources``."""
        new_action = str(new_state.attributes.get("hvac_action", "") or "").lower()
        old_action = str(old_state.attributes.get("hvac_action", "") or "").lower()
        self.day_record.note_equipment_activity(
            new_state.attributes.get("hvac_action"), old_state.attributes.get("hvac_action")
        )
        if (
            is_session_running(old_state.state, old_action)
            and not is_session_running(new_state.state, new_action)
            and self.day_record.session_mode is not None
            and self.day_record.session_entity == entity
        ):
            # the run that started while this source led ends here (it is no longer the lead); a run of the other
            # source (Both, or a hand change) never ends a session that belongs to the source in use
            await self.day_record.async_follow_run(old_state, new_state, entity=entity)
        if entity == self.config.get("climate_entity") and (
            is_hvac_compressor_active(new_action) or is_hvac_compressor_active(old_action)
        ):
            self.thermostat.note_run_reported()  # the main thermostat reports its runs wherever it is in the routing
        if entity == self.config.get("climate_entity") and not self._startup_coalesce_active:
            # the main thermostat's own reading is the room temperature (climate fallback, or a companion source
            # resolved from it): its changes drive the reactive checks even while the other source leads
            _new_t = new_state.attributes.get("current_temperature")
            if _new_t is not None and _new_t != old_state.attributes.get("current_temperature"):
                if self.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK) == TEMP_SOURCE_CLIMATE_FALLBACK:
                    self.sensor_health.refresh()
                await self._async_run_temp_reactive_checks()

    def _zone_unit(self) -> str:
        """The zone's temperature unit (``temp_unit``)."""
        return str((getattr(self, "config", None) or {}).get("temp_unit", "fahrenheit"))

    def _current_hvac_mode(self) -> str | None:
        """Live thermostat mode read, shared by the door/window FSM evaluation
        (matches ``_pause_for_door_window()``'s own ``self.hass.states.get(
        self.climate_entity)`` read)."""
        state = self.hass.states.get(self.automation_engine.climate_entity)
        return state.state if state else None

    @property
    def automation_enabled(self) -> bool:
        """Whether automation actions are enabled (False = observe-only)."""
        return self._automation_enabled

    async def async_set_automation_enabled(self, enabled: bool) -> None:
        """The automation switch (switch entity and dashboard): ``set_automation_enabled`` after, when switching off,
        putting the plain comfort target back if a command adjustment (humid overcool, the remote-sensor offset) is on
        the thermostat (Issue #1694, review W3A-A A1). That one write is made while automation is still on, so
        observe-only sends nothing; without it the thermostat stayed 1-2 F off the occupant's setting for as long as
        automation was off. Never raises."""
        if not enabled:
            await self._release_command_adjustments("observe-only")
        self.set_automation_enabled(enabled)

    async def _release_command_adjustments(self, why: str) -> None:
        """Put the plain comfort target back when CA's command adjustment (humid overcool, the bedroom-sensor offset)
        is on the thermostat and automation is on (Issue #1694 and review FINAL-B F1). Callers: switching automation
        off, and unloading this zone (removal, disable, reload) before the shutdown latch stops writes. Not on a Home
        Assistant stop/restart: commands are refused then, and the start-up plan writes the plain target. Never
        raises."""
        engine = getattr(self, "automation_engine", None)
        if engine is None or not getattr(self, "_automation_enabled", False):
            return
        try:
            if engine.steering.command_adjustments_applied():
                await decide(self, engine.steering.release_command_adjustments)
        except Exception:  # noqa: BLE001 - switching off / unloading must always work
            _LOGGER.warning("Releasing the setpoint adjustments before %s failed", why, exc_info=True)

    def set_automation_enabled(self, enabled: bool) -> None:
        """Enable or disable automation actions (observe-only mode)."""
        self._automation_enabled = enabled
        self.automation_engine.dry_run = not enabled
        _LOGGER.info(
            "Automation %s",
            "enabled" if enabled else "disabled (observe-only)",
        )
        if enabled:
            # Issue #1144: leaving observe-only is the moment a whole-house fan that ran on a sealed house in the
            # meantime (and was only reported) must now be stopped; do not wait for the next 15 s tick.
            self.whf_safety.request_check("automation_enabled")
            # Issue #1293: observe-only recorded no door/window pause it never sent; pause now if one is due.
            # Issue #1296: then re-apply the current plan at once instead of at the next 30-minute cycle.
            self._spawn(self._async_resume_after_automation_enabled())
        self._spawn(self._async_save_state())

    async def _async_resume_after_automation_enabled(self) -> None:
        """Leaving observe-only: door/window reconcile, then the plan re-applied now (Issues #1293, #1296).

        Observe-only sends nothing, so the thermostat can be left where an un-restored action put it (a whole-house
        fan that stopped while automation was off leaves it Off: its restore came back ``DRY_RUN``). The plan is
        re-applied through the ordinary refresh, the same path the post-action revisit uses: a full classification
        cycle that reads live state and whose ``apply_classification()`` already defers to everything that owns the
        thermostat (the occupant's override / pending confirmation, away/vacation, a door/window pause, nat-vent and
        whole-house-fan ownership). Ordering: the WHF safety check queued just before and this door/window reconcile
        both take the decision lock first, so the plan is applied to the state they leave. Repeated toggles coalesce
        in the refresh debouncer; switched off again meanwhile, nothing is re-applied (or the cycle runs observe-only).
        """
        await decide(self, self.automation_engine.async_reconcile_after_automation_enabled)
        if not self._automation_enabled:
            return  # switched off again before the reconcile finished
        await self.async_request_refresh()

    def _arm_wake_timer(self, wake_time: time) -> None:
        """(Re)arm the daily wake-up timer for ``wake_time``; a timer armed before is cancelled first (Issue #890)."""
        self._unarm_timer("_unsub_wake_timer")
        self._unsub_wake_timer = async_track_time_change(
            self.hass,
            self._zone_scoped(self._async_morning_wakeup),
            hour=wake_time.hour,
            minute=wake_time.minute,
            second=0,
        )
        self._unsub_listeners.append(self._unsub_wake_timer)

    def _arm_bed_timer(self, sleep_time: time) -> None:
        """(Re)arm the daily bedtime timer for ``sleep_time``; a timer armed before is cancelled first (Issue #890)."""
        self._unarm_timer("_unsub_bed_timer")
        self._unsub_bed_timer = async_track_time_change(
            self.hass,
            self._zone_scoped(self._async_bedtime),
            hour=sleep_time.hour,
            minute=sleep_time.minute,
            second=0,
        )
        self._unsub_listeners.append(self._unsub_bed_timer)

    def _unarm_timer(self, attr: str) -> None:
        """Cancel the timer held in ``attr`` and forget it, so the unload sweep never cancels it twice."""
        unsub = getattr(self, attr, None)
        if unsub is None:
            return
        unsub()
        if unsub in self._unsub_listeners:
            self._unsub_listeners.remove(unsub)
        setattr(self, attr, None)

    # ---- Each day's own times from an awake schedule (Issue #2008, ``awake_schedule_live``) ----

    def arm_daily_schedule_timers(self, on: bool) -> None:
        """Ring the fixed wake-up time and bedtime every day, or (``on`` False) leave the ringing to the schedule."""
        if on:
            self._arm_wake_timer(_parse_time(schedule_time(self.config, CONF_WAKE_TIME, "06:30")))
            self._arm_bed_timer(_parse_time(schedule_time(self.config, CONF_SLEEP_TIME, "22:30")))
        else:
            self._unarm_timer("_unsub_wake_timer")
            self._unarm_timer("_unsub_bed_timer")

    def replan_for_schedule_change(self, how: str) -> None:
        """The awake schedule or the normal times behind it changed: re-plan what was decided from the old times."""
        self._pending_schedule_times.clear()  # a fixed time that was waiting is part of the new times
        self._held_schedule_at.clear()
        decided = self._replan_for_new_times(bedtime_changed=True)
        _LOGGER.info("Wake-up and bedtime times changed: %s%s", how, f"; {'; '.join(decided)}" if decided else "")
        self._spawn(self.async_request_refresh())

    # ---- Wake-up time and bedtime as live settings (Issue #890) ----

    def schedule_time_setting(self, key: str) -> str:
        """The wake-up time or bedtime the occupant has set (``"HH:MM:SS"``): what the time entity shows.

        A change held for the next wake-up or bedtime (``apply_schedule_time``) is included, so the entity and
        Settings show what was set even while the zone still plans from the previous time.
        """
        held: str | None = getattr(self, "_pending_schedule_times", {}).get(key)
        if held:
            return held
        return (
            normalize_schedule_time(schedule_time(self.config, key, DEFAULT_SCHEDULE_TIMES[key]))
            or (DEFAULT_SCHEDULE_TIMES[key])
        )

    async def async_set_schedule_time(self, key: str, value: time) -> None:
        """Set the wake-up time or bedtime for good (the time entity's setter, Issue #890).

        Written to this zone's config entry exactly as Settings writes it, then applied to the running zone; it
        never reloads the integration.
        """
        new = normalize_schedule_time(value)
        assert new is not None  # narrowing: a ``time`` always normalizes
        entry = self.hass.config_entries.async_get_entry(self._entry_id) if self._entry_id else None
        if entry is not None and entry.data.get(key) != new:
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, key: new})
        self.apply_schedule_time(key, new)

    def apply_schedule_time(self, key: str, raw: Any) -> bool:
        """Make a changed wake-up time or bedtime take effect (Issue #890); False when nothing changed.

        Occupant view: planning follows the new time from its next step. A change that would flip the household
        between awake and asleep right now is held until the matching wake-up or bedtime has happened (see
        ``schedule_times.holds_until``), so nothing is repeated or skipped; every other change applies at once: the
        wake-up / bedtime timer is re-armed, an early turn-down is re-evaluated, a planned overnight pre-cool is
        re-planned. Logs one INFO line naming the change and what was already decided. Never raises.
        """
        new = normalize_schedule_time(raw)
        if new is None:
            _LOGGER.warning("Schedule time change ignored: %s is not a time (%r)", key, raw)
            return False
        if self.awake is not None and self.awake.managing:
            return self.awake.set_normal_time(key, new)  # Issue #2008: the normal times behind an awake schedule
        if new == self.schedule_time_setting(key):
            return False
        label = "Wake-up time" if key == CONF_WAKE_TIME else "Bedtime"
        before = self.schedule_time_setting(key)
        held = self._pending_schedule_times
        in_use = normalize_schedule_time(schedule_time(self.config, key, DEFAULT_SCHEDULE_TIMES[key]))
        if new == in_use:
            held.pop(key, None)
            self._held_schedule_at.pop(key, None)
            _LOGGER.info("%s changed %s -> %s: the held change is dropped, planning is unchanged", label, before, new)
        elif holds_until(key, new, self.config, dt_util.now(), _in_sleep_window):
            held[key] = new
            self._held_schedule_at[key] = dt_util.now().isoformat()
            _LOGGER.info(
                "%s changed %s -> %s: held until the next %s, planning keeps %s until then (today's %s already "
                "happened)",
                label,
                before,
                new,
                "bedtime" if key == CONF_WAKE_TIME else "wake-up",
                in_use,
                "wake-up" if key == CONF_WAKE_TIME else "bedtime",
            )
        else:
            held.pop(key, None)
            self._held_schedule_at.pop(key, None)
            self._commit_schedule_time(key, new, label, before)
        self._spawn(self._async_save_state())  # a waiting change is saved with the state, so a restart keeps it
        self.async_update_listeners()  # the time entity
        return True

    def _restore_held_schedule_time(self) -> None:
        """At setup: put back a change that was waiting for the next bedtime / wake-up before a restart (Issue #890).

        Only a change saved as waiting is restored (``schedule_times.restore_held``); nothing is inferred, so a
        restart with no time edited behaves exactly as without this feature.
        """
        raw, self._restored_held_schedule_times = self._restored_held_schedule_times, None
        if not raw:
            return
        try:
            keep, applied = restore_held(raw, self.config, dt_util.now())
        except Exception:  # noqa: BLE001 - a restart must never fail on this: the saved time simply applies
            _LOGGER.debug("Restoring a held schedule time failed", exc_info=True)
            return
        for key, rec in keep.items():
            self._pending_schedule_times[key] = normalize_schedule_time(self.config.get(key)) or rec["saved"]
            self._held_schedule_at[key] = rec["held_at"]
            self.config[key] = rec["in_use"]
            _LOGGER.info(
                "%s %s is still waiting for the next %s after the restart; planning keeps %s until then",
                "Wake-up time" if key == CONF_WAKE_TIME else "Bedtime",
                self._pending_schedule_times[key],
                "bedtime" if key == CONF_WAKE_TIME else "wake-up",
                rec["in_use"],
            )
        for key, saved in applied.items():
            _LOGGER.info(
                "%s %s was waiting for the next %s, which came while Home Assistant was down: applied now",
                "Wake-up time" if key == CONF_WAKE_TIME else "Bedtime",
                saved,
                "bedtime" if key == CONF_WAKE_TIME else "wake-up",
            )

    def _commit_schedule_time(self, key: str, new: str, label: str, before: str) -> None:
        """Plan from ``new`` from now on: the live config, the re-armed timer and the plans that read it."""
        apply_schedule_time(self.config, key, new)
        parsed = _parse_time(new)
        if key == CONF_WAKE_TIME:
            self._arm_wake_timer(parsed)
        else:
            self._arm_bed_timer(parsed)
        decided = self._replan_for_new_times(bedtime_changed=key == CONF_SLEEP_TIME)
        _LOGGER.info(
            "%s changed %s -> %s: applied now, timer re-armed%s",
            label,
            before,
            new,
            f"; {'; '.join(decided)}" if decided else "; nothing planned for tonight was affected",
        )
        self._spawn(self.async_request_refresh())

    def _replan_for_new_times(self, *, bedtime_changed: bool) -> list[str]:
        """Re-evaluate the early turn-down and the overnight pre-cool against new times; what was already decided."""
        decided: list[str] = []
        try:
            engine = getattr(self, "automation_engine", None)
            if bedtime_changed and engine is not None:
                outcome = engine.radiator.reconcile_stop_early(dt_util.now())
                if outcome == "restarted":
                    decided.append("the early turn-down had started and is re-evaluated against the new bedtime")
                elif outcome == "kept":
                    decided.append("the early turn-down had already started and stays")
            decided.extend(self.pre_cool.replan())
        except Exception:  # noqa: BLE001 - a plan read must never fail a time change
            _LOGGER.debug("Re-planning after a schedule time change failed", exc_info=True)
        return decided

    # ---- Comfort, away, sleep and vacation temperatures as live settings (Issue #1915) ----

    def temperature_setting(self, key: str) -> float:
        """The temperature in force for ``key`` in °F: what the number entity shows (a blank vacation temperature is
        the Away temperature -/+ 3 °F, the one vacation uses)."""
        return temperature_setting_f(getattr(self, "config", None) or {}, key)

    async def async_set_temperature_setting(self, key: str, value_f: float) -> None:
        """Set one temperature for good (the number entity's setter, Issue #1915): written to this zone's config entry
        exactly as Configure writes it, then applied to the running zone. Never reloads. ``value_f`` is already checked
        (``temperature_settings.refusal``)."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id) if self._entry_id else None
        if entry is not None and entry.data.get(key) != value_f:
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, key: value_f})
        self.apply_temperature_settings({**self.config, key: value_f})

    def apply_temperature_settings(self, data: Mapping[str, Any]) -> bool:
        """Make changed temperature settings take effect at once (Issue #1915, no reload); False when none changed.

        ``data`` is the saved entry (Configure or a number entity). The live config is shared with the automation
        engine, so every reader sees the new values at once; the plan is then re-run now instead of at the next
        30-minute cycle (``async_request_refresh``: the day is re-classified with the new band, the band is written to
        the thermostat through the normal command path, Next Action and the room targets follow), and a pending
        overnight pre-cool is re-planned against the new sleep temperatures. A manual override keeps its grace.
        The morning briefing keeps the values it was written with. Never raises.
        """
        config = getattr(self, "config", None)
        if not isinstance(config, dict):
            return False
        changed = temperature_setting_changes(config, data)
        if not changed:
            return False
        for key, (_before, after) in changed.items():
            if after is None:
                config.pop(key, None)
            else:
                config[key] = after
        decided: list[str] = []
        try:
            if any(k in changed for k in ("comfort_heat", "comfort_cool", "sleep_heat", "sleep_cool")):
                decided.extend(self.pre_cool.replan())
        except Exception:  # noqa: BLE001 - a plan read must never fail a setting change
            _LOGGER.debug("Re-planning the pre-cool after a temperature change failed", exc_info=True)
        _LOGGER.info(
            "Temperature settings changed (zone=%s): %s -- applied now, the plan is re-run%s",
            self._zone_log_id(),
            ", ".join(f"{key} {_f_text(before)} -> {_f_text(after)} F" for key, (before, after) in changed.items()),
            f"; {'; '.join(decided)}" if decided else "",
        )
        self._spawn(self.async_request_refresh())
        self.async_update_listeners()  # the number entities
        return True

    def _schedule_time_for_next_event(self, key: str, default: str) -> Any:
        """The wake-up time or bedtime that ``key``'s next event will use (a held change included once released)."""
        return time_for_next_event(
            key, self.config, getattr(self, "_pending_schedule_times", None), dt_util.now(), default
        )

    def _release_held_schedule_times(self, event: str) -> None:
        """A wake-up (``event`` = CONF_WAKE_TIME) or bedtime (CONF_SLEEP_TIME) just happened: apply what it held."""
        held = getattr(self, "_pending_schedule_times", None)
        if not held:
            return
        for key in [k for k in held if RELEASED_BY[k] == event]:
            new = held.pop(key)
            self._held_schedule_at.pop(key, None)
            label = "Wake-up time" if key == CONF_WAKE_TIME else "Bedtime"
            self._commit_schedule_time(key, new, label, normalize_schedule_time(schedule_time(self.config, key)) or "")
        self._spawn(self._async_save_state())

    async def async_setup(self) -> None:
        """Set up scheduled events and state listeners."""

        # Parse schedule times
        briefing_time = _parse_time(self.config.get("briefing_time", "06:00"))

        # Schedule: daily briefing
        self.briefing.schedule_daily(briefing_time)

        # Issue #890: a wake-up time / bedtime change that was waiting before this restart stays waiting.
        self._restore_held_schedule_time()
        wake_time = _parse_time(schedule_time(self.config, CONF_WAKE_TIME, "06:30"))
        sleep_time = _parse_time(schedule_time(self.config, CONF_SLEEP_TIME, "22:30"))

        # Schedule: morning wake-up and bedtime (Issue #890: re-armed when either time changes while running)
        self._arm_wake_timer(wake_time)
        self._arm_bed_timer(sleep_time)
        if self.awake is not None:
            await self.awake.async_setup()  # Issue #2008: a picked awake schedule takes over from both

        # Schedule: midnight — finalize daily record and reset
        self._unsub_listeners.append(
            async_track_time_change(
                self.hass,
                self._zone_scoped(self._async_end_of_day),
                hour=23,
                minute=59,
                second=0,
            )
        )

        # Schedule: thermal observation sampler (5-min independent of 30-min update cycle)
        # Decay obs need ~6 samples per 30-min rolling window; the coordinator cycle alone
        # yields only 1 sample per window, which is below the OLS floor.
        self._unsub_listeners.append(
            async_track_time_interval(
                self.hass,
                self._zone_scoped_sync(self._async_thermal_sample_tick),
                timedelta(minutes=5),
            )
        )

        # Issue #1230 X7: the time-of-use bank opens when its window starts (5-minute check), not at the next
        # 30-minute cycle, so the time the plan shows is the time the thermostat is told.
        self._unsub_listeners.append(
            async_track_time_interval(
                self.hass,
                self._zone_scoped(self._async_five_minute_check),
                timedelta(minutes=5),
            )
        )

        self.whf_safety.start_ticking()  # Issue #1144: before the waits below, see there

        # Listeners: door/window sensors (resolve groups into individual sensors)
        self.openings.start_listening()

        # Listeners: occupancy toggles
        self.occupancy.start_listening()
        # Issue #1565: each TOU schedule's enable entity (a change re-resolves the schedules at once). Started here and
        # not with the other parts: reading the hours waits for Home Assistant, and that must stay before the
        # thermostat listeners below are on.
        self.tou.watch_conditions()
        await self.tou.async_start_hours()  # Issue #891: before the first plan
        await self._comfort_period_watch.async_start()  # Issue #2004: before the first plan
        self.occupancy.settle_mode()

        # Issue #1256: startup counts as a setpoint change for swing sampling (before the listener exists).
        self.swing.stamp_startup(dt_util.now())
        self.cycles.start_recording()  # Issue #1512: before the thermostat's listener exists

        # Listeners: thermostat state (for tracking manual overrides and runtime)
        if self.sources.second_entity is None:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass,
                    self.config["climate_entity"],
                    self._zone_scoped(self._async_thermostat_changed),
                )
            )
        # Issue #1546: with two thermostats ``sources`` listens to both. It is the first part to start, so the strict
        # takeover wait (Issue #1983) is armed here, before the startup re-route or any command.
        await async_start_parts(self)
        # Listener: the zone's thermostats for the blower balancing learning (Issue #1587 step 4)
        self._blower_balance_live().subscribe()

        # Listeners: indoor and outdoor temp entities — re-evaluate fan on every temp change (Issue #327).
        # Indoor temp: only register a dedicated listener when a separate sensor entity is configured;
        # when indoor comes from the thermostat's current_temperature attribute the existing
        # _async_thermostat_changed dispatch (below) already fires on attribute changes.
        _indoor_temp_source = self.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK)
        _indoor_temp_entity = (
            self.config.get("indoor_temp_entity")
            if _indoor_temp_source in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)
            else None
        )
        # Issue #1838: the main sensor is not the thermostat's own -- for the main thermostat, or for the second one
        # (Issue #1546, its own setting).
        _main_steers = main_sensor_remote(self.config) or main_sensor_remote(self.config, THERMOSTAT_SOURCE_SECOND)
        if _indoor_temp_entity:

            @callback
            def _async_indoor_temp_changed(event: Any) -> None:
                self.sensor_health.refresh()  # Issue #1033: unconditional, not fan-gated
                # Issue #1233: a dedicated sensor ticks between thermostat events - those ticks are the
                # post-off readings the coast window needs. Never raises (diagnostic only).
                try:
                    if self.swing.feed_coast(dt_util.now()):
                        self._spawn(self._save_learning_state())
                except Exception:  # noqa: BLE001
                    _LOGGER.warning("Coast tracking on indoor sensor change failed", exc_info=True)
                self.cycles.reading()  # Issue #1512: every band-sensor change, with seconds
                # Issue #1985: this sensor may be what restarts a thermostat that is off
                if self.away_off.restart_choices():
                    self._spawn(self.sources.async_hold_check("indoor sensor"))
                if _main_steers:
                    # Issue #1838: a remote main sensor steers the thermostat all day; each of its reports is a check
                    # of the outer loop, exactly as every bedroom-sensor report is (``_on_sleep_indoor_temp_changed``).
                    self._spawn(self._async_remote_offset_tick(event))
                ae = self.automation_engine
                if ae.fan_owner.active or ae.natural_vent.active:
                    self.hass.async_create_task(
                        decide(
                            self,
                            ae.natural_vent.fan_thermostat_check,
                            indoor=self.readings.indoor_temp(),
                            outdoor=self._last_outdoor_temp,
                            trigger="indoor",
                        )
                    )

            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass, _indoor_temp_entity, self._zone_scoped_sync(_async_indoor_temp_changed)
                )
            )

        # Sleep-window indoor sensor (Issue #964): when sleep_indoor_temp_entity is
        # configured, readings.indoor_temp() swaps to it during the sleep window — but
        # without a listener of its own, nothing wakes the per-tick reactive checks
        # when THAT sensor changes; they'd only fire on the hallway/climate-entity's
        # own tick cadence (via _async_thermostat_changed below), which can plateau
        # for long stretches while the sleep sensor keeps drifting. Same rationale as
        # the _indoor_temp_entity listener above, applied to the sleep-window source.
        # Gated on in_sleep_window so a bedroom-sensor tick outside the sleep window
        # (when it isn't authoritative) doesn't trigger pointless re-checks.
        _sleep_indoor_entity = self.config.get("sleep_indoor_temp_entity")
        if _sleep_indoor_entity:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass,
                    _sleep_indoor_entity,
                    self._zone_scoped(self._on_sleep_indoor_temp_changed),
                )
            )
        # Issue #1353 step 4: rooms that steer use the same loop (and the same 1-minute floor).
        if _sleep_indoor_entity or _main_steers or uses_room_steering(stored_rooms(self.config)):
            # Issue #1194 (a): the remote-sensor outer loop's 1-minute floor. The listener above fires only when the
            # bedroom sensor reports, which can be 100+ minutes apart; the startup wait, step-down and the
            # stale-reading fallback must not wait for the next report. The loop itself is a cheap no-op whenever
            # the remote sensor is not the indoor source or nothing would change. Issue #1838: also registered for a
            # remote main sensor (the loop then steers all day).
            self._unsub_listeners.append(
                async_track_time_interval(
                    self.hass,
                    self._zone_scoped(self._async_remote_offset_tick),
                    timedelta(seconds=REMOTE_OFFSET_CHECK_INTERVAL_S),
                )
            )

        # Outdoor temp: register a listener on the configured outdoor sensor entity (Issue #327).
        # The thermostat listener does NOT carry outdoor temp, so outdoor sensor changes are invisible
        # until the 30-min cycle without this listener. Issue #1032: the listener now ALWAYS refreshes
        # the shared outdoor value (Status, engine copy, windows gate) via readings.refresh_outdoor_temp();
        # only the fan thermostatic re-check stays gated on an active fan / nat-vent session.
        _outdoor_temp_source = self.config.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE)
        _outdoor_temp_entity = (
            self.config.get("outdoor_temp_entity")
            if _outdoor_temp_source in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)
            else None
        )
        if _outdoor_temp_entity:

            @callback
            def _async_outdoor_temp_changed(event: Any) -> None:
                # Issue #1689: remember a reading that arrived right after the sensor was unavailable (before the
                # refresh reads it), so the reconnect value is not taken as the outside temperature.
                with contextlib.suppress(Exception):
                    self.readings.reconnect.note(
                        _outdoor_temp_entity, event.data.get("old_state"), event.data.get("new_state")
                    )
                self.readings.refresh_outdoor_temp(min_delta_f=0.1)
                ae = self.automation_engine
                if ae.fan_owner.active or ae.natural_vent.active:
                    self.hass.async_create_task(
                        decide(
                            self,
                            ae.natural_vent.fan_thermostat_check,
                            indoor=self.readings.indoor_temp(),
                            outdoor=self._last_outdoor_temp,
                            trigger="outdoor",
                        )
                    )

            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass, _outdoor_temp_entity, self._zone_scoped_sync(_async_outdoor_temp_changed)
                )
            )

        _LOGGER.info(
            "Fan control: watching indoor=%s outdoor=%s thermostat=%s for thermostatic re-eval",
            _indoor_temp_entity or "(thermostat attr)",
            _outdoor_temp_entity or "(weather service / 30-min poll)",
            self.config["climate_entity"],
        )

        # Issue #1032: a saved entity next to a default source (weather service / climate entity) is
        # ignored by every reader. The Options flow now reconciles new saves, but configs saved before
        # that can still hold the mismatch — say so once per setup instead of staying silent.
        for _role, _src_key, _ent_key, _default_src in (
            ("outdoor", "outdoor_temp_source", "outdoor_temp_entity", TEMP_SOURCE_WEATHER_SERVICE),
            ("indoor", "indoor_temp_source", "indoor_temp_entity", TEMP_SOURCE_CLIMATE_FALLBACK),
        ):
            if self.config.get(_ent_key) and self.config.get(_src_key, _default_src) not in (
                TEMP_SOURCE_SENSOR,
                TEMP_SOURCE_INPUT_NUMBER,
            ):
                _LOGGER.warning(
                    "Temperature entity configured but not in use: role=%s source=%s entity=%s "
                    "(set the source to Dedicated sensor / Input helper in Settings to use it)",
                    _role,
                    self.config.get(_src_key, _default_src),
                    self.config.get(_ent_key),
                )

        # Startup coalescing: suppress override detection for 5 minutes, then evaluate state (Issue #321)
        _coalesce_expiry = instant_after(300)
        self._startup_coalesce_expiry = _coalesce_expiry.isoformat()

        @callback
        def _on_startup_coalesce_timer(_now: Any) -> None:
            self._startup_timer_fired = True
            self.hass.async_create_task(self.async_request_refresh())

        # Issue #1102 (F1): keep the handle so unload cancels it. Discarding it let a
        # reload inside this 300 s window revive the dead instance when it fired.
        # Issue #1337: also kept by name so the sim harness can cancel it on a simulated restart, as unloading does.
        self._startup_coalesce_timer_cancel = _call_later(self, 300, self._zone_scoped_sync(_on_startup_coalesce_timer))
        self._unsub_listeners.append(self._startup_coalesce_timer_cancel)
        _LOGGER.info(
            "Startup coalescing window started — override detection suppressed for 300s, coalescing at %s",
            dt_util.as_local(_coalesce_expiry).strftime("%H:%M:%S"),
        )

        # Start minimum fan runtime rolling cycle (Issue #77) — not clock-aligned
        await decide(self, self.automation_engine.fan_owner.start_min_runtime_cycles)

        # Listener: detect user-initiated HA restart/stop (Issue #403) — best-effort restart
        # cause diagnostics. Distinguishes a user pressing "Restart Home Assistant" from a
        # crash so async_restore_state() can classify the boundary correctly.
        @callback
        def _async_call_service_event(event: Event) -> None:
            if event.data.get("domain") == "homeassistant" and event.data.get("service") in (
                "restart",
                "stop",
            ):
                self._user_initiated_shutdown = True

        self._unsub_listeners.append(self.hass.bus.async_listen(EVENT_CALL_SERVICE, _async_call_service_event))

        # Listener: persist restart-cause diagnostics on a real HA restart (Issue #413).
        # EVENT_HOMEASSISTANT_STOP fires on homeassistant.restart/stop and on HAOS/deploy
        # restarts, but async_unload_entry() (which calls async_shutdown()) does NOT — HA
        # only unloads config entries on entry removal/reload, not on a full restart. Without
        # this listener, clean_shutdown/last_shutdown_version/user_initiated_restart were only
        # ever written on the rare entry-unload path, so the restart-cause classifier in
        # async_restore_state() fell through to "unknown" on every real-world restart.
        # The handler is a plain method (the unit-test stubs turn @callback-decorated methods into mocks);
        # this closure is what marks it as an event-loop callback for HA.
        @callback
        def _on_homeassistant_stop(event: Event) -> None:
            self._async_homeassistant_stop(event)

        self._unsub_listeners.append(self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _on_homeassistant_stop))

        self._perf_start()
        self.target_band.log_narrow_bands()
        _LOGGER.info("Climate Advisor v%s coordinator setup complete", VERSION)

    def _perf_start(self) -> None:
        """Issue #1730: take this zone's reference on the instance-wide loop-lag probe (the first one starts it)."""
        perf = getattr(self, "_perf", None)
        if perf is None or getattr(self, "_perf_held", False):
            return
        self._perf_held = True
        perf.acquire(getattr(self.hass, "loop", None))

    def _perf_stop(self) -> None:
        """Mirror of ``_perf_start`` (unload and HA stop): drop the reference; the last one cancels the probe."""
        perf = getattr(self, "_perf", None)
        if perf is None or not getattr(self, "_perf_held", False):
            return
        self._perf_held = False
        perf.release()

    @callback
    def _async_thermal_sample_tick(self, now: datetime) -> None:
        """Sample active thermal observations on the 5-min tick."""
        self.readings.refresh_outdoor_temp()
        # Issue #1230 R3a: an engine event marked the timeline stale (override, grace, pause): re-evaluate now.
        self.timeline.tick()
        self.signals.push()  # Issue #1749: a live reading moved since the cycle (writes only on change)
        # Issue #1211 (O4): the planned window period can end with the clock; nothing else fires then.
        self.openings.check_planned_window_end()
        # Issue #1128: the household promises' heartbeat (a 45 minute rule cannot ride a 30 minute poll).
        self.watch.tick()
        # Issue #1033: health monitoring must never abort thermal sampling.
        try:
            self.sensor_health.refresh()
        except Exception:
            _LOGGER.warning("Indoor sensor health refresh failed on thermal tick; sampling continues", exc_info=True)
        # Issue #1037: the one periodic, source-independent place that can notice the indoor
        # reading returning after a blind-fan stop (the stop cancels the engine's own backstop,
        # and the climate-attribute / sleep-sensor listeners don't fire for a dedicated sensor).
        # Separate from the #1033 funnel above, which must never call into the engine.
        try:
            _indoor_now = self.readings.indoor_temp()
            if _indoor_now is not None:
                self.automation_engine.fan_limits.note_indoor_available(_indoor_now)
        except Exception:
            _LOGGER.warning("Blind-fan recovery check failed on thermal tick; sampling continues", exc_info=True)
        self.chart.tick_heating_output()  # Issue #1987 (never raises)
        self.chart.tick_neighbour()  # Issue #1986 (never raises)
        self.cycles.tick()  # Issue #1512: coast windows that elapsed, outdoor, flags
        self.source_learning.observe(dt_util.now())  # Issue #1546 (part 2): which source runs (never raises)
        self.learning_pause.tick(dt_util.now())  # Issue #1545: end of the after-heat tail, the 7-day reminder
        self.recalibration.tick(dt_util.now())  # Issue #1880: delete the recalibration notice after a quiet week
        try:  # Issue #1880: the install-wide "Ambiguous zone selection" notice, deleted after a quiet week
            from .zone_registry import (
                expire_ambiguous_issue,  # noqa: PLC0415 - local, like the other zone_registry uses here
            )

            expire_ambiguous_issue(self.hass)
        except Exception:  # noqa: BLE001 - a notice must never break thermal sampling
            _LOGGER.debug("ambiguous-zone notice expiry failed", exc_info=True)
        self.fireplace.tick()  # Issue #1545: notices, the blower, the tail, 6 h rule
        try:  # Issue #1587 step 4: the blower balancing learning's sample, its tests (the step itself never raises)
            _blower_live = self._blower_balance_live()
            if _blower_live.wanted():
                self._spawn(_blower_live.async_step("tick"))
        except Exception:  # noqa: BLE001 - the learning must never break thermal sampling
            _LOGGER.debug("blower balancing tick failed", exc_info=True)
        try:  # Issue #1690: the decision dew point's 5-minute sample (nothing is decided here)
            self.outdoor_air.sample_humidity(dt_util.now())
        except Exception:  # noqa: BLE001 - a humidity sample must never break thermal sampling
            _LOGGER.debug("dew point sample failed", exc_info=True)
        self.window_advice.tick()  # Issues #1692 / #1876: close-the-windows notices, after the sample (never raises)
        if self.awake is not None:
            self.awake.tick(dt_util.now())  # Issue #2008: an awake schedule that stays unreadable
        if (getattr(self, "config", None) or {}).get(CONF_OUTDOOR_AIR_BLOCK_ENTITY):
            self._spawn(self.outdoor_air.async_update("tick"))  # Issue #1867: the stop's backstop (never raises)
        if humid_overcool_enabled(getattr(self, "config", None)):
            # Issue #1694: the humid-overcool decision on the same tick as its latch (option on only).
            self._spawn(self._async_overcool_tick())
        try:  # owner decision 2026-11-13: watch for a thermostat that never reports heating/cooling
            self.thermostat.tick_report_watch()
        except Exception:  # noqa: BLE001 - a notice must never break thermal sampling
            _LOGGER.debug("hvac action watch failed", exc_info=True)
        try:  # Issues #1566-#1568: learn what this thermostat's fan modes do from its own reports
            self.thermostat.tick_profile()
            self._thermostat_profile_tick_failed = False
        except Exception:  # noqa: BLE001 - learning must never break thermal sampling
            # WARNING once per failure streak, DEBUG while it continues (a persistent fault would flood every 5 min).
            _log = _LOGGER.debug if getattr(self, "_thermostat_profile_tick_failed", False) else _LOGGER.warning
            _log("Thermostat profile tick failed; thermal sampling continues", exc_info=True)
            self._thermostat_profile_tick_failed = True
        self.observations.sample()

    @property
    def zone_label(self) -> str | None:
        """Identifying label for this zone's log_capture attribution (Issue #812).

        `self._entry_id` is the only identifying info reliably available on
        every coordinator instance (including the simulation harness, which
        has no real ConfigEntry and passes ``entry_id=""``) — falls back to
        None (log_capture's "unknown zone" marker) when unset. Uses
        ``getattr`` (not a bare attribute read) because several existing
        tests partially instantiate the coordinator via
        ``object.__new__(ClimateAdvisorCoordinator)`` (bypassing ``__init__``)
        and bind only the method(s) under test — same established pattern
        ``_async_update_data()``'s own defensive defaults already follow.
        """
        return getattr(self, "_entry_id", None) or None

    def _executor_job(self, fn: Any, *args: Any) -> Any:
        """Same as ``self.hass.async_add_executor_job(fn, *args)``, zone-tagged.

        Issue #812: a plain ``ContextVar`` set by ``log_capture.zone_scope()``
        does not propagate into work submitted via
        ``hass.async_add_executor_job()`` (verified empirically — see
        log_capture.py's module docstring). Every coordinator call site that
        previously called ``self.hass.async_add_executor_job()`` directly now
        routes through here so any ``_LOGGER`` call made inside ``fn`` is
        still tagged with the calling zone. Purely additive: same return
        value (the executor future) and exception propagation as before.
        """
        perf = getattr(self, "_perf", None)
        if perf is not None:
            fn = perf.timed(fn)  # Issue #1730: thread CPU per job, measured inside the worker thread
        return self.hass.async_add_executor_job(log_capture.bind_zone_for_executor(fn), *args)

    async def _process_job(self, job: str, payload_fn: Callable[[], dict[str, Any]], timeout_s: float) -> Any:
        """Run one heavy CPU job in a worker PROCESS and return its JSON-able result (Issue #1722).

        Why: a fit or refit is pure-Python number crunching. In an executor THREAD it still holds the GIL, so the whole
        Home Assistant event loop stalls for it (the v4 fit starved the loop for seconds on a Raspberry Pi although it
        "ran off the loop"). A child process has its own GIL: the loop keeps its latency. ``payload_fn`` builds the
        JSON payload (row windowing, forecast-archive prefetch) and runs in the EXECUTOR, so none of that touches the
        loop either; capture every ``self.*`` read in it as ``functools.partial`` arguments on the loop first.

        Call from inside ``log_capture.zone_scope`` so the child's relayed log lines are zone-tagged. A failed, killed
        or timed-out worker raises ``process_offload.ProcessJobError``: the caller's existing ``except Exception``
        keeps the previous model or rates exactly as a fit that raised in the executor did. Cancelling the awaiting
        task kills the worker (unload).
        """
        started = _monotonic()
        payload = await self._executor_job(payload_fn)
        _LOGGER.debug("Worker job started: job=%s zone=%s timeout_s=%g", job, self._zone_log_id(), timeout_s)
        result = await process_offload.async_run_job(
            job, payload, executor_job=self._executor_job, logger=_LOGGER, timeout_s=timeout_s
        )
        _LOGGER.debug(
            "Worker job returned: job=%s zone=%s seconds=%.1f", job, self._zone_log_id(), _monotonic() - started
        )
        return result

    def _spawn(self, coro: Coroutine[Any, Any, Any], *, background: bool = False) -> asyncio.Task[Any]:
        """Start ``coro`` as a task tied to this zone's config entry (Issue #1113).

        Entry tasks are awaited by HA when the entry unloads (and, during a reload,
        before the new instance's setup starts), so a state save or observation commit
        cannot land after the replacement instance has loaded. ``background=True``
        makes an entry *background* task instead, which HA cancels on unload — only for
        work whose loss on unload is harmless.

        Mandatory fallback: with no config entry (tests, the simulation harness, any
        instance built outside ``async_setup_entry``) this is a plain
        ``hass.async_create_task``. Never use this for work that reloads or unloads its
        own entry (it would wait on itself) or for the EVENT_HOMEASSISTANT_STOP listener.
        """
        entry = getattr(self, "config_entry", None)
        name = f"climate_advisor {getattr(coro, '__qualname__', 'task')}"
        task: asyncio.Task[Any]
        if entry is None:
            task = self.hass.async_create_task(coro)
        elif background:
            task = entry.async_create_background_task(self.hass, coro, name)
        else:
            task = entry.async_create_task(self.hass, coro, name)
        return task

    def _zone_scoped(self, callback_fn: Callable[..., Any]) -> Callable[..., Any]:
        """Wrap an async HA-registered callback to run inside this coordinator's zone_scope.

        Issue #911: callbacks registered directly with HA (``async_track_time_change``,
        ``async_track_state_change_event``, ``async_call_later``,
        ``async_track_point_in_time``) run outside any ``zone_scope()`` block, so any
        ``_LOGGER`` call they make is captured as "unknown zone" and leaks into every
        zone's AI Investigator report — the same class of gap Issue #812 fixed for the
        main update cycle and briefing send. Wrapping at the registration site — once,
        here — instead of inside every callback body avoids duplicating the same
        ``with log_capture.zone_scope(...)`` line at each of the ~13 gap sites.
        """

        @functools.wraps(callback_fn)
        async def _wrapped(*args: Any, **kwargs: Any) -> Any:
            if _refuse_if_shut_down(self, getattr(callback_fn, "__name__", "callback"), label=_coordinator_label):
                return None
            with log_capture.zone_scope(self.zone_label):
                return await callback_fn(*args, **kwargs)

        return _wrapped

    def _zone_scoped_sync(self, callback_fn: Callable[..., Any]) -> Callable[..., Any]:
        """Sync counterpart of ``_zone_scoped``, for ``@callback``-decorated sync targets."""

        @functools.wraps(callback_fn)
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            if _refuse_if_shut_down(self, getattr(callback_fn, "__name__", "callback"), label=_coordinator_label):
                return None
            with log_capture.zone_scope(self.zone_label):
                return callback_fn(*args, **kwargs)

        return _wrapped

    async def async_restore_state(self) -> None:
        """Restore operational state from disk after startup."""
        _LOGGER.info("Climate Advisor v%s starting up", VERSION)
        ai_client_config = getattr(self, "_ai_client_config", None)
        if ai_client_config is not None:
            await _async_attach_shared_ai_client(self, ai_client_config)
            self._ai_client_config = None
        else:
            _refresh_shared_ai_client_config(self)
        # Issue #543: chart_log.load() does blocking file I/O — offload to executor.
        await self.chart.async_load()
        await self.weather.async_load()  # Issue #1230 R0: never raises (corrupt/missing file -> empty archive)
        await self.predictions.async_load()  # Issue #1492: same contract
        await self.cycles.async_load()  # Issue #1512: same contract
        await self.v4.async_load()  # Issue #1230 R1: same contract
        await self.emitter.async_load()  # Issue #1775: a no-op for a forced-air zone
        if isinstance(self.source_learning, SourceLearningLive):
            await self.source_learning.async_load()  # Issue #1546 (part 2): never raises; one thermostat: reads nothing
        await self._executor_job(self.learning.load_state)
        state = await self._executor_job(self._state_persistence.load)

        # Issue #1356: investigation reports are their own file, not part of the state file, so they load on
        # every restore -- including the one with no state file at all (before the `if not state` return).
        if self.ai_client:
            await self.async_load_investigation_reports()

        # Issue #890: read with .get so a state file from before this key (or a downgrade round trip) loads as before.
        with _restored_part("waiting schedule times"):
            self._restored_held_schedule_times = (state or {}).get(HELD_KEY)
        with _restored_part("awake schedule"):
            if self.awake is not None:
                self.awake.restore((state or {}).get(AWAKE_STATE_KEY))  # Issue #2008
        load_parts(self, state or {})

        if not state:
            _LOGGER.debug("No persisted state found — starting fresh")
            # Issue #1357: a restart with no state file is still a restart; classify and record it.
            self._classify_restart_and_mark()
            return

        today_str = dt_util.now().strftime("%Y-%m-%d")
        state_date = state.get("date", "")
        yesterday_str = (dt_util.now() - timedelta(days=1)).strftime("%Y-%m-%d")

        # If the state is from yesterday, recover the DailyRecord to learning
        # The "does this thermostat report heating/cooling" watch, kept for the same climate entity
        # only; restored BEFORE yesterday's record is recovered so its cost knows whether the thermostat reports runs.
        with _restored_part("heating and cooling reports"):
            self.thermostat.restore_reports(state.get("hvac_action_report"))
        # Issues #1566-#1568: what each thermostat's fan modes were observed to do, kept across restarts and releases
        # (never re-learned from scratch). Loaded into the same store the engine's provider reads.
        with _restored_part("thermostat profiles"):
            self.thermostat.restore_profiles(state.get("thermostat_profiles"))
        with _restored_part("room comfort"):
            self._restore_room_comfort(state.get("room_comfort"))  # Issue #1587: carries its own day; today's only
        with _restored_part("record of yesterday"):
            if state_date == yesterday_str and state.get("today_record"):
                await self.day_record.async_recover_yesterday(state["today_record"])

        # Restore AI stats regardless of date boundary — the cumulative
        # counters must persist across reboots. Daily counters self-correct via
        # _reset_daily_counters_if_needed() inside restore_persistent_stats().
        # Issue #1336: the client is shared by every zone, so only the first zone's saved stats are applied (every
        # zone saves the same install-wide counters).
        with _restored_part("AI counters"):
            if self.ai_client and not getattr(self.ai_client, "stats_restored", False):
                ai_stats = state.get("ai_stats")
                if ai_stats and isinstance(ai_stats, dict):
                    self.ai_client.restore_persistent_stats(ai_stats)

        # Coordinator health (Issue #480): restore regardless of date boundary, same
        # reasoning as ai_stats above — a failure recorded just before an overnight
        # restart is still the answer to "why did the dashboard freeze last night",
        # and that question doesn't respect the day boundary the rest of this
        # function gates on.
        # Issue #1181: restored regardless of date, like the health fields below -- a sensor that has been
        # dark since yesterday still holds whatever it last read.
        with _restored_part("sensor readings"):
            _persisted_readings = state.get("sensor_last_real_reading")
            if isinstance(_persisted_readings, dict):
                self.openings.last_readings.update(
                    {str(k): v for k, v in _persisted_readings.items() if v in ("open", "closed")}
                )
        self.last_update_error = state.get("last_update_error")
        self.last_update_error_time = state.get("last_update_error_time")
        try:
            self.consecutive_failure_count = int(state.get("consecutive_failure_count", 0) or 0)
        except TypeError, ValueError, OverflowError:
            self.consecutive_failure_count = 0

        # Issue #1349: observe-only (the Automation switch) is the occupant's own setting, not
        # "today's" data, so it is restored regardless of date, like the health fields above. Below
        # the date gate it was skipped whenever HA came back on a later calendar day (an overnight
        # outage), and Climate Advisor took control of the thermostat after the startup window.
        self._automation_enabled = state.get("automation_enabled", True)
        self.automation_engine.dry_run = not self._automation_enabled
        if not self._automation_enabled:
            _LOGGER.info(
                "Observe-only mode restored (automation off) from state saved %s",
                state.get("last_saved"),
            )
        # Issue #1545: the Thermal learning switch and its after-heat tail are the occupant's own setting, restored
        # regardless of date like the flag above (an overnight outage must not turn learning back on early).
        with _restored_part("thermal learning pause"):
            self.learning_pause.restore_switch(state.get(THERMAL_LEARNING_STATE_KEY))
        self.learning_pause.announce_restored(state.get("last_saved"))

        # Issue #1545: the fireplace session (the lockout, its learning tail, the blower and the notices) is restored
        # regardless of date (a fire burning across midnight, or an outage, must not drop the lockout or re-notify);
        # the live signal is read again at setup and wins.
        with _restored_part("fireplace"):
            self.fireplace.restore_session(state)

        # Issue #1587 step 4: the blower balancing learning (verdicts, trial counts, a blower-off still owed), whatever
        # the date
        with _restored_part("blower balancing"):
            self._blower_balance_live().restore(state.get(BLOWER_BALANCE_STATE_KEY))

        # Issue #1015: nothing is converted on restore — history is stored in internal °F.
        # What is wrong are samples taken while the configured unit disagreed with the
        # weather provider's (e.g. a provider °C value passed through as °F). The rule
        # discards on ANY unit change, which also drops good samples from before a
        # switch into the wrong unit (harmless: they refill within a poll cycle).
        # Decided once here and applied to the reading-derived restores below. Missing/non-str => no-op.
        _saved_unit = state.get("temp_unit")
        _restore_cfg = getattr(self, "config", None)
        _current_unit = _restore_cfg.get("temp_unit", "fahrenheit") if _restore_cfg is not None else None
        unit_changed = isinstance(_saved_unit, str) and isinstance(_current_unit, str) and _saved_unit != _current_unit
        _unit_change_payload: dict[str, Any] | None = None
        if unit_changed:
            _hist_dropped = state.get("temp_history", {})
            _hist_dropped = _hist_dropped if isinstance(_hist_dropped, dict) else {}
            _dropped_outdoor, _dropped_indoor = (
                len(rows) if isinstance(rows := _hist_dropped.get(key), list) else 0 for key in ("outdoor", "indoor")
            )
            _raw_arch = state.get("pred_archive")
            _dropped_arch = len(_raw_arch) if isinstance(_raw_arch, dict) else 0
            _dropped_cls = bool(state.get("classification"))
            _LOGGER.warning(
                "Temperature unit changed since last run: same-day readings discarded "
                "from=%s to=%s dropped_outdoor=%d dropped_indoor=%d dropped_pred_archive=%d "
                "dropped_classification=%s",
                _saved_unit,
                _current_unit,
                _dropped_outdoor,
                _dropped_indoor,
                _dropped_arch,
                _dropped_cls,
            )
            _unit_change_payload = {
                "from": _saved_unit,
                "to": _current_unit,
                "dropped_outdoor": _dropped_outdoor,
                "dropped_indoor": _dropped_indoor,
                "dropped_pred_archive": _dropped_arch,
                "dropped_classification": _dropped_cls,
            }

        # Issue #1337: the kept forecast. Not under another unit: the daily list is in the provider's unit.
        kept = None if unit_changed else state.get("kept_forecast")
        with _restored_part("kept forecast"):
            self.weather.restore_kept(kept)

        # Restore the event log ring buffer (Issue #1357: any restart). Issue #1362: BEFORE the engine's
        # restore_state() below, which re-arms a fan-off grace and emits grace_started; restoring the log
        # afterwards replaced the buffer and dropped that row.
        saved_log = state.get("event_log")
        with _restored_part("event log"):
            if isinstance(saved_log, list):
                self._event_log = _prune_event_log(saved_log, dt_util.now())

        # Automation state. restore_state() does not restore natural_vent.active or the classification
        # (its own documented clean-slate design); the fan-activity hints it keeps feed
        # fan_owner.reconcile().
        auto_state = state.get("automation_state", {})
        with _restored_part("automation state"):
            if auto_state:
                decide_sync(self, self.automation_engine.restore_state, auto_state)

        # Grace state is cleared by restore_state() (clean-slate design, Issue #282).
        # The coordinator does not reschedule grace timers on restart.

        # Prediction archive (Issue #1359): restored on any restart, except one that changed the temperature unit.
        with _restored_part("prediction archive"):
            self.predictions.restore_archive(None if unit_changed else state.get("pred_archive"))

        # Issue #1015: emitted after the event-log restore above (which replaces the
        # in-memory buffer) so the event survives into the persisted log.
        if _unit_change_payload is not None:
            self._emit_event("unit_changed", _unit_change_payload)

        self._classify_restart_and_mark()

        if state_date != today_str:
            _LOGGER.info(
                "Persisted state is from %s (today is %s) — settings and history restored; today's plan starts fresh",
                state_date,
                today_str,
            )
            return

        # ── Same-day only: data whose meaning is "today" ──
        _LOGGER.info("Restoring same-day state from %s", state.get("last_saved"))

        # Classification
        cls_data = None if unit_changed else state.get("classification")
        with _restored_part("classification"):
            if cls_data:
                try:
                    _cfg = getattr(self, "config", None) or {}
                    wot = cls_data.get("window_open_time")
                    wct = cls_data.get("window_close_time")
                    self._current_classification = DayClassification(
                        day_type=cls_data["day_type"],
                        trend_direction=cls_data["trend_direction"],
                        trend_magnitude=cls_data.get("trend_magnitude", 0),
                        today_high=cls_data["today_high"],
                        today_low=cls_data["today_low"],
                        tomorrow_high=cls_data["tomorrow_high"],
                        tomorrow_low=cls_data["tomorrow_low"],
                        hvac_mode=cls_data.get("hvac_mode", ""),
                        pre_condition=cls_data.get("pre_condition", False),
                        pre_condition_target=cls_data.get("pre_condition_target"),
                        windows_recommended=cls_data.get("windows_recommended", False),
                        window_open_time=(time.fromisoformat(wot) if wot else None),
                        window_close_time=(time.fromisoformat(wct) if wct else None),
                        setback_modifier=cls_data.get("setback_modifier", 0.0),
                        low_is_estimated=bool(cls_data.get("low_is_estimated", False)),
                        tomorrow_low_is_estimated=bool(cls_data.get("tomorrow_low_is_estimated", False)),
                        comfort_heat=float(_cfg.get("comfort_heat", DEFAULT_COMFORT_HEAT)),
                        comfort_cool=float(_cfg.get("comfort_cool", DEFAULT_COMFORT_COOL)),
                    )
                    # Issue #1211: the constructor's ``__post_init__`` recomputes ``windows_recommended`` from the
                    # forecast, which would resurrect a flag the live outdoor gate had cleared (the exemption
                    # briefly back on after a restart, mid open window). Put the persisted values back.
                    self._current_classification.windows_recommended = bool(cls_data.get("windows_recommended", False))
                    self._current_classification.forecast_windows_recommended = bool(
                        cls_data.get("forecast_windows_recommended", self._current_classification.windows_recommended)
                    )
                    # Issue #1211: the windows hysteresis seed (``_classify_kwargs``) needs the time the restored
                    # classification was fetched, or the first post-restart classification has no seed and a forecast
                    # sitting on the threshold can flip the recommendation. Same day only: this restore already runs
                    # only for today's persisted state, and a stamp from another date is dropped, so yesterday's
                    # answer never seeds today.
                    _fetched_raw = state.get("classification_fetched_at")
                    if isinstance(_fetched_raw, str):
                        _fetched = datetime.fromisoformat(_fetched_raw)
                        # A stamp whose timezone-awareness differs from ``dt_util.now()`` (hand-edited state) would
                        # make the briefing's ``dt_util.now() - _fetched_at`` raise, so it is dropped like a stale one.
                        _now = dt_util.now()
                        if (_fetched.tzinfo is None) == (_now.tzinfo is None) and _fetched.date() == _now.date():
                            self._classification_fetched_at = _fetched
                except (KeyError, ValueError, TypeError) as err:
                    _LOGGER.warning("Failed to restore classification: %s", err)

        # Temperature history
        with _restored_part("temperature history"):
            temp_hist = {} if unit_changed else state.get("temp_history", {})
            self._outdoor_temp_history = [(ts, t) for ts, t in temp_hist.get("outdoor", [])]
            self._indoor_temp_history = [(ts, t) for ts, t in temp_hist.get("indoor", [])]
        # Issue #540: soft-start's peak/count are computed from this restored buffer into the facts passed
        # in at each decision (Issue #1443, no engine mirror), so its minimum-sample guard sees the full
        # buffer immediately after a same-day restart (this restore path only runs when the
        # persisted date matches today's local date — see the state_date == today_str gate above).

        # Today's record
        with _restored_part("record of today"):
            self.day_record.restore_today(state.get("today_record"))

        # Briefing state
        with _restored_part("briefing"):
            self.briefing.restore(state.get("briefing_state", {}))

        # Occupancy state: sync to engine so guards are active from startup (Issue #85)
        self.occupancy.restore_day(state)

        _LOGGER.info("State restore complete")

    def _classify_restart_and_mark(self) -> None:
        """Classify why we restarted, emit ``system_restarted``, and reset the shutdown markers (Issues #403, #1357).

        Runs on every restore, including a restore with no state file or a state file from another day.
        """
        # Restart-cause classification (Issue #403): compare the persisted last-shutdown
        # version against VERSION, and check whether the prior shutdown was clean.
        _last_shutdown_version = self.learning._state.last_shutdown_version
        _clean_shutdown = self.learning._state.clean_shutdown
        _shutdown_kind = self.learning._state.last_shutdown_kind
        _restart_payload: dict[str, Any] = {"recovered_events": len(self._event_log)}
        if isinstance(_last_shutdown_version, str) and _last_shutdown_version and _last_shutdown_version != VERSION:
            _cause = "version_changed"
            _LOGGER.info("Version changed: %s -> %s", _last_shutdown_version, VERSION)
            self._emit_event(
                "version_changed",
                {"old_version": _last_shutdown_version, "new_version": VERSION},
            )
            _restart_payload["old_version"] = _last_shutdown_version
            _restart_payload["new_version"] = VERSION
        elif _clean_shutdown:
            # Issue #1110: a config-entry unload (zone reload: settings applied, Repairs fix,
            # weather auto-resolve) is not an HA restart. The persisted kind is authoritative;
            # hass.is_running (True on a reload, False during bootstrap) is only a fallback for
            # state persisted before #1110 recorded the kind.
            if _shutdown_kind == SHUTDOWN_KIND_UNLOAD or (
                _shutdown_kind is None and getattr(self.hass, "is_running", False) is True
            ):
                _cause = "reload"
            else:
                _cause = "user_restart"
        else:
            _cause = "unknown"
        _restart_payload["cause"] = _cause
        self._emit_event("system_restarted", _restart_payload)

        # Reset in-memory clean_shutdown so an unclean exit before the next clean shutdown
        # is correctly classified as "unknown" rather than stale-carrying "user_restart".
        # Not persisted here — it will be written on the next save_state() call.
        self.learning._state.clean_shutdown = False
        self.learning._state.last_shutdown_kind = None

    def _build_state_dict(self) -> dict[str, Any]:
        """Serialize current operational state for persistence."""
        c = self._current_classification
        cls_dict = None
        if c:
            cls_dict = {
                "day_type": c.day_type,
                "trend_direction": c.trend_direction,
                "trend_magnitude": c.trend_magnitude,
                "today_high": c.today_high,
                "today_low": c.today_low,
                "tomorrow_high": c.tomorrow_high,
                "tomorrow_low": c.tomorrow_low,
                "hvac_mode": c.hvac_mode,
                "pre_condition": c.pre_condition,
                "pre_condition_target": c.pre_condition_target,
                "windows_recommended": c.windows_recommended,
                "forecast_windows_recommended": c.forecast_windows_recommended,
                "window_open_time": (c.window_open_time.isoformat() if c.window_open_time else None),
                "window_close_time": (c.window_close_time.isoformat() if c.window_close_time else None),
                "setback_modifier": c.setback_modifier,
                "low_is_estimated": c.low_is_estimated,
                "tomorrow_low_is_estimated": c.tomorrow_low_is_estimated,
                "window_opportunity_morning": c.window_opportunity_morning,
                "window_opportunity_evening": c.window_opportunity_evening,
                "window_opportunity_morning_start": (
                    c.window_opportunity_morning_start.isoformat() if c.window_opportunity_morning_start else None
                ),
                "window_opportunity_morning_end": (
                    c.window_opportunity_morning_end.isoformat() if c.window_opportunity_morning_end else None
                ),
                "window_opportunity_evening_start": (
                    c.window_opportunity_evening_start.isoformat() if c.window_opportunity_evening_start else None
                ),
                "window_opportunity_evening_end": (
                    c.window_opportunity_evening_end.isoformat() if c.window_opportunity_evening_end else None
                ),
            }

        # getattr: partially built coordinators (tests) lack these.
        fetched_at = getattr(self, "_classification_fetched_at", None)

        return {
            "date": dt_util.now().strftime("%Y-%m-%d"),
            "last_saved": dt_util.now().isoformat(),
            # Issue #1015: unit the persisted readings are expressed under, so a restore
            # under a different unit can discard them instead of misreading them.
            "temp_unit": (getattr(self, "config", None) or {}).get("temp_unit", "fahrenheit"),
            "classification": cls_dict,
            # Issue #1211: seeds the windows hysteresis (see _classify_kwargs); same-day only on restore.
            "classification_fetched_at": (fetched_at.isoformat() if fetched_at is not None else None),
            "temp_history": {
                "outdoor": list(self._outdoor_temp_history),
                "indoor": list(self._indoor_temp_history),
            },
            "automation_state": self.automation_engine.get_serializable_state(),
            "today_record": self.day_record.to_state(),
            "briefing_state": self.briefing.to_state(),
            "automation_enabled": self._automation_enabled,
            THERMAL_LEARNING_STATE_KEY: self.learning_pause.to_state(),  # Issue #1545 (additive key)
            BLOWER_BALANCE_STATE_KEY: self._blower_balance_state_for_save(),  # Issue #1587 step 4 (additive key)
            "occupancy_mode": self._occupancy_mode,
            "occupancy_away_since": (self.occupancy.away_since.isoformat() if self.occupancy.away_since else None),
            "ai_stats": self.ai_client.get_persistent_stats() if self.ai_client else {},
            "pred_archive": self.predictions.archive_to_state(),
            "hvac_action_report": self.thermostat.reports_to_state(),
            "thermostat_profiles": self.thermostat.profiles_to_state(),  # Issues #1566-#1568
            # Issue #1587: today's comfort minutes per room. Additive; older versions ignore it.
            "room_comfort": self._room_comfort_to_state(),
            # Issue #890: additive; older versions ignore it, a state file without it reads as "nothing waiting".
            HELD_KEY: held_to_state(
                getattr(self, "config", None) or {},
                getattr(self, "_pending_schedule_times", None) or {},
                getattr(self, "_held_schedule_at", None) or {},
            ),
            # Issue #2008: additive too, and written only while an awake schedule is in use.
            **({AWAKE_STATE_KEY: in_use} if self.awake is not None and (in_use := self.awake.to_state()) else {}),
            **save_parts(self),
            "event_log": list(self._event_log),
            # Coordinator health (Issue #480). getattr() defaults, not direct
            # attribute access: several existing tests build a coordinator via
            # object.__new__() (bypassing __init__, which is where these are
            # normally set) and call _build_state_dict() directly.
            "last_update_error": getattr(self, "last_update_error", None),
            "last_update_error_time": getattr(self, "last_update_error_time", None),
            "consecutive_failure_count": getattr(self, "consecutive_failure_count", 0),
            # Issue #1181: last REAL reading per door/window sensor, so a pause held by a sensor that went
            # dark survives a restart. Kept across the date boundary (restored before the same-day check).
            "sensor_last_real_reading": dict(self.openings.last_readings),
        }

    def _room_comfort_to_state(self) -> dict[str, Any]:
        """Today's comfort minutes per room for the state file (Issue #1587).

        From the live room tracker; before the sensor platform has started it (or with no rooms), what was read back
        at start-up, so a save in between never erases it.
        """
        tracker = getattr(self, "room_tracker", None)
        tallies = (
            tracker.comfort_tallies() if tracker is not None else (getattr(self, "_restored_room_comfort", None) or {})
        )
        return room_comfort_to_state(tallies, dt_util.now().date())

    def _restore_room_comfort(self, raw: Any) -> None:
        """Read today's saved comfort minutes back (Issue #1587); another day, a malformed entry or a deleted room reads
        as nothing (that room starts at 0)."""
        today = dt_util.now().date()
        room_ids = [str(room["id"]) for room in stored_rooms(getattr(self, "config", None) or {})]
        restored = room_comfort_from_state(raw, today=today, room_ids=room_ids)
        self._restored_room_comfort = {room_id: restored_tally(minutes, today) for room_id, minutes in restored.items()}

    async def _async_save_state(self) -> None:
        """Persist current operational state to disk."""
        state_dict = self._build_state_dict()
        await self._executor_job(self._state_persistence.save, state_dict)

    async def async_store_investigation_report(self, result: dict) -> None:
        """Store an investigation report result in history and persist to disk."""

        entry = {
            "timestamp": dt_util.now().isoformat(),
            "report_type": "investigation",
            "result": result,
        }
        self._investigation_report_history.append(entry)
        if len(self._investigation_report_history) > INVESTIGATION_REPORT_HISTORY_CAP:
            self._investigation_report_history = self._investigation_report_history[-INVESTIGATION_REPORT_HISTORY_CAP:]
        await self._executor_job(self._save_investigation_reports)

    def get_investigation_report_history(self) -> list[dict]:
        """Return a copy of the investigation report history."""
        return list(self._investigation_report_history)

    def delete_investigation_report(self, timestamp: str) -> bool:
        """Remove an investigation report by timestamp. Returns True if removed."""
        before = len(self._investigation_report_history)
        self._investigation_report_history = [
            e for e in self._investigation_report_history if e.get("timestamp") != timestamp
        ]
        return len(self._investigation_report_history) < before

    def _investigation_reports_path(self) -> Path:
        """This zone's own investigation-history file (Issue #1415; the unscoped name only with no entry id)."""
        return resolve_entry_scoped_path(Path(self.hass.config.config_dir), INVESTIGATION_REPORTS_FILE, self._entry_id)

    def _save_investigation_reports(self) -> None:
        """Save this zone's investigation report history to its own file (atomic write).

        Issue #1415: per zone, so one zone's save can never erase another zone's reports.
        """
        import json
        import os
        import sys

        filepath = str(self._investigation_reports_path())
        tmp_path = filepath + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self._investigation_report_history, f, indent=2, default=str)
            if sys.platform != "win32":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, filepath)
        except Exception:
            _LOGGER.exception("Failed to save investigation reports to %s", filepath)
            import contextlib

            with contextlib.suppress(OSError):
                os.remove(tmp_path)

    def _all_zone_entry_ids(self) -> tuple[list[str], bool]:
        """Every configured zone's entry id (this one first) and whether that list is complete.

        Event-loop only (reads the config-entries registry). Used to split the old shared reports file.
        """
        own = self._entry_id
        try:
            others = [e.entry_id for e in self.hass.config_entries.async_entries(DOMAIN)]
        except Exception:  # noqa: BLE001 - registry unavailable: migrate this zone only, keep the shared file
            _LOGGER.debug("Zone list unavailable; investigation reports migrate for this zone only")
            return [own], False
        ids = [own] + [e for e in others if isinstance(e, str) and e and e != own]
        return ids, True

    async def async_load_investigation_reports(self) -> None:
        """Load this zone's investigation history, splitting the old shared file first if it is still there."""
        zone_ids, complete = self._all_zone_entry_ids() if self._entry_id else ([], False)
        await self._executor_job(self._load_investigation_reports, zone_ids, complete)

    def _load_investigation_reports(self, zone_ids: list[str] | None = None, all_zones_known: bool = False) -> None:
        """Load this zone's investigation report history from disk (blocking).

        Issue #1415: with an entry id, the pre-fix shared file is first split into every zone's own file (one
        time, under a process-wide lock; see ``storage_paths.split_shared_list_file``).
        """
        import json

        if self._entry_id:
            try:
                with _INVESTIGATION_MIGRATION_LOCK:
                    split_shared_list_file(
                        Path(self.hass.config.config_dir),
                        INVESTIGATION_REPORTS_FILE,
                        list(zone_ids or [self._entry_id]),
                        all_zones_known=all_zones_known,
                    )
            except Exception:  # noqa: BLE001 - a failed split must not stop this zone loading its own file
                _LOGGER.exception("Failed to split the shared investigation reports file")
        filepath = self._investigation_reports_path()
        try:
            with open(filepath, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                cutoff = (datetime.now(UTC) - timedelta(days=30)).isoformat()
                recent = [e for e in data if isinstance(e, dict) and e.get("timestamp", "") >= cutoff]
                self._investigation_report_history = recent[-INVESTIGATION_REPORT_HISTORY_CAP:]
                _LOGGER.debug(
                    "Loaded %d investigation reports from disk",
                    len(self._investigation_report_history),
                )
            else:
                _LOGGER.warning("Investigation reports file has unexpected format, starting fresh")
                self._investigation_report_history = []
        except FileNotFoundError:
            self._investigation_report_history = []
        except Exception:
            _LOGGER.exception("Failed to load investigation reports from %s", filepath)
            self._investigation_report_history = []

    def apply_main_zone_settings(self, settings: Mapping[str, Any]) -> bool:
        """Take the home/away toggles and TOU schedules a linked room zone runs with from ``settings`` (Issue #1986).

        Called when the main zone was loaded again, disabled or deleted; False when nothing changed. The toggles are
        watched anew and the occupancy moves at once if they say so (the main zone's change was confirmed there)."""
        changed = [k for k in linked_zones.FOLLOWED_KEYS if self.config.get(k) != settings.get(k)]
        if linked_zones.main_zone_id(settings) is None:  # the main zone was deleted
            for key in linked_zones.LINK_KEYS:
                self.config.pop(key, None)
        if not changed:
            return False
        for key in changed:
            if key in settings:
                self.config[key] = settings[key]
            else:
                self.config.pop(key, None)
        _LOGGER.info("Main zone's settings changed: %s now in use here (zone=%s)", changed, self._zone_log_id())
        self.occupancy.cancel_confirmation()
        self.occupancy.stop_listening()
        self.occupancy.start_listening()
        self.tou.watch_conditions()
        self._spawn(self._async_main_zone_settings_changed())
        return True

    async def _async_main_zone_settings_changed(self) -> None:
        await self.tou.async_start_hours()  # Issue #891
        await self.occupancy.apply_confirmed_change("main_zone")
        await self.async_request_refresh()

    async def _reapply_classification_after_tou_change(self) -> None:
        """The regular cycle's classification pass, run now because the time-of-use bank/widening ended early.

        The same write the next 30-minute cycle would make (Issue #1405 bank end; Issue #1565 enable entity off).
        """
        await decide(
            self,
            self.automation_engine.apply_classification,
            self._current_classification,
            predicted_indoor=self.predictions.control_predicted_indoor(),
            indoor_temp=self.readings.indoor_temp(),
            tou_bank_owns_setpoint=self.tou.bank_owns_setpoint(),
            nat_vent_cutoff=self.window_advice.cutoff,
            nat_vent_cutoff_already_reached=self.window_advice.cutoff_already_reached,
        )

    def _welcome_zone_name(self) -> str | None:
        """This zone's name for the welcome-home notification, or None with fewer than two zones (Issue #1826).

        A house with several Climate Advisor zones gets one welcome per zone with identical text; naming the zone
        says which one spoke. A single zone keeps the text exactly as before. Never raises.
        """
        try:
            from .zone_registry import list_zones, resolve_zone_display_name  # noqa: PLC0415

            if len(list_zones(self.hass)) < 2:
                return None
            name = resolve_zone_display_name(self.hass, getattr(self, "_entry_id", None))
        except Exception:  # noqa: BLE001 - a notification's wording must never fail the occupancy change
            return None
        return name if isinstance(name, str) and name else None

    def _classify_kwargs(self, *, seed_hysteresis: bool = True) -> dict[str, Any]:
        """Keyword arguments every ``classify_day()`` call shares (day-type thresholds, comfort band, hysteresis).

        Issue #1211: the occupant's configured comfort band feeds the shared outside-air rule that decides
        ``windows_recommended`` (the old warm rule used the DEFAULT ceiling). ``previous_windows_recommended``
        seeds that rule's hysteresis from this day's previous classification only, so a forecast sitting on a
        threshold does not flip the recommendation every cycle (yesterday's answer is never carried over).
        """
        prev = self._current_classification
        fetched = getattr(self, "_classification_fetched_at", None)
        same_day = fetched is not None and fetched.date() == dt_util.now().date()
        return {
            "threshold_hot": self.config.get(CONF_THRESHOLD_HOT, DEFAULT_THRESHOLD_HOT),
            "threshold_warm": self.config.get(CONF_THRESHOLD_WARM, DEFAULT_THRESHOLD_WARM),
            "threshold_mild": self.config.get(CONF_THRESHOLD_MILD, DEFAULT_THRESHOLD_MILD),
            "threshold_cool": self.config.get(CONF_THRESHOLD_COOL, DEFAULT_THRESHOLD_COOL),
            "comfort_heat": float(self.config.get("comfort_heat", DEFAULT_COMFORT_HEAT)),
            "comfort_cool": float(self.config.get("comfort_cool", DEFAULT_COMFORT_COOL)),
            "previous_windows_recommended": bool(
                seed_hysteresis and prev is not None and same_day and prev.forecast_windows_recommended
            ),
        }

    def _apply_outdoor_temp(self, value: float | None, *, record_history: bool) -> None:
        """Propagate a newly-read outdoor temperature to every downstream consumer.

        Consolidates what used to be 3-4 independently-written touch points (the
        30-min main cycle, the daily briefing, and now the 5-min tick added by
        Issue #511) into a single shared function, so a new consumer only needs
        to be wired in once.

        record_history=True only from the 30-min cycle — the observed-extremes
        history used for classification's high/low correction intentionally stays
        on its existing 30-min cadence; sampling it 6x more often via the 5-min
        tick could subtly affect classification stability and is out of scope.
        """
        if value is None:
            return
        previous = getattr(self, "_last_outdoor_temp", None)
        self._last_outdoor_temp = value
        _zone_changed = self.automation_engine.update_outdoor_temp(value)
        self.window_advice.apply_outdoor_gate()
        if _zone_changed is True and getattr(self, "hass", None) is not None:
            # Issue #1699: an outdoor lockout engaged or released -- re-run the classification now, the way
            # climate_advisor.force_reclassify does, so a cool armed as the cool lockout engages switches to heat at
            # once (or Off through the "no capable mode" path when the zone can serve neither side).
            _LOGGER.info("Zone capability changed with outdoor %.1f°F — re-running the classification", value)
            self._spawn(self._async_zone_capability_changed())
        if record_history:
            self._outdoor_temp_history.append((dt_util.now().isoformat(), value))
            # Issue #540: nat-vent soft-start needs "today's observed peak so far" to
            # detect a past-peak/declining trend. The engine reads it live from this buffer
            # (single source of truth, same buffer used for forecast high/low correction below)
            # in the facts passed in at each decision (Issue #1443, no engine mirror).
        if getattr(self, "data", None):
            self.data[ATTR_OUTDOOR_TEMP] = value
            self.async_update_listeners()
        if previous is None or abs(value - previous) >= 0.1:
            _LOGGER.info(
                "Outdoor temp updated: %s → %.1f°F",
                f"{previous:.1f}°F" if previous is not None else "unknown",
                value,
            )

    async def _async_zone_capability_changed(self) -> None:
        """Issue #1699: a lockout engaged or released -- act on it now, not at the next 30-minute cycle.

        First the reactive comfort-edge check on the current reading (the selector now sees the masked capabilities,
        so a cool armed as the cool lockout engages wants heat and re-applies the classification at once, with the
        guards that path already has); then a full refresh, the same call ``climate_advisor.force_reclassify`` makes.
        """
        engine = getattr(self, "automation_engine", None)
        indoor = self.readings.indoor_temp()
        if engine is not None and indoor is not None:
            await decide(
                self,
                engine.heat_or_cool.comfort_family_temperature_check,
                indoor,
                predicted_indoor=self.predictions.control_predicted_indoor(),
            )
        await self.async_request_refresh()

    async def _run_weather_independent_cycle(self) -> None:
        """The 30-minute cycle's work that needs no forecast, for a cycle with none at all (Issue #1337).

        Runs on the saved day type and the live readings: first-cycle recovery, startup reconciliation (which ends the
        post-restart window that suppresses override detection), today's record, the thermal model, time-of-use,
        stuck/orphaned grace clean-up, comfort tracking and, with a real outdoor reading, the window-cooling and
        nat-vent re-checks. The day type is not recalculated and the plan is only re-applied by the startup
        reconciliation, since both need forecast data.
        """
        c = self._current_classification
        self.history_fits.first_cycle()
        self.readings.check_climate_unit()
        self.readings.check_unit_sources()
        if c is not None:
            self.day_record.ensure(c)
        # getattr: several tests build the coordinator via object.__new__ (bypassing __init__).
        if getattr(self, "_startup_timer_fired", False) is True and getattr(self, "_startup_coalesce_active", False):
            await self._do_startup_coalesce()
        self.predictions.refresh_thermal_model()
        if c is not None:
            self.tou.resolve()
            self._resolve_target_band_schedule()
            await self.tou.async_apply_bank()
        self.manual_changes.check_stuck_grace()
        self.manual_changes.check_orphaned_grace()
        indoor = self.readings.indoor_temp()
        self.comfort_score.track(indoor)
        outdoor = self.readings.outage_outdoor_temp()
        if c is not None and outdoor is not None:
            if self._should_run_regular_cycle_window_cooling_check():
                # The gate above requires a record (``bool(self.day_record.record)``).
                windows_open = self._economizer_windows_open()
                await decide(
                    self,
                    self.automation_engine.window_cooling.check,
                    outdoor,
                    indoor,
                    windows_open,
                    current_hour=dt_util.now().hour,
                )
            if self._should_run_regular_cycle_nat_vent_check():
                await decide(self, self.automation_engine.natural_vent.check_natural_vent_conditions)
        await self._async_save_state()

        # Flag is set inside the method after completion

    async def _do_startup_coalesce(self) -> bool:
        """Proactively coalesce HVAC and nat-vent state 5 minutes after restart (Issue #321).

        Returns whether this call already invoked ``apply_classification()`` — Issue #591:
        the caller uses this to skip the redundant same-cycle regular-cycle
        ``apply_classification()`` call that otherwise always follows immediately after.
        """
        open_sensors = [s for s in self.openings.sensors if self.openings.is_open(s)]
        indoor = self.readings.indoor_temp()
        outdoor = self._last_outdoor_temp
        c = self._current_classification

        _LOGGER.info(
            "Startup coalescing: outdoor=%s°F, indoor=%s°F, open_sensors=%s, classification=%s",
            f"{outdoor:.1f}" if outdoor is not None else "?",
            f"{indoor:.1f}" if indoor is not None else "?",
            open_sensors,
            c.day_type if c else "none",
        )

        nat_vent_activated = False
        hvac_commanded = False

        # Issue #1872: an occupant's heat/cool change protected before the restart is re-armed first (only with a
        # window open, the thermostat still in that mode and grace time left), so the door/window decision below
        # sees the protected change instead of a window that just opened.
        decide_sync(self, self.automation_engine.rearm_manual_override_after_restart, window_open=bool(open_sensors))

        if open_sensors:
            # Issue #523: this call site used to hand-roll its own incomplete copy of the
            # nat-vent gate purely to decide WHETHER to call handle_door_window_open() — a
            # third parallel copy of the threshold logic already consolidated once for
            # #400/#402 (see project_natvent_duplicate_threshold_logic). When that cheap
            # pre-check said "no nat-vent", handle_door_window_open() — the only function
            # that can set _paused_by_door — was never called at all, so an open window at
            # restart could silently fall through to apply_classification() unsuppressed.
            # Delegate unconditionally instead: handle_door_window_open() already runs the
            # nat-vent start decision (natural_vent.nat_vent_start_decision(): fan-mode archetype, aggressive_savings,
            # forecast/floor guards, missing-temp safety) and falls through to the pause
            # branch itself when nat-vent isn't viable — single source of truth.
            first_sensor = open_sensors[0]
            _LOGGER.debug("[coalesce-diag] before handle_door_window_open(%s)", first_sensor)
            await decide(self, self.automation_engine.handle_door_window_open, first_sensor)
            _LOGGER.debug("[coalesce-diag] after handle_door_window_open(%s)", first_sensor)
            nat_vent_activated = self.automation_engine.natural_vent.active
            _LOGGER.info(
                "Startup coalescing: door/window handling complete for %s — nat_vent_activated=%s, paused_by_door=%s",
                first_sensor,
                nat_vent_activated,
                self.automation_engine._paused_by_door,
            )

        if not nat_vent_activated and c:
            climate_state = self.hass.states.get(self._control_climate_entity())
            current_mode = climate_state.state if climate_state else "unknown"
            _LOGGER.info(
                "Startup coalescing: HVAC mode=%s, classification=%s — applying classification",
                current_mode,
                c.hvac_mode,
            )
            indoor_temp = self.readings.indoor_temp()
            _LOGGER.debug("[coalesce-diag] before apply_classification() [coalesce path]")
            await decide(
                self,
                self.automation_engine.apply_classification,
                c,
                predicted_indoor=self.predictions.control_predicted_indoor(),
                indoor_temp=indoor_temp,
                nat_vent_cutoff=self.window_advice.cutoff,
                nat_vent_cutoff_already_reached=self.window_advice.cutoff_already_reached,
            )
            _LOGGER.debug("[coalesce-diag] after apply_classification() [coalesce path]")
            hvac_commanded = True

        # Issue #327: Startup fan reconciliation.
        # Read the physical fan state from the thermostat and let the engine decide whether
        # to adopt it (nat-vent eligible), turn it off (no longer eligible), or leave it alone.
        # Runs AFTER nat-vent + classification so the engine has a settled HVAC state to reconcile
        # against.  The 5-min coalescing window already suppresses override detection in
        # _async_thermostat_changed, so the fan command here won't be misread as a manual override.
        _climate_state_reconcile = self.hass.states.get(self._control_climate_entity())
        if _climate_state_reconcile:
            _attrs_reconcile = _climate_state_reconcile.attributes
            _fan_mode_reconcile = _attrs_reconcile.get("fan_mode", "")
            _hvac_action_reconcile = _attrs_reconcile.get("hvac_action", "")
        else:
            _fan_mode_reconcile = "unknown"
            _hvac_action_reconcile = "unknown"
        # Issue #423: archetype-aware — for FAN_MODE_WHOLE_HOUSE this reads the real configured
        # WHF entity's physical state instead of the thermostat's own attributes.
        _thermostat_fan_running = self.fan.running_for_reconcile(
            fan_mode_attr=_fan_mode_reconcile,
            hvac_action_attr=_hvac_action_reconcile,
        )
        # Issue #677: live read (not persisted state) of whatever timer token the RF remote
        # entity is still re-announcing at restart — lets reconcile re-arm the remaining
        # grace instead of misreading the eventual natural hardware shutoff as a fresh
        # manual action hours later. See fan_remote.running_timer()'s docstring.
        _remote_timer_provenance = self.fan_remote.running_timer()
        _LOGGER.debug("[coalesce-diag] before reconcile_fan_on_startup()")
        await decide(
            self,
            self.automation_engine.fan_owner.reconcile,
            indoor=indoor,
            outdoor=outdoor,
            thermostat_fan_running=_thermostat_fan_running,
            any_sensor_open=self.openings.any_open(),
            trigger="ha_restart",
            remote_timer_provenance=_remote_timer_provenance,
        )
        _LOGGER.debug("[coalesce-diag] after reconcile_fan_on_startup()")

        self._emit_event(
            "startup_coalesced",
            {
                "nat_vent_activated": nat_vent_activated,
                "hvac_commanded": hvac_commanded,
                "sensors_open_count": len(open_sensors),
                "indoor_f": indoor,
                "outdoor_f": outdoor,
                "fan_archetype": self.config.get("fan_mode"),
            },
        )
        if self.sources.router is not None:
            # Issue #1546: apply the selection at start (a restart or reload, also one in the middle of a switch):
            # a source not in use that still runs is turned off once, the source(s) in use take the job over.
            await self.sources.async_reroute("start")
        self._startup_coalesce_active = False
        self.check_linked_zones("start")  # Issue #1986
        _LOGGER.info("Startup coalescing complete — startup grace period ended")
        self.hass.async_create_task(self.async_request_refresh())
        return hvac_commanded

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch forecast and update classification (runs every 30 min).

        Thin wrapper around ``_async_update_data_impl()`` (Issue #480). HA's own
        ``DataUpdateCoordinator`` already catches exceptions raised from this method
        and marks entities unavailable (``last_update_success = False``) — that
        behavior is preserved unchanged; this wrapper does not swallow the
        exception, it only re-raises after recording a durable side-channel.

        Without this, the *fact* and *cause* of a coordinator-wide failure lived
        only in the HA core log tail, which rotates out within days — during the
        Issue #478 investigation the 06:35 crash that took down every
        ``climate_advisor_*`` entity was unrecoverable after the fact for exactly
        this reason. Persisting ``last_update_error``/``last_update_error_time``/
        ``consecutive_failure_count`` via ``_async_save_state()`` means the next
        occurrence survives both an HA restart and log rotation.

        Issue #812: the entire body runs inside ``log_capture.zone_scope()``
        so every ``_LOGGER`` call reached from here (directly, or via any
        awaited coroutine including ``_async_update_data_impl()``) is tagged
        with this coordinator's zone in the log_capture ring buffer. Purely
        additive — no change to control flow, return value, or exception
        propagation below.
        """
        if _refuse_if_shut_down(self, "run _async_update_data", label=_coordinator_label):
            # Issue #1102 tripwire: HA's own post-shutdown gate is silent; this one logs.
            return self.data
        with log_capture.zone_scope(self.zone_label):
            # Defensive defaults: several existing tests partially instantiate the
            # coordinator via object.__new__() (bypassing __init__) and bind only the
            # methods under test. Falling back here (rather than requiring __init__ to
            # have run) keeps this wrapper safe under that established test pattern
            # without needing to touch every such test file.
            if not hasattr(self, "consecutive_failure_count"):
                self.consecutive_failure_count = 0
            if not hasattr(self, "last_update_error"):
                self.last_update_error = None
            if not hasattr(self, "last_update_error_time"):
                self.last_update_error_time = None

            try:
                result = await self._async_update_data_impl()
            except Exception as err:
                self.consecutive_failure_count += 1
                self.last_update_error = f"{type(err).__name__}: {err}"
                self.last_update_error_time = dt_util.now().isoformat()
                # Quality scale log-when-unavailable (#1637): the traceback is logged once, on the first failure
                # of an outage; later failures of the same outage go to DEBUG (the count and the last error stay
                # recorded and persisted). The recovery is logged once, below.
                _LOGGER.log(
                    logging.ERROR if self.consecutive_failure_count == 1 else logging.DEBUG,
                    "Coordinator update failed (consecutive_failure_count=%d): %s",
                    self.consecutive_failure_count,
                    self.last_update_error,
                    exc_info=err if self.consecutive_failure_count == 1 else None,
                )
                with contextlib.suppress(Exception):
                    await self._async_save_state()
                # UpdateFailed is HA's expected failure: its DataUpdateCoordinator marks the entities unavailable
                # and logs one line, instead of an "Unexpected error" traceback on every cycle.
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="update_failed",
                    translation_placeholders={"error": self.last_update_error},
                ) from err
            else:
                if self.consecutive_failure_count or self.last_update_error:
                    _LOGGER.info(
                        "Coordinator update recovered after %d consecutive failure(s); clearing last_update_error",
                        self.consecutive_failure_count,
                    )
                    self.consecutive_failure_count = 0
                    self.last_update_error = None
                    self.last_update_error_time = None
                    with contextlib.suppress(Exception):
                        await self._async_save_state()
                return result

    async def _async_update_data_impl(self) -> dict[str, Any]:
        """Fetch forecast and update classification (runs every 30 min).

        Only the sequence: each step does one thing for the house and says what. The order matters, because a step reads
        what the ones before it settled.
        """
        _LOGGER.debug("[coalesce-diag] _async_update_data: enter")
        self.openings.follow_sensors()

        _LOGGER.debug("[coalesce-diag] _async_update_data: before _get_forecast()")
        forecast = await self.weather.async_snapshot()
        _LOGGER.debug("[coalesce-diag] _async_update_data: after _get_forecast() — forecast=%s", forecast is not None)
        await self.weather.async_refresh_hourly()
        # Issue #1337: a backoff retry exists only to fetch the weather again. If the service is still down, the
        # retry changes nothing (as before the kept forecast was used): re-running the plan on every 30-240 s retry
        # re-sent Climate Advisor's commands so often that an occupant's change landing next to one read as its echo.
        _weather_retry_refresh = getattr(self, "_weather_retry_refresh", False) is True
        self._weather_retry_refresh = False
        _outage_retry_only = _weather_retry_refresh and (not forecast or forecast.from_kept_forecast is True)
        if _outage_retry_only:
            _LOGGER.debug("Weather retry: the weather service is still down; nothing else runs on this refresh")
        elif forecast:
            await self._async_run_forecast_cycle(forecast)
        elif not forecast:
            # Issue #1337: no forecast data at all (nothing kept covers today, or no real outdoor reading). Everything
            # that does not need a forecast still runs, on the saved day type and the live readings.
            await self._run_weather_independent_cycle()
        if not forecast or forecast.from_kept_forecast is True:
            self._schedule_weather_retry()

        # Build the data dict that sensors will read
        c = self._current_classification
        suggestions = self.learning.generate_suggestions()
        suggestion_msgs = self.learning.get_last_suggestion_msgs()  # Issue #1341: parallel to ``suggestions``
        compliance = self.learning.get_compliance_summary()

        thermostat = self._take_in_thermostat()
        await self.day_record.async_start_session_if_running(thermostat)

        # Issue #510 0.4: compute once, reuse below (including at the untracked-fan check
        # further down) — avoids repeated duplicate fan.status() calls (and duplicate
        # WARNING logs) for the same instant within a single update cycle. Independent of
        # hvac_mode/hvac_action, so safe to compute unconditionally here.
        fan_status = self.fan.status()

        invariant_violations, hvac_control_issues, entity_health_issues = await self._async_find_problems(
            thermostat.hvac_action
        )
        self.watch.report_running_while_off(thermostat, fan_status)

        self.fan.self_heal_ownership()
        await self.fan.async_reconcile_untracked(fan_status)
        await self.fan.async_assert_command_only()

        hvac_runtime_today = self.day_record.hvac_runtime_today()
        thermostat_fan_only_runtime_today = self.day_record.thermostat_fan_only_runtime_today()

        self.observations.sample_in_cycle()
        indoor_temp, sleep_sensor_active, outdoor_temp = self.readings.read_temperatures(forecast)

        # Schedule overnight pre-cool if a warming trend is active (idempotent — runs once per day)
        self.pre_cool.schedule()

        # Issue #1230 R3b: the operation timeline is generated ONCE per cycle, here, before any surface is computed:
        # Next Action, Next Automation, the briefing and the REST endpoint all read this one result.
        self.timeline.run("cycle")

        # Issue #1436 audit: the drift-regenerated briefing reads the plan, so it runs after the planning step above
        # (it used to run earlier in the cycle, where its read rebuilt the plan mid-cycle).
        if forecast and not _outage_retry_only and c is not None and self.briefing.regenerate_if_stale():
            await self._async_save_state()

        result = self.status.cycle_values(
            c,
            thermostat,
            fan_status=fan_status,
            suggestions=suggestions,
            suggestion_msgs=suggestion_msgs,
            compliance=compliance,
            invariant_violations=invariant_violations,
            hvac_control_issues=hvac_control_issues,
            entity_health_issues=entity_health_issues,
            hvac_runtime_today=hvac_runtime_today,
            thermostat_fan_only_runtime_today=thermostat_fan_only_runtime_today,
            indoor_temp=indoor_temp,
            sleep_sensor_active=sleep_sensor_active,
            outdoor_temp=outdoor_temp,
        )

        # Append chart log entry (every coordinator tick — 30-min cadence)
        # Issue #1329: the thermostat and a dedicated outdoor sensor do not depend on the weather service, so a
        # weather outage must not blank them in the chart log (the live readings used for the dashboard above).
        await self.chart.add_poll_row(
            forecast.current_indoor_temp if forecast else indoor_temp,
            forecast.current_outdoor_temp if forecast else outdoor_temp,
        )

        # Issue #1598: the cycle no longer recomputes ``_thermal_factors`` here. Nothing has read them since #132
        # removed their last consumer, and the recompute scanned the whole chart log on the event loop every cycle.

        self.predictions.expire_old()
        await self._async_run_shadow_models()

        # Issue #1983: a held backup thermostat may have to start (never raises; no-op without holds)
        await self.sources.async_hold_check("update")

        # Detect and emit post-cycle incidents
        self.watch.detect_incidents()

        # Issue #524: fan_remote_speed/fan_remote_timer_hours/fan_remote_timer_ends previously
        # only existed inside the debug state (debug endpoint + diagnostics download), never in
        # this method's result -- which is what becomes coordinator.data and what api.py's main
        # status view actually reads. The dashboard's WHF card was unconditionally dark as a
        # result. See fan_remote.status_fields()'s docstring.
        result.update(self.fan_remote.status_fields())

        return result

    async def _async_run_forecast_cycle(self, forecast: ForecastSnapshot) -> None:
        """Plan the day from the forecast and carry the plan out: classify, finish the startup, predict, then act."""
        prev_type = self._classify_today(forecast)
        # Chart log: emit classification_change event when day type changes
        if prev_type is not None and prev_type != cast(DayClassification, self._current_classification).day_type:
            self.chart.add_day_type_row(forecast.current_indoor_temp, forecast.current_outdoor_temp)

        # Issue #968/#1018: validate the thermostat's reported unit (latched, once checkable).
        self.readings.check_climate_unit()
        # Issues #1020/#1021: validate HA system unit and temperature sensor units (latched).
        self.readings.check_unit_sources()

        self.history_fits.first_cycle()

        already_classified = await self._async_finish_startup_if_due()

        # Periodic daily solar phase re-fit (Issue #310): run once per calendar day
        # using only the last 2 days of chart_log (backfill=False). Stamping
        # the date in the one-shot block above prevents a double-fit
        # on the same cycle when a fresh install runs both blocks back-to-back.
        self.history_fits.daily_solar_fit()

        self.predictions.refresh_thermal_model()

        # Issue #786: resolve TOU schedule state before the ODE prediction executor
        # call below, which computes its own internal band (see
        # tou.resolve()'s docstring on why the ordering matters).
        self.tou.resolve()
        # Issue #514: resolve and cache this cycle's target-band schedule (same
        # timing reason as above) so the executor call below reuses the canonical
        # band instead of falling through to its own divergent internal recompute.
        self._resolve_target_band_schedule()

        await self.predictions.async_predict_with_v3()
        # Issue #1230 R6b: the primary engine's own prediction, computed now (before any decision this cycle).
        await self.predictions.refresh_control_prediction()
        self.window_advice.compute_plan()

        await self.predictions.async_archive()

        self.manual_changes.check_stuck_grace()

        self.manual_changes.check_orphaned_grace()

        await self._async_apply_day_plan(already_classified=already_classified)

        # Issue #786: TOU scheduler — resolve cost-period schedule state and, if a
        # pre-conditioning window is active, drive the banking setpoint. Runs after
        # apply_classification() regardless of which branch above ran it, so
        # self._current_classification is always fresh.
        await self.tou.async_apply_bank()

        self._note_weather_is_back(forecast)

        # Outdoor temp history + automation-engine mirror now handled by
        # _apply_outdoor_temp() above (Issue #511 consolidation).
        self.comfort_score.track(forecast.current_indoor_temp)

        await self._async_use_open_windows(forecast)

        # Save state after classification update
        _LOGGER.debug("[coalesce-diag] before _async_save_state()")
        await self._async_save_state()
        _LOGGER.debug("[coalesce-diag] after _async_save_state() — _async_update_data exiting normally")

    def _classify_today(self, forecast: ForecastSnapshot) -> str | None:
        """Settle what kind of day it is, with the outdoor reading and today's record that go with it.

        Returns the kind of day it was until now.
        """
        prev_type = self._current_classification.day_type if self._current_classification else None
        self._current_classification = classify_day(forecast, previous_day_type=prev_type, **self._classify_kwargs())
        if forecast.from_kept_forecast is not True:
            self._classification_fetched_at = dt_util.now()
        # record_history=True here; the 5-min tick (Issue #511) always passes False
        # so _outdoor_temp_history keeps its existing 30-min cadence.
        # Issue #1337: during an outage only a real sensor reading is recorded; a value read off the kept forecast
        # is not an observation and must not feed the observed high/low or the weather-bias learning.
        self._apply_outdoor_temp(
            forecast.current_outdoor_temp,
            record_history=forecast.from_kept_forecast is not True
            or self.readings.outage_outdoor_reading()[1] == "sensor",
        )
        # Issue #602: ensure today's DailyRecord exists on this already-resilient,
        # every-30-min classification path — not only the once-daily briefing_time
        # trigger, which has no retry and previously left setpoint-override detection
        # (and every other day-record-gated bookkeeping counter) silently dark for
        # the rest of the day whenever weather was unavailable at that one moment.
        # Issue #1211 (O5): AFTER the outdoor update, because that is where the live gate runs. The record's
        # "windows recommended today" flag (the compliance denominator) must read the same gated flag the
        # credit in the door-open handler uses, not the raw forecast answer: a day the gate vetoes all day
        # is not a windows day.
        self.day_record.ensure(self._current_classification)
        return prev_type

    async def _async_finish_startup_if_due(self) -> bool:
        """Settle the state found after a restart, once its waiting time is over.

        Returns whether that already applied today's classification.
        """
        # Bug 1 (Issue #321): Startup coalescing — evaluate state at t+5min instead of detecting override at t+30s
        _LOGGER.debug(
            "[coalesce-diag] coalesce condition check: startup_timer_fired=%s"
            " startup_coalesce_active=%s current_classification=%s",
            self._startup_timer_fired,
            self._startup_coalesce_active,
            self._current_classification is not None,
        )
        # Issue #591: track whether _do_startup_coalesce() already ran apply_classification()
        # this cycle, so the unconditional regular-cycle call below can skip it — closing the
        # most direct duplicate-call path (coalesce path + regular-cycle path, same invocation).
        already_classified = False
        if self._startup_timer_fired and self._startup_coalesce_active and self._current_classification:
            _LOGGER.debug("[coalesce-diag] before _do_startup_coalesce()")
            already_classified = await self._do_startup_coalesce()
            _LOGGER.debug("[coalesce-diag] after _do_startup_coalesce()")
        return already_classified

    async def _async_apply_day_plan(self, *, already_classified: bool) -> None:
        """Bring the house in line with today's classification, unless the startup did or still will."""
        if already_classified:
            _LOGGER.debug(
                "[coalesce-diag] skipping apply_classification() [regular cycle path] —"
                " _do_startup_coalesce() already applied classification this cycle (Issue #591)"
            )
        elif not self._should_run_regular_cycle_apply_classification():
            _LOGGER.debug(
                "[coalesce-diag] skipping apply_classification() [regular cycle path] —"
                " startup coalescing active, deferring to _do_startup_coalesce() (Issue #978)"
            )
        else:
            _LOGGER.debug("[coalesce-diag] before apply_classification() [regular cycle path]")
            await decide(
                self,
                self.automation_engine.apply_classification,
                self._current_classification,
                predicted_indoor=self.predictions.control_predicted_indoor(),
                indoor_temp=self.readings.indoor_temp(),
                tou_bank_owns_setpoint=self.tou.bank_owns_setpoint(),
                nat_vent_cutoff=self.window_advice.cutoff,
                nat_vent_cutoff_already_reached=self.window_advice.cutoff_already_reached,
            )
            _LOGGER.debug("[coalesce-diag] after apply_classification() [regular cycle path]")

    def _note_weather_is_back(self, forecast: ForecastSnapshot) -> None:
        """The weather service answered again: the next outage gets its full set of retries."""
        # Reset startup retry state on success (Issue #1337: a real fetch, not the kept forecast)
        if forecast.from_kept_forecast is not True and self._startup_retries_remaining < 5:
            _LOGGER.info(
                "Weather entity now available; classified as %s day",
                cast(DayClassification, self._current_classification).day_type,  # classified above
            )
            self._startup_retries_remaining = 5
            self._startup_retry_delay = 30
            self._weather_retry_pending = False

    async def _async_use_open_windows(self, forecast: ForecastSnapshot) -> None:
        """Let open windows do the cooling when the outdoor air allows it, or stop that."""
        # Check economizer opportunity (window cooling on hot days)
        if self._should_run_regular_cycle_window_cooling_check():
            # The gate above requires a record (``bool(self.day_record.record)``).
            windows_open = self._economizer_windows_open()
            await decide(
                self,
                self.automation_engine.window_cooling.check,
                forecast.current_outdoor_temp,
                forecast.current_indoor_temp,
                windows_open,
                current_hour=dt_util.now().hour,
            )

        # Re-evaluate natural vent conditions while any sensor is open
        if self._should_run_regular_cycle_nat_vent_check():
            _LOGGER.debug("[coalesce-diag] before check_natural_vent_conditions()")
            await decide(self, self.automation_engine.natural_vent.check_natural_vent_conditions)
            _LOGGER.debug("[coalesce-diag] after check_natural_vent_conditions()")

    def _schedule_weather_retry(self) -> None:
        """Try the weather service again soon, a few times, before waiting for the next planned update."""
        # Weather entity not ready yet (common after HA restart), or down and covered by the kept forecast.
        # Retry with gentle backoff: 30s → 60s → 120s → 240s → 480s
        # Total wait ≈ 15 min before falling back to normal 30-min poll.
        if getattr(self, "_weather_retry_pending", False) is True:
            # Issue #1329: an unrelated refresh (a door/window event, a fan change ...) while a retry is already
            # scheduled. It must not consume a retry or stack another timer: the backoff stays as designed.
            _LOGGER.debug("Weather entity not ready; a retry is already scheduled")
        elif self._startup_retries_remaining > 0:
            delay = self._startup_retry_delay
            self._startup_retries_remaining -= 1
            self._startup_retry_delay = min(delay * 2, 480)
            _LOGGER.warning(
                "Weather entity not ready; retry %d remaining in %ds",
                self._startup_retries_remaining + 1,
                delay,
            )

            self._weather_retry_pending = True

            @callback
            def _schedule_retry(_now: Any) -> None:
                self._weather_retry_pending = False
                self._weather_retry_refresh = True  # Issue #1337: this refresh is the retry (see above)
                self.hass.async_create_task(self.async_request_refresh())

            # Issue #1102 (F2): keep the handle so unload cancels it (at most 5 retries).
            self._unsub_listeners.append(_call_later(self, delay, self._zone_scoped_sync(_schedule_retry)))
        else:
            _LOGGER.warning(
                "Weather entity still unavailable after startup retries; will try again at next scheduled update"
            )

    def _take_in_thermostat(self) -> _ThermostatNow:
        """Read mode, action and target, and note which equipment runs."""
        # HVAC action (compressor/fan actual operation state) and today's runtime
        # Issue #1546: mode and target from the source in use; equipment (hvac_action: activity stamps, the late-start
        # session, the invariant watchdog) from whichever source runs, so a second source is never invisible.
        _climate_entity_id = self._control_climate_entity()
        _cs = self.hass.states.get(_climate_entity_id) if _climate_entity_id else None
        _run_entity, _cs_run = self.sources.running() if self.sources.router is not None else (None, _cs)
        if self.sources.router is not None:
            hvac_action = self.automation_engine.zone_hvac_action() or ""
        else:
            hvac_action = _cs_run.attributes.get("hvac_action", "") if _cs_run else ""
        hvac_mode = _cs.state if _cs else ""
        self.day_record.note_equipment_running(hvac_mode, hvac_action)

        # Issue #466: setpoint fields, so consumers that don't need live sub-cycle
        # freshness (ai_skills_activity.py/ai_skills_context.py) can read from
        # coordinator.data instead of independently re-fetching hass.states.get().
        # api.py's own status endpoint deliberately keeps its own live read — it
        # powers the ca_target_heat/cool divergence check (#402/#462), which exists
        # to compare CA's computed target against the REAL thermostat right now, not
        # against a snapshot that can be up to ~30 min old.
        _target_temp = _cs.attributes.get("temperature") if _cs else None
        # Issue #1048: the effective-target computation works in internal degF, so it needs the
        # setpoint converted from the thermostat's unit. data["target_temp*"] below stay raw
        # (thermostat-native) — their only consumer (ai_skills_context) prints them as such.
        _target_temp_f = read_state_temp_f(_cs, "temperature", self.config.get("temp_unit", "fahrenheit"))
        _target_temp_low = _cs.attributes.get("target_temp_low") if _cs else None
        _target_temp_high = _cs.attributes.get("target_temp_high") if _cs else None
        return _ThermostatNow(
            run_entity=_run_entity,
            run_state=_cs_run,
            hvac_action=hvac_action,
            hvac_mode=hvac_mode,
            target_temp=_target_temp,
            target_temp_f=_target_temp_f,
            target_temp_low=_target_temp_low,
            target_temp_high=_target_temp_high,
        )

    async def _async_find_problems(self, hvac_action: str) -> tuple[list[Any], list[dict[str, Any]], list[Any]]:
        """What Status has to warn about: broken house rules, a thermostat that ignores commands, dead entities."""
        # Issue #749: hard-invariant watchdog. Deliberately reads ground truth directly
        # (hvac_action above, fan.physical_state() below) rather than fan.status() —
        # that computed status blends in CA's own session/override bookkeeping, which is
        # exactly what stayed self-consistent while reality diverged during the 2026-08-22
        # incident (#739/#748) this module exists to catch.
        invariant_violations = self.watch.check_invariants(hvac_action=hvac_action)
        # Issue #1049 (change 7): the thermostat not following commands, surfaced on the Status card.
        # First let the engine close an episode that reality has overtaken (occupant took manual
        # control, or the thermostat is now in the requested mode), so Status never lingers.
        if self.automation_engine is not None:
            self.automation_engine.reconcile_mode_episode()
        hvac_control_issues = self.status.hvac_control_issues()

        # Issue #805: generic entity-availability sweep. Detects a removed/unavailable
        # configured entity (thermostat, weather source, sensors, fan, toggles, notify
        # service) that would otherwise degrade silently at every one of its own read
        # sites. Returns transition-debounced issues and fires at most one notification
        # per outage-start (plus a daily reminder) — see sensor_health.check_entities().
        # Issue #1181: refresh each door/window sensor's last real reading first (a dark sensor keeps its
        # record), so the sweep's rule-aware text and the pause-holding read use the same record.
        if self.openings.sync_readings():
            await self._async_save_state()
        entity_health_issues = self.sensor_health.check_entities()
        return invariant_violations, hvac_control_issues, entity_health_issues

    async def _async_run_shadow_models(self) -> None:
        """Let the models predict and learn beside the cycle; none of them can break it."""
        # Issue #1230 R1: v4 predicts and archives its values. Runs after the cycle's decisions and the chart row (it
        # reads that row, so it sees exactly what the fit trains on); errors are swallowed inside. Since R6b the primary
        # engine's path feeds the decisions through the control feed, not through this call (Issue #1398).
        await self.v4.shadow_cycle()
        # Issue #1775 (phase 2): the radiator / underfloor model in shadow, for radiators / underfloor zones only. After
        # v4 and fully isolated from it: it has its own try/except and never raises into the cycle.
        await self.emitter.shadow_cycle()
        # Issue #1546 (part 2): the second source's first fit / retry and the store's throttled save (never raises).
        if isinstance(self.source_learning, SourceLearningLive):
            await self.source_learning.async_cycle()

    def _blower_balance_live(self) -> BlowerBalanceLive:
        """The zone's blower balancing learning (Issue #1587 step 4), built on first use (bare test coordinators)."""
        live = getattr(self, "_blower_balance", None)
        if not isinstance(live, BlowerBalanceLive):
            live = self._blower_balance = BlowerBalanceLive(self)
        return live

    def _blower_balance_state_for_save(self) -> dict[str, Any]:
        return self._blower_balance_live().to_state()

    def blower_balance_view(self) -> dict[str, Any] | None:
        """The Rooms panel's blower balancing section (Issue #1587 step 4), None for a zone it does not apply to."""
        return self._blower_balance_live().view()

    def blower_balance_status(self) -> dict[str, Any] | None:
        """The Status card's blower test line (Issue #1587 step 4): ``{until}`` while a test runs, else None."""
        return self._blower_balance_live().status()

    def blower_balancing_status(self) -> dict[str, Any] | None:
        """The Status card's blower balancing line (Issue #1587 step 5): ``{since, until}`` while Climate Advisor runs
        the blower to even out the rooms, else None."""
        return self._blower_balance_live().balance_status()

    def blower_would_help(self) -> WouldHelp | None:
        """The "blower would help balance" signal (Issue #1587 step 5); None when it does not apply (the entity is
        unavailable then)."""
        try:
            return self._blower_balance_live().would_help()
        except Exception:  # noqa: BLE001 - a display signal never breaks the entity
            _LOGGER.debug("blower would-help signal unavailable", exc_info=True)
            return None

    def _economizer_windows_open(self) -> bool:
        """The window fact the economizer is asked with: today a window was opened and has not been closed since
        (Issue #1940: one definition for the two regular-cycle checks and the Whole-house fan recommended signal).
        False without today's record."""
        rec = self.day_record.record
        return bool(rec is not None and rec.windows_physically_opened and rec.window_physical_close_time is None)

    def async_add_blower_would_help_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` after each blower balancing step (Issue #1587 step 5); returns the remover."""
        return self._blower_balance_live().add_help_listener(listener)

    def _blower_balance_attribute(self) -> dict[str, Any] | None:
        try:
            return self._blower_balance_live().attribute()
        except Exception:  # noqa: BLE001 - a display attribute never breaks the update
            _LOGGER.debug("blower balancing attribute unavailable", exc_info=True)
            return None

    def push_blower_balance_status(self) -> None:
        """Re-render the Fan Status and blower fields in ``self.data`` after the blower balancing learning changed (a
        test started or ended, a run was measured) and notify the entities (Issue #1587 step 4; the
        ``status.refresh_after_override`` pattern: display only, no automation cycle)."""
        data = getattr(self, "data", None)
        if isinstance(data, dict) and getattr(self, "automation_engine", None) is not None:
            data["blower_balance"] = self._blower_balance_attribute()
            data[ATTR_FAN_STATUS] = self.fan.status()
            data[ATTR_HVAC_FAN_STATUS] = self.fan.with_blind_note(self.fan.hvac_status(), card="hvac")
        self.async_update_listeners()

    def blower_balance_trial_running(self) -> bool:
        """True while Climate Advisor's blower balancing test (Issue #1587 step 4) or balancing run (step 5) runs the
        blower."""
        live = getattr(self, "_blower_balance", None)
        return isinstance(live, BlowerBalanceLive) and live.run is not None

    def _indoor_friendly_name(self, entity_id: str | None) -> str:
        """HA ``friendly_name`` of an entity for log/Activity text, falling back to its id."""
        if not entity_id:
            return "unknown"
        try:
            looked_up: Any = self.hass.states.get(entity_id)  # None for a missing entity -> AttributeError below
            name = looked_up.attributes.get("friendly_name")
        except AttributeError:
            name = None
        return name if isinstance(name, str) and name else entity_id

    def _indoor_zone_title(self) -> str:
        """The zone's config-entry title for log text, falling back to the zone log id."""
        try:
            from .zone_registry import resolve_zone_display_name

            title = resolve_zone_display_name(self.hass, getattr(self, "_entry_id", None))
        except Exception:  # noqa: BLE001 - log text must never fail the funnel
            title = None
        return title if isinstance(title, str) and title else self._zone_log_id()

    async def _save_learning_state(self) -> None:
        """Persist the learning state off the event loop (for sync callbacks that cannot await)."""
        await self._executor_job(self.learning.save_state)

    @cached_property
    def linked_group(self) -> LinkedGroupRunner:
        """The shared decision of a main zone and its rooms (Issue #1986); idle in a zone without rooms."""
        return LinkedGroupRunner(self)

    #: Set by the select platform: adds or removes the house-wide heating selector (Issue #1986).
    linked_rooms_listener: Callable[[], None] | None = None

    def linked_rooms_changed(self) -> None:
        """A room was linked to this zone or is no longer (Issue #1986)."""
        if self.linked_rooms_listener is not None:
            self.linked_rooms_listener()

    def check_linked_zones(self, why: str) -> None:
        """Decide anew what the linked zones do for each other (Issue #1986). Nothing for an unlinked zone.

        A room whose main zone has not been running for two checks in a row is on its own until it is back (a reload of
        the main zone is over sooner)."""
        runner = linked_group_live.runner_for(self)
        if runner is not None:
            self._linked_main_gone = 0
            runner.check(why)
            return
        self._linked_main_gone = getattr(self, "_linked_main_gone", 0) + 1
        if self._linked_main_gone >= 2 and self.automation_engine.set_linked_hold(None):
            self.linked_hold_changed()

    def _linked_thermostat_changed(self, event: Event) -> None:
        """A thermostat of a linked zone started, stopped, dropped out or is back: the linked zones decide anew."""
        old, new = event.data.get("old_state"), event.data.get("new_state")
        seen = [(s.state, s.attributes.get("hvac_action")) if s is not None else None for s in (old, new)]
        if seen[0] != seen[1]:
            self.check_linked_zones("thermostat changed")

    def linked_hold_changed(self) -> None:
        """What this zone does for the others changed: write its band now (Issue #1986)."""
        self._spawn(self._async_linked_hold_changed())
        self.async_update_listeners()

    async def _async_linked_hold_changed(self) -> None:
        if self._current_classification is None or self._suppress_during_startup_coalescing("linked zones"):
            return  # the first write takes the band of the moment
        await self._reapply_classification_after_tou_change()

    def linked_setting(self, key: str) -> str:
        """A linked zones choice as stored, normalized (``CONF_LINKED_HOUSE_HEATING`` or an order)."""
        normalize = normalize_house if key == CONF_LINKED_HOUSE_HEATING else normalize_order
        return normalize(self.config.get(key))

    async def async_set_linked_setting(self, key: str, option: str) -> None:
        """Save a linked zones choice for good (its selector) and apply it at once. Never reloads."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id) if self._entry_id else None
        if entry is not None:
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, key: option})
        self.apply_linked_settings({**self.config, key: option})

    def apply_linked_settings(self, data: Mapping[str, Any]) -> bool:
        """Make changed linked zones choices take effect at once (no reload); False when nothing changed."""
        changed = [k for k in LINKED_CHOICE_KEYS if data.get(k) != self.config.get(k)]
        for key in changed:
            if key in data:
                self.config[key] = data[key]
            else:
                self.config.pop(key, None)
        if changed:
            self.check_linked_zones("choice changed")
            self.async_update_listeners()
        return bool(changed)

    def _linked_main(self) -> Any:
        """The main zone this room zone is linked to (Issue #1986) when it is loaded, else None (ordinary zones too)."""
        main_id = linked_zones.main_zone_id(getattr(self, "config", None))
        if main_id is None or main_id == getattr(self, "_entry_id", None):
            return None
        from .zone_registry import get_coordinator  # noqa: PLC0415 - local, like the other zone_registry uses here

        return get_coordinator(self.hass, main_id)

    def families_now(self) -> frozenset[str]:
        """The jobs (``heat`` / ``cool``) this zone's equipment may do now (Issue #1986): not one that is completely
        off, locked out, or that somebody turned off by hand."""
        engine = self.automation_engine
        if engine._manual_override_active and self._current_hvac_mode() == "off":
            return frozenset()
        capability = decide_sync(self, engine._zone_capability)
        return frozenset(f for f, side in (("heat", capability.heat), ("cool", capability.cool)) if side.available)

    def _neighbour_forecast(self, now: datetime) -> linked_zones.NeighbourForecast | None:
        """What a linked room zone's main zone is expected to do (Issue #1986); None for any other zone."""
        try:
            main = self._linked_main()
            if main is None:
                return None
            return linked_zones.forecast(
                now=now,
                reading_f=main.readings.indoor_reading().primary_value,
                path=main.predictions.control_predicted_indoor(),
                rows=self.chart.history.raw_entries(),
                band=main.target_band.schedule,
                can=main.families_now(),
            )
        except Exception:  # noqa: BLE001 - the forecast then leaves the main zone out
            _LOGGER.debug("linked zone forecast failed", exc_info=True)
            return None

    def _zone_log_id(self) -> str:
        """Zone identifier for log lines: the config entry id, else the climate entity (Issue #1233)."""
        return self.zone_label or self.config.get("climate_entity") or "unknown"

    async def _flush_prediction_files(self) -> None:
        """Write the prediction archives and model files once more on unload if they changed. Never raises."""
        try:
            await self.predictions.async_flush()  # Issue #1492: v3's look-ahead archive
            await self.v4.flush()
        except Exception:  # noqa: BLE001 - shutdown must continue
            _LOGGER.warning("v4: could not flush on shutdown", exc_info=True)
        await self.emitter.flush()  # Issue #1775: own try/except; a no-op for a forced-air zone
        if isinstance(self.source_learning, SourceLearningLive):
            await self.source_learning.async_flush()  # Issue #1546 (part 2): own try/except; no-op with one thermostat

    # ------------------------------------------------------------------
    # Issue #1443: the facts the engine's decisions read are passed IN at the decision call. The coordinator owns
    # them, computes one frozen snapshot at the call (engine_facts) and runs the engine call inside it
    # (engine_inputs.decide / decide_sync); the engine keeps nothing. Every coordinator call into an engine method
    # that reaches a decision goes through those (tests/test_engine_state_ownership_static.py enforces it).
    # ------------------------------------------------------------------

    def engine_facts(self, now: datetime) -> EngineFacts:
        """The frozen snapshot of this coordinator's facts for a decision at ``now`` (Issue #1443)."""
        # getattr: test stubs that borrow only this builder
        latches = getattr(getattr(self, "outdoor_air", None), "humid_latches", None)
        dew_point = getattr(getattr(self, "readings", None), "dew_point_fact", None)
        indoor = dew_point(SIGNAL_INDOOR, now) if callable(dew_point) else None
        outdoor = dew_point(SIGNAL_OUTDOOR, now) if callable(dew_point) else None
        return build_engine_facts(
            now,
            hourly_forecast=self.weather.hourly,
            outdoor_history=getattr(self, "_outdoor_temp_history", None),
            tou_av=self.tou.away_window,
            tou_peak=self.tou.peak_at(now),  # Issue #1984: the high-cost period's "during the period" choice
            # Issue #1690: the filtered dew points and the humid latches (no decision reads them yet).
            indoor_dew_point_f=getattr(indoor, "dp_f", None),
            outdoor_dew_point_f=getattr(outdoor, "dp_f", None),
            humid_latches=frozenset(k for k, v in latches.items() if v) if isinstance(latches, dict) else None,
            indoor_dew_point_source=getattr(indoor, "humidity_source", None)
            if getattr(indoor, "known", False)
            else None,
            outdoor_dew_point_source=(
                getattr(outdoor, "humidity_source", None) if getattr(outdoor, "known", False) else None
            ),
            # Issue #1872: the fresh classification's forecast highs (classified before startup coalescing runs).
            day_highs=_classification_day_highs(getattr(self, "_current_classification", None)),
        )

    async def _async_plan_day_for_briefing(self, now: datetime) -> DayClassification | None:
        """The planning step of a briefing send: classify the day, plan it and arm it as the regular cycle does.

        Called by the briefing part (``briefing_live.BriefingLive.send``) inside its zone log scope, after it refused a
        shut-down zone and an already sent briefing. None without a forecast: no briefing is written then.
        """
        # Issue #817 Part 2: reuse the current cycle's classification instead of
        # independently re-fetching forecast + re-running classify_day() when it's
        # fresh enough — this was the source of two back-to-back weather.get_forecasts
        # calls returning different today_high within under a second. "Fresh enough"
        # mirrors this coordinator's own update cadence (self.update_interval, 30 min):
        # anything computed within the current cycle window is the same data the regular
        # _async_update_data_impl() cycle already fetched and applied.
        _fetched_at = self._classification_fetched_at
        _reuse_classification = (
            self._current_classification is not None
            and _fetched_at is not None
            and (dt_util.now() - _fetched_at) < cast(timedelta, self.update_interval)  # always set (30 min)
        )
        if _reuse_classification:
            # _reuse_classification is only true with a classification and a fetch time in hand.
            classification = cast(DayClassification, self._current_classification)
            _LOGGER.debug(
                "Briefing reusing same-cycle classification (fetched %s ago) — skipping forecast re-fetch",
                dt_util.now() - cast(datetime, _fetched_at),
            )
        else:
            forecast = await self.weather.async_snapshot()
            await self.weather.async_refresh_hourly()
            if not forecast:
                return None

            prev_type = self._current_classification.day_type if self._current_classification else None
            classification = classify_day(forecast, previous_day_type=prev_type, **self._classify_kwargs())
            self._current_classification = classification
            self._classification_fetched_at = dt_util.now()
            # Issue #511: also mirrors to automation_engine now (previously this call
            # site didn't — a minor pre-existing gap closed as a side effect of the
            # single-function consolidation).
            self._apply_outdoor_temp(forecast.current_outdoor_temp, record_history=False)

        # Daily incremental solar phase re-fit (Issue #310/#312)
        self.history_fits.daily_solar_fit()

        # The thermal model the decisions and the forecast below read
        self.predictions.refresh_thermal_model_for_briefing(now)
        # Issue #786: refresh TOU schedule state before this executor call, same
        # ordering reason as the main update cycle (tou.resolve()'s
        # docstring) — this path recomputes classification/thermal_model locally above,
        # so re-resolving here keeps the ODE curve's TOU override in sync with them.
        self.tou.resolve()
        # Issue #514: resolve and cache this cycle's target-band schedule, same reason —
        # closes the divergence where this call site previously fell through to
        # _build_predicted_indoor_future()'s own internal (not-identical) band recompute.
        self._resolve_target_band_schedule()

        # Update cached ODE prediction for ceiling guard.
        await self.predictions.async_predict_with_v3(briefing=True)
        await self.predictions.refresh_control_prediction()
        self.window_advice.compute_plan()
        await decide(
            self,
            self.automation_engine.apply_classification,
            classification,
            predicted_indoor=self.predictions.control_predicted_indoor(),
            indoor_temp=self.readings.indoor_temp(),
            nat_vent_cutoff=self.window_advice.cutoff,
            nat_vent_cutoff_already_reached=self.window_advice.cutoff_already_reached,
        )

        # Initialize today's learning record, preserving any counters already accumulated
        # today (e.g. after an HA restart mid-day that fires briefing again). Issue #602:
        # extracted to day_record.ensure() so the regular classification cycle can also
        # call it — this call site is now just the once-daily "make sure it's current" path.
        self.day_record.ensure(classification)

        # Issue #1436 audit: the briefing send is a planning step (it may have re-classified and re-applied the day
        # above); the plan is brought up to date here, and the text below only reads it.
        self.timeline.run("briefing")
        return classification

    async def _async_morning_wakeup(self, now: datetime) -> None:
        """Handle morning wake-up."""
        self._release_held_schedule_times(CONF_WAKE_TIME)  # Issue #890: a bedtime held since today's bedtime
        _indoor_temp = self.readings.indoor_temp()
        await decide(self, self.automation_engine.handle_morning_wakeup, indoor_temp=_indoor_temp)

    async def _async_bedtime(self, now: datetime) -> None:
        """Handle bedtime setback."""
        self._release_held_schedule_times(CONF_SLEEP_TIME)  # Issue #890: a wake-up time held since this morning
        await decide(self, self.automation_engine.handle_bedtime)

    def _peak_arrivals(self) -> PeakArrival:
        """Whether someone came home during a high-cost period (Issue #1984; created on first use)."""
        arrivals = self.__dict__.setdefault("_peak_arrival", PeakArrival())
        return arrivals if isinstance(arrivals, PeakArrival) else PeakArrival()

    async def _async_five_minute_check(self, _now: Any) -> None:
        """What must not wait for the next 30-minute cycle: the early bedtime setback, the overshoot limiter, the zones
        this one is linked with, and the high-cost periods (their bank opens on time, a missed edge is caught). Last, a
        note of which features act now (read only)."""
        await self.emitter.check_early_stop()
        await self.emitter.check_overshoot_limit()
        self.check_linked_zones("5-minute check")  # Issue #1986
        await self.tou.async_check()
        self.feature_watch.check()

    def _resolve_target_band_schedule(self) -> None:
        """Resolve and cache this cycle's target-band schedule (Issue #514) — cached on
        ``target_band.schedule``.

        Mirrors ``tou.resolve()``'s "resolve once early, cache, multiple
        consumers read it later" pattern (Issue #786) — call this at the same point in the
        cycle (immediately after ``tou.resolve()``), before the ODE
        prediction executor call.

        This closes the pre-existing call-site divergence: the main 30-min cycle and the
        daily briefing previously called ``_build_predicted_indoor_future()`` without a
        ``band_schedule=`` argument, silently falling through to that function's internal
        fallback recompute — an independent, not-identical formula (different pre-cool
        trigger-time logic, a dropped ``setback_modifier``, and a differently-filtered timestamp array) than the
        canonical one ``get_chart_data()`` already used for the displayed band. Both the
        main cycle and the briefing now pass ``band_schedule=self.target_band.schedule``
        (cached here) to ``_build_predicted_indoor_future()``, so that fallback is never
        reached by any production caller again — only by direct/standalone tests of
        ``_build_predicted_indoor_future()`` that don't supply ``band_schedule``.

        ``get_chart_data()`` is unaffected by this cache — it continues to compute its own
        band on demand (live ``now``, freshly-fetched ``thermal_model``) via
        ``target_band.build()`` directly, since it must reflect the exact moment a
        chart request arrives, not the last 30-min cycle's snapshot.
        """
        self.occupancy.refresh_restore_hold()  # refresh the loop-side cache the executor path reads
        update_parts(self)  # the band below shows what they plan
        self.target_band.resolve()

    async def _async_end_of_day(self, now: datetime) -> None:
        """Finalize the day's record and reset for tomorrow."""
        await self.day_record.async_close()
        self.briefing.new_day()
        self.day_record.drop_lost_session()
        self.comfort_score.new_day()
        self._outdoor_temp_history.clear()
        self._indoor_temp_history.clear()
        self.weather.new_day()
        # Issue #1337: the hourly forecast is not cleared here. The refetch below replaces it, and if the
        # weather service is down it keeps the still-future hours instead of dropping them at midnight.
        # Issue #540: the soft-start peak is read live from the buffer cleared above (Issue #1443),
        # so a stale "yesterday's peak" can't leak into the new day before the first post-midnight
        # sample arrives.
        # Issue #511: refetch immediately rather than waiting for the next 30-min
        # cycle — otherwise outdoor-temp interpolation has nothing to interpolate
        # against for up to ~30 min after every midnight reset, degrading nightly
        # to the raw (pre-Issue #511) weather attribute with a WARNING each time.
        await self.weather.async_refresh_hourly()

        self.pre_cool.new_day()

        await self._async_save_state()

    def _suppress_during_startup_coalescing(self, description: str) -> bool:
        """Return True (and log why) if the caller should bail due to active startup
        coalescing.

        Issue #321 established this suppression for _async_thermostat_changed; Issue
        #491 generalizes it to every override-detection listener via a single shared
        implementation, so a future new listener can't independently forget it — the
        exact gap that let #491 ship (neither fan listener had this guard).
        """
        if not self._startup_coalesce_active:
            return False
        _LOGGER.debug("Startup coalescing active — suppressing %s", description)
        return True

    async def _async_run_temp_reactive_checks(self) -> None:
        """Single choke point for indoor-temp-reactive checks (Issue #964).

        Resolves indoor once via self.readings.indoor_temp() — the sleep-aware resolver
        that swaps to sleep_indoor_temp_entity during the sleep window — and reuses
        that one value for all three per-tick reactive checks (nat-vent cycling, the
        thermostatic fan backstop, and the comfort-family FSM), replacing three
        independent reads that previously disagreed on source: two of them read the
        raw climate-entity attribute directly instead of the resolved value.

        Two callers: _async_thermostat_changed() (fires on hallway/climate-entity
        ticks) and _async_sleep_indoor_temp_changed() (fires on sleep sensor ticks,
        registered only when sleep_indoor_temp_entity is configured) — see
        async_setup() listener registration. Both need the identical set of checks
        run against whichever source is currently authoritative, so this is shared
        rather than duplicated per listener.
        """
        indoor = self.readings.indoor_temp()
        # Issue #1983: a held backup thermostat may have to start (the room passed its limit); no-op without holds
        await self.sources.async_hold_check("temperature")
        if indoor is None:
            return
        # Issue #1037: indoor reads again — end any blind-fan episode. After a blind stop the
        # engine's backstop is cancelled, so this healthy-reading path is the only thing that
        # can notice the sensor returning. Synchronous no-op when no episode is live.
        self.automation_engine.fan_limits.note_indoor_available(indoor)
        if self.automation_engine.natural_vent.active:
            await decide(
                self,
                self.automation_engine.natural_vent.nat_vent_temperature_check,
                indoor,
                outdoor=self._last_outdoor_temp,
            )
        if self.automation_engine.fan_owner.active or self.automation_engine.natural_vent.active:
            await decide(
                self,
                self.automation_engine.natural_vent.fan_thermostat_check,
                indoor=indoor,
                outdoor=self._last_outdoor_temp,
                trigger="tick",
            )
        await decide(
            self,
            self.automation_engine.heat_or_cool.comfort_family_temperature_check,
            indoor,
            predicted_indoor=self.predictions.control_predicted_indoor(),
        )

    async def _on_sleep_indoor_temp_changed(self, event: Event) -> None:
        """Listener for ``sleep_indoor_temp_entity`` state changes (Issue #964).

        Registered only when a sleep-window indoor sensor is configured (see
        ``async_setup()``) — a plain async listener, same shape as
        ``_async_thermostat_changed()``, which ``async_track_state_change_event``
        awaits directly (no ``@callback`` needed; that's only required for a
        synchronous listener). Gated on ``sleep_sensor_counts()`` (the sleep window AND somebody home,
        Issue #1826) so a bedroom-sensor tick outside it — when it isn't the authoritative source and
        ``readings.indoor_temp()`` would resolve to the primary/hallway sensor anyway —
        doesn't trigger a pointless re-check; the hallway listener
        (``_async_thermostat_changed``) already covers that case.
        """
        self.sensor_health.refresh()  # Issue #1033: before the window gate so exit/recovery are seen
        if not sleep_sensor_counts(_in_sleep_window(dt_util.now(), self.config), self._promise_occupancy()):
            return
        await self._async_run_temp_reactive_checks()
        # Issue #1194 (a): every remote-sensor update is also a check of the outer loop's offset.
        await self._async_remote_offset_tick(event)

    async def _async_remote_offset_tick(self, _now: Any) -> None:
        """1-minute floor under the remote-sensor listener, and the listener's own check (Issue #1194 a).

        The one entry to the outer loop. Issue #1194 (b): silent during the 300 s startup-coalescing window -- the
        window in which an occupant's thermostat change is not detected (Issue #1235, unsupported), so the loop adds no
        writes of its own there. It has no target after a restart anyway (the target is learned from CA's first
        setpoint write), so this only matters when another writer wrote inside the window.
        """
        if self._suppress_during_startup_coalescing("remote offset check"):
            return
        await decide(self, self.automation_engine.steering.remote_offset_check)

    async def _async_overcool_tick(self) -> None:
        """The one entry to the humid-overcool decision (Issue #1694): the 5-minute tick and every hvac_action change.

        Silent during the startup-coalescing window (a restart writes the normal setpoint; overcool is in memory only).
        """
        if getattr(self, "_shut_down", False) is True or self._startup_coalesce_active:
            return
        engine = getattr(self, "automation_engine", None)
        if engine is None or not callable(getattr(getattr(engine, "steering", None), "overcool_check", None)):
            return
        await decide(self, engine.steering.overcool_check)

    @check_after_event(after_thermostat_event)
    @_overcool_after_thermostat_event
    async def _async_thermostat_changed(self, event: Event, *, recheck: bool = False) -> None:
        """Track thermostat changes for learning (detect manual overrides).

        Only the sequence: take the reading in, then ask of the mode, the setpoint and the fan whether an occupant
        changed it. The order matters, because one event counts as one change.

        ``recheck``: the dropped-change re-check (Issue #1603) -- detection only, the real event's bookkeeping ran.
        """
        self._take_in_thermostat_event(event, recheck=recheck)
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not new_state or not old_state:
            return
        self._log_change_provenance(event, old_state, new_state)
        if not recheck:  # Issue #1603: equipment facts of the real event, not repeated by the re-check
            await self._async_track_equipment(event, old_state, new_state)
            if old_state.state == "unavailable" and new_state.state != "unavailable":
                self.automation_engine.resend_after_outage()  # Issue #2173

        # Bug 1 (Issue #321): Suppress override detection during startup coalescing window
        if self._suppress_during_startup_coalescing(f"thermostat override detection for {new_state.state}"):
            return

        await self._async_follow_temperature(old_state, new_state)

        change = self.manual_changes.recognise_own_command(event, old_state, new_state)
        mode_override = await self.manual_changes.async_judge_mode_change(change)

        new_action = new_state.attributes.get("hvac_action", "").lower()
        old_action = old_state.attributes.get("hvac_action", "").lower()
        await self._async_follow_blower(old_state, new_state, old_action, new_action)
        self._clear_fan_flag_after_off(old_state, new_state, recheck=recheck)
        await self._async_chart_thermostat_change(old_state, new_state, old_action, new_action, recheck=recheck)

        # Bug 3 fix: Event-driven sampling for active HVAC observations.
        # The 5-min polling tick (``observations.sample``) can miss short HVAC cycles
        # (<5 min) entirely, leaving active_samples with only the 1 initial sample.
        # With n=1 there are 0 consecutive pairs — OLS cannot run and k_active is never
        # fitted.  Adding a sample here on every thermostat state change (temperature
        # update, attribute change) during an active HVAC session ensures short cycles
        # accumulate enough samples for OLS.
        # Guard: only sample if HVAC is still actively heating/cooling (same phase),
        # and at least 60 seconds have elapsed since the last sample to avoid flooding.
        if not recheck and is_hvac_compressor_active(new_action) and old_action == new_action:
            self.observations.sample_running(new_action)

        fan_turned_off = self.manual_changes.fan_turned_off(old_state, new_state)
        setpoint_override = await self.manual_changes.async_judge_setpoint_change(
            change, fan_turned_off=fan_turned_off, mode_override=mode_override
        )
        self.manual_changes.judge_fan_mode_change(
            change, fan_turned_off=fan_turned_off, mode_override=mode_override, setpoint_override=setpoint_override
        )

    def _take_in_thermostat_event(self, event: Event, *, recheck: bool) -> None:
        """Hand the reading to the recalibration watch, the household promises and the linked zones."""
        # Issue #1676: the recalibration watch sees the new reading before any learning, decision or evidence reads it.
        if not recheck:
            _old = event.data.get("old_state")
            self.recalibration.observe(previous_action=_old.attributes.get("hvac_action") if _old else None)
        # Issue #1128: evidence first, before any early return below (sync, no I/O, never raises).
        if not recheck:
            self.watch.record_reading()
            self._linked_thermostat_changed(event)  # Issue #1986

    def _log_change_provenance(self, event: Event, old_state: Any, new_state: Any) -> None:
        """Log where a change of mode, setpoint or fan mode came from. Nothing decides on it."""
        # Issue #1109: provenance evidence for a disputed thermostat change, DIAGNOSTIC ONLY (D6):
        # nothing below reads it. Logged only when something CA can command changed (mode,
        # setpoint, fan mode), not on every temperature tick. A match is conclusive that the change
        # came from CA's own command; a non-match proves nothing (context often does not propagate).
        if old_state.state != new_state.state or any(
            old_state.attributes.get(_a) != new_state.attributes.get(_a)
            for _a in ("temperature", "target_temp_low", "target_temp_high", "fan_mode")
        ):
            _ev_ctx = getattr(event, "context", None)
            _ev_ctx_id = getattr(_ev_ctx, "id", None)
            _ev_ctx_parent = getattr(_ev_ctx, "parent_id", None)
            try:
                _ctx_matches_ca = self.automation_engine.command_context_matches("climate", _ev_ctx_id, _ev_ctx_parent)
            except TypeError:  # diagnostic only: a clock mix must never abort override detection
                _ctx_matches_ca = None
            _LOGGER.debug(
                "thermostat state change provenance: %s -> %s event_context_id=%s"
                " event_context_parent_id=%s event_context_user_id=%s context_matches_ca=%s",
                old_state.state,
                new_state.state,
                _ev_ctx_id,
                _ev_ctx_parent,
                getattr(_ev_ctx, "user_id", None),
                _ctx_matches_ca,
            )

    async def _async_track_equipment(self, event: Event, old_state: Any, new_state: Any) -> None:
        """Note every start and stop of the equipment: the stall alert, the thermostat's swing and the runtime."""
        # Issue #1048 change 9: remember when heating/cooling equipment was last seen active
        # (per direction) for the comfort stall alert. Before any early return so a short
        # cycle between two 30-min coordinator updates is never missed.
        self.day_record.note_equipment_activity(
            new_state.attributes.get("hvac_action"), old_state.attributes.get("hvac_action")
        )

        # Issue #1234: sample the thermostat's own hysteresis at each REAL hvac_action edge. Before any
        # early return (like the equipment-activity stamp) so a short cycle is never missed; never raises.
        await self.swing.async_note_edges(old_state, new_state)

        # Issue #1286: HVAC runtime/session edges are equipment facts, not occupant changes, so they are tracked
        # before the startup-coalescing return (which exists to suppress override detection only, #321). A
        # restart mid-run used to miss a stop inside the ~300 s window and kept counting runtime (and sampling
        # the heat/cool observation) for idle equipment; a start inside it was not counted until coalescing
        # ended.
        await self.day_record.async_follow_run(old_state, new_state, entity=event.data.get("entity_id"))

    async def _async_follow_temperature(self, old_state: Any, new_state: Any) -> None:
        """Let the fan, the natural ventilation and the comfort check react to a new indoor temperature."""
        # Issue #1033: climate_fallback zones have no indoor listener — feed the health funnel here.
        if self.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK) == TEMP_SOURCE_CLIMATE_FALLBACK:
            self.sensor_health.refresh()

        # Bug 3 (Issue #321) / Issue #327 / Issue #858, consolidated by Issue #964:
        # per-temperature-tick re-evaluation of nat-vent cycling, thermostatic fan
        # backstop, and comfort-family FSM. All three used to independently decide
        # whether to fire off the same "did current_temperature change" dirty-check,
        # but only natural_vent.fan_thermostat_check() resolved the actual value through the
        # sleep-aware readings.indoor_temp() (which swaps to sleep_indoor_temp_entity
        # during the sleep window) — natural_vent.nat_vent_temperature_check() and
        # heat_or_cool.comfort_family_temperature_check() each read the raw climate-entity
        # attribute directly, so on any install with a sleep sensor configured they
        # were making sleep-window decisions against the hallway thermostat's
        # reading instead of the bedroom's. Raw attrs are still used here ONLY for
        # the "did it change" check, which is unit-agnostic (equality, not a
        # comparison against an internal-°F value) — the resolved value used by all
        # three checks now comes from the single _async_run_temp_reactive_checks()
        # choke point instead.
        _new_temp_attr = new_state.attributes.get("current_temperature")
        _old_temp_attr = old_state.attributes.get("current_temperature")
        if _new_temp_attr is not None and _new_temp_attr != _old_temp_attr:
            await self._async_run_temp_reactive_checks()

    async def _async_follow_blower(self, old_state: Any, new_state: Any, old_action: str, new_action: str) -> None:
        """A thermostat fan that starts or stops by itself: note it, and give a fan without an owner one."""
        # Issue #347: Post-startup reconcile for thermostat-autonomous fan-on.
        # When hvac_action transitions to "fan" (e.g. thermostat fan-circulation between
        # AC cycles) outside the startup coalesce window, and CA does not own the fan,
        # enforce the invariant: a running fan always has an explicit owner — adopt as
        # nat-vent or turn off, never indefinite limbo.
        # Guard: skip if fan_mode also changed in this same event — that signals a
        # user action whose override detection runs in the §9b block below (line ~3004).
        _old_fan_mode_347 = old_state.attributes.get("fan_mode", "")
        _new_fan_mode_347 = new_state.attributes.get("fan_mode", "")
        _ae_347 = self.automation_engine
        _fan_ctl_347 = fan_control_enabled(self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED))
        self._note_blower_edge(_ae_347, old_action, new_action, fan_controlled=_fan_ctl_347)
        if (
            _fan_ctl_347
            and old_action != "fan"
            and new_action == "fan"
            and _old_fan_mode_347 == _new_fan_mode_347
            and not _ae_347.fan_owner.active
            and not _ae_347.natural_vent.active
            and not _ae_347.fan_owner.override_active
            # Issue #417: every sibling race-sensitive check in this file (e.g. lines
            # ~2875, ~2916, ~2939, ~3225, ~3300, and fan_remote.async_remote_changed() ~4106,
            # added for Issue #567) guards against CA's own in-flight fan commands with
            # these two checks — this was the one place that didn't, letting a CA-issued
            # nat-vent cycle-on transiently look "unowned" to this listener before
            # fan_owner.activate()'s flags settle.
            and not _ae_347.fan_owner.command_pending
            and not self.fan.is_recent_command(threshold_seconds=30.0)
        ):
            _LOGGER.info(
                "hvac_action transitioned to fan while CA does not own fan — "
                "trigger=post_startup_reconcile old_action=%s",
                old_action,
            )
            # Issue #618: old_action in ("cooling", "heating") -> "fan" is the thermostat's own
            # normal post-compressor blower phase, not an out-of-band fan appearance — never let
            # the reconcile below force HVAC off because of it (2026-08-10 incident: this exact
            # transition force-cancelled AC that had started cooling 5 minutes earlier).
            # Issue #1512 reopened (mirror of #618): the overrun can also arrive as heating/cooling -> idle -> fan
            # (Ecobee: the blower restarts about 1 s after the stop), which is the same post-run blower phase.
            _recent_hvac_session_ended_618 = (
                is_hvac_compressor_active(old_action) or self.day_record.blower_overrun_recent()
            )
            if (
                not _recent_hvac_session_ended_618
                and is_blower_only(new_action, new_state.state)
                and self.thermostat.reports_runs()
            ):
                # Issue #1535 (mirror of #1534 on the lead-in side): on a thermostat that reports its burner /
                # compressor, ``idle -> fan`` in a heat/cool mode may be the blower's lead-in before a run. Wait
                # BLOWER_LEAD_IN_DEFER_S: a run starting meanwhile makes it the run's blower (never adopted); a fan
                # still running alone then is reconciled as before (a genuine schedule / outside fan).
                self.fan.defer_blower_reconcile(dt_util.now().timestamp())
            else:
                await self.fan.async_reconcile_blower(
                    _new_fan_mode_347,
                    new_action,
                    recent_hvac_session_ended=_recent_hvac_session_ended_618,
                    # the blower phase right after a run (heating -> fan, or the Ecobee's idle -> fan 1 s later)
                    thermostat_blower_phase=_recent_hvac_session_ended_618,
                )

    def _note_blower_edge(
        self, engine: AutomationEngine, old_action: str, new_action: str, *, fan_controlled: bool
    ) -> None:
        """Note why the thermostat's fan started, or that it stopped."""
        if old_action != "fan" and new_action == "fan":
            engine.fan_owner.note_observed_fan_origin(
                "post_heat_tail"
                if old_action in ("heating", "cooling") or self.day_record.blower_overrun_recent()
                else "thermostat_schedule"
                if old_action in ("idle", "off", "")
                else "unknown"
            )
        elif old_action == "fan" and new_action != "fan":
            engine.fan_owner.note_observed_fan_stopped()
        if not fan_controlled:
            # No fan configured: the thermostat's blower is not CA's to adopt or reconcile — log the edge only.
            if old_action != "fan" and new_action == "fan":
                _LOGGER.info("HVAC fan started outside CA control (fan_mode=disabled)")
                engine.fan_owner.note_observed_fan_started()
            elif old_action == "fan" and new_action != "fan":
                _LOGGER.info("HVAC fan stopped outside CA control (fan_mode=disabled)")
        elif (
            old_action == "fan"
            and new_action != "fan"
            and not engine.fan_owner.active
            and not engine.natural_vent.active
            and not engine.fan_owner.override_active
            and not self.fan.is_recent_command(threshold_seconds=30.0)
        ):
            _LOGGER.info("HVAC fan stopped outside CA control (thermostat schedule)")

    def _clear_fan_flag_after_off(self, old_state: Any, new_state: Any, *, recheck: bool) -> None:
        """The thermostat was switched off, so its fan no longer runs for Climate Advisor."""
        # If thermostat is now fully off, clear any stale HVAC-based fan active flag (#89).
        # Only applies to HVAC/Both fan modes — whole-house fans run independently.
        # Natural ventilation and the economizer intentionally run the blower with hvac_mode=off — do not clear.
        # Issue #1705: only a real change to Off. An off -> off event (the echo of CA's own fan_mode write while
        # paused, or any later poll) is not one; clearing on it dropped the economizer's blower flag, so the
        # untracked-fan backstop stopped the blower 5 min later. CA's own Off still counts: outside nat-vent and the
        # economizer (exempt below) _set_hvac_mode("off") itself sets fan_mode auto, so the blower is stopped.
        ae = self.automation_engine
        if (
            not recheck
            and new_state.state == "off"
            and old_state.state != "off"
            and ae.fan_owner.active
            and not ae.fan_owner.override_active
        ):
            _fan_mode = ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
            if (
                _fan_mode in (FAN_MODE_HVAC, FAN_MODE_BOTH)
                and not ae.natural_vent.active
                and not ae.window_cooling.session_active
            ):
                _LOGGER.warning("Thermostat set to off while HVAC fan was marked active — clearing stale fan state")
                ae.fan_owner.clear_stale_hvac_fan_flag()

    async def _async_chart_thermostat_change(
        self, old_state: Any, new_state: Any, old_action: str, new_action: str, *, recheck: bool
    ) -> None:
        """Draw the start or end of a run, or Climate Advisor's own small setpoint step, on the chart."""
        # Chart_log: event-driven write when hvac_action transitions in/out of heating/cooling.
        # 30-minute polling can miss short cycles entirely — this captures the start and end
        # edge of every real heating/cooling event regardless of when the next poll fires.
        _was_chart_active = is_hvac_compressor_active(old_action)
        _is_chart_active = is_hvac_compressor_active(new_action)
        if _was_chart_active != _is_chart_active:
            await self.chart.add_thermostat_row(new_action, event="hvac_action_change")
        elif (
            not recheck
            and old_state.attributes.get("temperature") != new_state.attributes.get("temperature")
            and new_state.attributes.get("temperature") is not None
            and _is_own_setpoint_echo(self, new_state)
        ):
            # Issue #1694 (plan #1507 H3): the thermostat now reports a setpoint CA commanded with ONLY the humid-
            # overcool term changed (engage, step, restore). v4 learns the commanded setpoint from chart_log
            # ``setpoint``, which otherwise refreshes only on 30-minute and edge rows; this row records it AFTER the
            # echo. Never with the option off, so every other install's chart log is unchanged (review W3A-B B1).
            await self.chart.add_thermostat_row(new_action, event="setpoint_change")

    async def _async_reassert_setpoint_after_fan_off(self, reason: str = "fan-off echo") -> None:
        """Re-assert CA's intended setpoint after an ecobee fan-off echo (Issue #359 Fix A).

        Ecobee simultaneously restores its comfort-program setpoint when the user turns the fan
        off.  We wait 5 s for the thermostat to settle, then push CA's current classification
        back so the comfort-program setpoint does not win.
        """
        await asyncio.sleep(5)
        await self._async_reassert_setpoint_now(reason)

    async def _async_reassert_setpoint_now(self, reason: str) -> None:
        """The re-assertion itself, with the 5 s settle already waited by the caller (Issue #1215)."""
        try:
            classification = self._current_classification
            if classification is None:
                _LOGGER.warning("Setpoint re-assertion after fan-off: no current classification — skipping")
                return
            await decide(
                self,
                self.automation_engine.apply_classification,
                classification,
                predicted_indoor=self.predictions.control_predicted_indoor(),
                indoor_temp=self.readings.indoor_temp(),
                nat_vent_cutoff=self.window_advice.cutoff,
                nat_vent_cutoff_already_reached=self.window_advice.cutoff_already_reached,
            )
            _LOGGER.info(
                "Setpoint re-asserted after %s: reasserted day_type=%s hvac_mode=%s",
                reason,
                classification.day_type,
                classification.hvac_mode,
            )
        except Exception:
            _LOGGER.warning(
                "Setpoint re-assertion after fan-off failed — thermostat left as-is",
                exc_info=True,
            )

    def _promise_occupancy(self) -> str | None:
        """The occupancy mode Climate Advisor acts on now, for the comfort-kept promise (Issues #1411/#1412).

        The engine's mode (what the setpoint-writing handlers use; the coordinator sets it first), else the
        coordinator's own; None when neither is known.
        """
        mode = getattr(getattr(self, "automation_engine", None), "_occupancy_mode", None)
        if not isinstance(mode, str):
            mode = getattr(self, "_occupancy_mode", None)
        return mode if isinstance(mode, str) and mode else None

    def _notify_in_background(
        self, title: str | i18n.Msg, message: str | i18n.Msg, notification_type: str, *, email: bool = True
    ) -> None:
        """Fire-and-forget owner notification (Issue #1050, change 26).

        ``title``/``message`` are a ``str`` or an ``i18n.Msg``; ``AutomationEngine._notify`` renders a ``Msg`` at send
        time in ``hass.config.language`` (Issue #1341), so nothing is rendered (or frozen in a language) here.

        The one place the coordinator sends an alert without awaiting it: a task, so a notify
        failure can never abort the update cycle that detected the problem (logged as a WARNING
        instead). ``email=False`` skips the email channel for this alert (push still follows
        its per-event preference). No-op before the automation engine exists.
        """
        engine: AutomationEngine | None = self.automation_engine  # None on a partially built coordinator (tests)
        if engine is None:
            return

        async def _send() -> None:
            try:
                if email:
                    await engine._notify(message, title, notification_type=notification_type)
                else:
                    await engine._notify(message, title, notification_type=notification_type, email=False)
            except Exception:
                _LOGGER.warning(
                    "Background notification failed: type=%s title=%s",
                    notification_type,
                    i18n.render_en(title),
                    exc_info=True,
                )

        self.hass.async_create_task(_send())

    def _should_run_regular_cycle_nat_vent_check(self) -> bool:
        """Whether the regular-cycle ``natural_vent.check_natural_vent_conditions()`` call should fire now.

        Issue #670: same bug class as #627 above, a different call site. This check can
        activate real hardware (the WHF) and had no ``_startup_coalesce_active`` gate at
        all — unlike every sibling override-detection check in this file. HA-restart-
        triggered extra coordinator refreshes (fan-state listener churn) gave this
        ungated call multiple chances to activate nat-vent for real before
        ``_do_startup_coalesce()``'s ``fan_owner.reconcile()`` — the single-shot,
        purpose-built startup-reconciliation mechanism (#321/#327) — had run, so the
        reconciliation's own decision arrived minutes late and against a fan state it
        never actually chose. Extracted to its own method so this exact predicate can be
        unit tested directly, matching ``fan.should_run_backstop``'s pattern.
        """
        return self.openings.any_open() and not self._suppress_during_startup_coalescing(
            "check_natural_vent_conditions (regular cycle)"
        )

    def _should_run_regular_cycle_window_cooling_check(self) -> bool:
        """Whether the regular-cycle ``window_cooling.check()`` call should fire now.

        Issue #670: sibling gap to ``_should_run_regular_cycle_nat_vent_check`` above, same
        file, same missing gate, same fix. This check can command real AC and was never
        observed live only because it's independently gated to ``day_type == "hot"`` — the
        gap is real, just not yet triggered on a warm day.
        """
        return bool(self.day_record.record) and not self._suppress_during_startup_coalescing(
            "check_window_cooling_opportunity (regular cycle)"
        )

    def _should_run_regular_cycle_apply_classification(self) -> bool:
        """Whether the regular-cycle ``apply_classification()`` call should fire now.

        Issue #978: third instance of the same bug class as #627/#670 above — a regular-cycle
        call with no ``_startup_coalesce_active`` gate, racing the purpose-built startup-
        reconciliation mechanism (``_do_startup_coalesce()``, #321/#327), which re-derives
        ``_paused_by_door`` from live sensor state 5 minutes after restart. Confirmed live: a
        restart clears ``_paused_by_door`` (clean slate, #263/#327); a regular cycle fired
        ~90s later and reached ``apply_classification()`` unguarded, while a monitored window
        was genuinely still open during a planned window-open period (so
        ``_sync_paused_by_door_with_live_sensors()``'s planned-window exemption declined to
        re-latch the flag). With no gate here, that cycle reached ``_apply_comfort_band()``'s
        choke-point guard (#629) — which correctly refused to arm, but noisily, 3+ minutes
        before ``_do_startup_coalesce()`` would have quietly reached the same outcome.
        ``_coalesce_already_classified`` (the existing guard at this call site, #591) only
        covers the narrower case of the coalesce path having already classified *this exact
        cycle* — it does nothing for the cycles before the coalesce timer fires at all.
        """
        return not self._suppress_during_startup_coalescing("apply_classification (regular cycle)")

    # ------------------------------------------------------------------
    # Issue #1233 - coast overshoot (peak after heat-off / trough after cool-off)
    # ------------------------------------------------------------------

    _split_msg_fields = staticmethod(split_msg_fields)

    def _emit_event(self, event_type: str, data: dict) -> None:
        """Append a timestamped event to the in-memory event log ring buffer (Issue #76)."""
        data = split_msg_fields(data)
        _now = dt_util.now()
        entry: dict[str, Any] = {"time": _now.isoformat(), "type": event_type, **data}
        # Normalize alternate temp field names used by automation events
        for _src in ("indoor_temp", "indoor"):
            if _src in entry:
                entry.setdefault("indoor_f", entry[_src])
                break
        for _src in ("outdoor_temp", "outdoor"):
            if _src in entry:
                entry.setdefault("outdoor_f", entry[_src])
                break
        if getattr(self, "config", None):
            entry.setdefault("indoor_f", self.readings.indoor_temp())
            entry.setdefault("outdoor_f", getattr(self, "_last_outdoor_temp", None))
        if event_type == "incident_detected" and entry.get("incident_class") == "grace_churn":
            entry["last_fan_event"] = next(
                (
                    {"type": e.get("type"), "time": e.get("time")}
                    for e in reversed(self._event_log)
                    if str(e.get("type", "")).startswith("fan_")
                ),
                None,
            )
        self._event_log.append(entry)
        self._event_log = _prune_event_log(self._event_log, _now)
        self.timeline.note_event(event_type)
        # Issue #1128: CA's declared lifecycle words feed promise 4 (and promise 7's exclusions).
        self.watch.record_event(_now, event_type, data)

        self.pre_cool.follow_natural_vent()

    def _comfort_score_bank_bands(self, now: datetime | None = None) -> tuple[tuple[float, float], ...] | None:
        """The ranges the Comfort Score judges against while a time-of-use bank owns the thermostat (Issue #1407).

        Decision C22 (reversible): ``(hold, schedule band)``, and a minute counts only when indoor is outside BOTH
        (and past the thermostat's swing for each). The hold is what the thermostat is told (``tou_bank_band()``:
        pre-cool [min(floor, target), target], pre-heat [target, max(ceiling, target)]); the schedule band is the
        home / sleep / Away / Vacation band (``AutomationEngine._resolved_comfort_band()``). Occupant: a pre-cool
        pulling the house from 74 F toward 68 F is inside the 68-76 F comfort range, so the person is comfortable and
        those minutes must not count against the comfort score; a house outside both is a real miss. The
        cached chart band keeps the #786 shape for a bank (the target on the opposite edge: an Away pre-heat to 63 F
        reads 60-63), which counted a house above an Away pre-heat target as uncomfortable.

        Reads the CONTROL source ``tou.bank_in_force()`` (never the display resolver). None outside a bank (a
        deferred bank included) or on any fault: the caller keeps ``ComfortScoreLive._band_now()``. Score only.
        """
        try:
            res = self.tou.bank_in_force(now if now is not None else dt_util.now())
            c = getattr(self, "_current_classification", None)
            ae = self.automation_engine
            if res is None or c is None or ae is None:
                return None
            schedule = decide_sync(self, ae._resolved_comfort_band, c)
            hold = tou_bank_band(schedule, float(res.target), str(res.mode))
            return (float(hold.floor), float(hold.ceiling)), (float(schedule.floor), float(schedule.ceiling))
        except Exception:  # noqa: BLE001 - a score read must never break the update cycle
            _LOGGER.debug("Comfort Score bank bands unavailable; using the cached band", exc_info=True)
            return None

    def _thermostat_hvac_mode(self) -> str | None:
        """The climate entity's current hvac mode (its state string), or None when unknown."""
        ae: AutomationEngine | None = self.automation_engine  # None on a partially built coordinator (tests)
        if ae is None:
            return None
        state = self.hass.states.get(ae.climate_entity)
        mode = getattr(state, "state", None)
        return mode if isinstance(mode, str) else None

    def _outdoor_direction_ok(
        self,
        outdoor: float | None,
        indoor: float | None,
        comfort_heat: float,
        comfort_cool: float,
        *,
        humid: Any = _READ_HUMID,
    ) -> bool:
        """The ONE live "does outside air move the house the right way?" rule for advice (Issue #1276).

        ``temperature.outdoor_direction_ok`` plus the thermostat's own swing at a band edge it holds: a house at
        (or within one heat swing above) its floor with the heat side held is treated like a house below it, so
        cooler air is not "helping" -- it would only start the heat (mirror: warmer air near the ceiling with
        the cool side held). A door/window pause holds the thermostat Off on Climate Advisor's behalf, so the
        mode the pause interrupted stands in for the live Off. Used by every branch of the Next User Action card,
        so its advice cannot disagree with itself. The live windows gate (``window_advice.apply_outdoor_gate``) keeps
        the plain band rule: clearing ``windows_recommended`` also ends the planned-window period and drops the
        morning "Open windows at" plan, a control change that is the owner's call (Issue #1276).
        """
        ae = getattr(self, "automation_engine", None)  # partially built coordinators in tests
        mode = self._thermostat_hvac_mode() if ae is not None and getattr(self, "hass", None) is not None else None
        if mode == "off" and ae is not None and ae._paused_by_door and ae._pre_pause_mode:
            mode = ae._pre_pause_mode
        swing_heat, swing_cool = self.swing.learned()
        ok = outdoor_direction_ok_for_thermostat(
            outdoor,
            indoor,
            comfort_heat,
            comfort_cool,
            thermostat_mode=mode,
            swing_heat_f=swing_heat,
            swing_cool_f=swing_cool,
        )
        # Issue #1692: humid outdoor air does not help the house, whatever its temperature (the fan starts read the
        # same verdict). The surfaces word it as "humid outside" (``CardLive.humid_dp_f``). ``humid``: the blocking
        # verdict the caller already read this pass (None = not blocking).
        if ok and (self.outdoor_air.humid_blocks() if humid is _READ_HUMID else humid) is not None:
            return False
        if ok and self.outdoor_air.blocked():
            return False  # Issue #1867: outdoor air the user marked not suitable never helps either
        return ok

    @property
    def current_classification(self) -> DayClassification | None:
        """Return the current day classification."""
        return self._current_classification

    async def _persist_shutdown_diagnostics(self, *, kind: str) -> None:
        """Persist restart-cause diagnostics (Issue #403/#413).

        ``kind`` (Issue #1110) records which path is shutting down: ``"unload"`` from
        async_shutdown() (zone reload / repair / entry removal) or ``"ha_stop"`` from the
        EVENT_HOMEASSISTANT_STOP listener, so the next restore can tell a zone reload from
        an HA restart.

        Shared by async_shutdown() (fires on config-entry unload/reload) and the
        EVENT_HOMEASSISTANT_STOP listener registered in async_setup() (fires on a real
        HA restart/deploy, which does NOT call async_unload_entry). Both paths must
        write these fields for the restart-cause classifier in async_restore_state()
        to work on the restarts that actually happen in practice.

        Issue #911: wrapped here (rather than at a registration site, like the other
        callback-based gaps this issue fixed) because this method has two callers and
        only one of them (the EVENT_HOMEASSISTANT_STOP listener) is a registered
        callback — async_shutdown() calls it directly from HA's config-entry-unload
        flow, so wrapping the shared method body is the single choke point that
        covers both.
        """
        with log_capture.zone_scope(self.zone_label):
            self.learning._state.clean_shutdown = True
            self.learning._state.last_shutdown_version = VERSION
            self.learning._state.user_initiated_restart = self._user_initiated_shutdown
            self.learning._state.last_shutdown_kind = kind
            await self._executor_job(self.learning.save_state)
            _LOGGER.info(
                "Shutdown diagnostics persisted: version=%s user_initiated=%s kind=%s",
                VERSION,
                self._user_initiated_shutdown,
                kind,
            )

    def _async_homeassistant_stop(self, _event: Event) -> None:
        """EVENT_HOMEASSISTANT_STOP: stop acting, then persist the restart-cause diagnostics.

        Issue #1183: HA keeps firing state changes while it unloads integrations, and each
        device going unavailable used to start a full update cycle (a false "entities aren't
        responding" alert, a thermostat command that failed with "Connection lost"). Setting
        ``_ha_stopping`` on this coordinator and its engine makes every refusal site of the
        #1102 latch (update cycle, wrapped timers/listeners, commands, notifications) skip.
        The diagnostics write is not latched and still runs.
        """
        self._ha_stopping = True
        self.occupancy.cancel_confirmation()  # Issue #1739: a pending occupancy change is not applied while stopping
        self._perf_stop()
        engine = getattr(self, "automation_engine", None)
        if engine is not None:
            engine.mark_ha_stopping()
        _LOGGER.info(
            "Home Assistant is stopping: Climate Advisor stops commanding and notifying (instance %s)",
            _instance_tag(self),
        )
        self.hass.async_create_task(self._persist_on_ha_stop())

    async def _persist_on_ha_stop(self) -> None:
        """The EVENT_HOMEASSISTANT_STOP write task: everything ``async_shutdown`` saves, for a real restart.

        HA unloads config entries only on a reload or removal, never on a restart, so ``async_shutdown`` does not run
        on a deploy, an update or a manual restart (63 ``ha_stop`` shutdowns against 2 ``unload`` on 2026-11-07).
        Whatever was saved only there was lost on every restart (Issue #1438 audit):

        * the minutes of a heating, cooling or fan-only run in progress (Issue #1434): flushed into today's record and
          the state file saved, so the run's pre-restart minutes reach today's runtime;
        * chart-log event rows (classification change, occupancy, override) appended since the last 30-minute save;
        * the v4 archive and model file, written at most hourly (Issue #1423);
        * the restart-cause diagnostics (Issue #413).

        Idempotent with ``async_shutdown``: the runtime flush resets the on-since time to now, so a later flush adds
        only the seconds since; the saves are atomic rewrites of the same state. Each step is guarded on its own, so
        one failure cannot stop the others or raise into HA's stop."""
        self.cycles.cancel_refit()  # Issue #1722: a worker refit holds the cycle lock the cycle save below waits on
        self.v4.cancel_fit()  # Issue #1722: a v4 fit or replay worker is killed now, not left to HA's final cancel
        steps: list[tuple[str, Any]] = [
            ("runtime and state", self._persist_runtime_and_state),
            ("chart log", self.chart.persist),
            ("heat/cool cycles", self.cycles.persist),
            ("v4 archive", self._flush_prediction_files),
            ("diagnostics", functools.partial(self._persist_shutdown_diagnostics, kind=SHUTDOWN_KIND_HA_STOP)),
        ]
        for label, step in steps:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - HA is stopping; save what can be saved
                _LOGGER.warning("Home Assistant stop: could not save the %s", label, exc_info=True)

    async def _persist_runtime_and_state(self) -> None:
        """Flush the active session's runtime into today's record, then save the state file (Issue #1434)."""
        self.day_record.flush_runtime(self.day_record.session_mode)
        if self.runtime_today is not None:
            self.runtime_today.step_fan()  # Issue #2066
        await self._async_save_state()

    async def async_shutdown(self) -> None:
        """Tear this instance down for good (Issue #1102: latched, idempotent).

        HA calls this twice on every unload: from async_unload_entry(), then again from
        the entry's on_unload callbacks (DataUpdateCoordinator registers async_shutdown
        there; config_entry comes from the setup ContextVar). The second call must be a
        no-op: by then cleanup() has wiped the engine's grace state, and saving again
        would overwrite the fan-off grace the first save kept (N4).

        Order: put the plain setpoint back if CA's command adjustment is on the thermostat
        (``_release_command_adjustments``; not on a Home Assistant stop, review FINAL-B F1), latch
        this coordinator, latch the engine (so nothing commands during the awaited saves), HA's
        base shutdown (no further refreshes), saves, release every timer/listener, engine cleanup.
        The release and cleanup run in a ``finally``, so a save that raises cannot leave timers or
        listeners behind.

        Partial-initialisation safety holds once ``__init__`` has completed (e.g. HA shuts
        the coordinator down after async_restore_state/async_setup failed). A failure
        inside ``__init__`` after ``super().__init__`` (which already registered this
        method on the entry's on_unload) is NOT covered — follow-up J.
        """
        if getattr(self, "_shut_down", False) is True:
            _LOGGER.debug("async_shutdown: instance %s already shut down — no-op", _instance_tag(self))
            return
        # Review FINAL-B F1: unloading this zone (removal, disable, reload) during an overcool or bedroom-offset night
        # puts the plain setpoint back, as switching automation off does, before the latch below stops every write.
        # A Home Assistant stop has already refused commands (``_ha_stopping``): nothing is written then; the start-up
        # plan writes the plain target after the restart.
        if getattr(self, "_ha_stopping", False) is not True:
            await self._release_command_adjustments("unload")
        self._shut_down = True
        self.cycles.cancel_refit()  # before ``cycles.persist`` waits on the cycle lock the refit holds
        engine = getattr(self, "automation_engine", None)
        if engine is not None:
            engine.latch_shutdown()
        _LOGGER.info("Climate Advisor v%s shutting down (instance %s)", VERSION, _instance_tag(self))
        await super().async_shutdown()

        try:
            # Restart-cause diagnostics (Issue #403): mark this as a clean shutdown so the
            # next startup can distinguish a routine restart from a crash.
            await self._persist_shutdown_diagnostics(kind=SHUTDOWN_KIND_UNLOAD)

            # Flush any accumulated runtime (heat/cool or fan_only) and save state before
            # cleanup. Issue #912: flush_runtime() replaces the old unconditional
            # flush_hvac_runtime() so an in-progress fan_only session isn't lost on shutdown.
            await self._persist_runtime_and_state()
            await self.chart.persist()  # Issue #1438: event rows since the last 30-minute save
            await self.cycles.persist()  # Issue #1512: the open cycle's pre-restart part
            await self._flush_prediction_files()
        finally:
            # Issue #1102: release always runs, even if a save above raised.
            if self.awake is not None:
                self.awake.unload()  # Issue #2008
            self.linked_group.stop()  # Issue #1986
            stop_parts(self)
            self._perf_stop()  # Issue #1730: the loop-lag probe's reference (the last zone cancels it)

            # Issue #1102: release the timers/listeners that used to outlive an unload
            # (F3 occupancy listeners, F4 fan-remote burst, F5 pre-cool trigger; F1/F2/F8
            # handles are in _unsub_listeners below).
            self._comfort_period_watch.stop()  # Issue #2004

            for unsub in self._unsub_listeners:
                unsub()
            self._unsub_listeners.clear()
            if engine is not None:
                engine.cleanup()


def _classification_day_highs(c: Any) -> tuple[float | None, ...]:
    """Today's and tomorrow's forecast highs from a day classification (Issue #1872), or () with none."""
    if c is None:
        return ()
    return (getattr(c, "today_high", None), getattr(c, "tomorrow_high", None))


def _is_own_setpoint_echo(self: Any, new_state: Any) -> bool:
    """The thermostat reports CA's own write that changed only the humid-overcool term (Issue #1694) or the overshoot
    limiter's term (Issue #1956); stub-safe."""
    engine = getattr(self, "automation_engine", None)
    check = getattr(getattr(engine, "steering", None), "overcool_adjustment_echo", None)
    if not callable(check):
        return False
    try:
        return check(self.readings.setpoint_in_state(new_state, str(getattr(new_state, "state", "")))) is True
    except Exception:  # noqa: BLE001 - a chart row must never break the listener
        return False


# Issue #1336: the install-wide AI client. Module functions (not methods) so partially built test
# coordinators that bind only async_restore_state() still run them.
def _shared_ai_store(coord: Any) -> dict[str, Any] | None:
    """``hass.data[AI_SHARED_DATA_KEY]`` (created empty when absent), or None without a real hass.data dict."""
    data = getattr(getattr(coord, "hass", None), "data", None)
    if not isinstance(data, dict):
        return None
    store = data.setdefault(AI_SHARED_DATA_KEY, {})
    return store if isinstance(store, dict) else None


async def _async_attach_shared_ai_client(coord: Any, ai_client_config: dict[str, Any]) -> None:
    """Use the install-wide AI client, creating it on the first zone with AI configured (Issue #1336).

    Every zone's entry holds the same AI values (ai_settings_sync), so a later zone's setup or reload just
    refreshes the shared client's config with its own entry data. The circuit breaker and daily limits are
    therefore install-wide; each investigation still sends only this zone's context and saves to this
    zone's report history. Without a real ``hass.data`` dict (partial test coordinators) the client is this
    zone's own, as before.
    """
    from .ai_client import AIClient as _AIClient

    store = _shared_ai_store(coord)
    client = store.get("client") if store is not None else None
    if client is None:
        client = _AIClient(ai_client_config)
        if store is not None:
            store["client"] = client
            if coord.ai_skills is not None:
                store["skills"] = coord.ai_skills
        _LOGGER.info(
            "AI subsystem initialized — AI Task entity: %s", ai_client_config.get("ai_task_entity") or "preferred"
        )
    else:
        client.update_config(ai_client_config)
        _LOGGER.info("AI subsystem attached to the shared client")
    if store is not None:
        if store.get("skills") is None and coord.ai_skills is not None:
            store["skills"] = coord.ai_skills
        coord.ai_skills = store.get("skills") or coord.ai_skills
    client.hass = coord.hass
    coord.ai_client = client


def _refresh_shared_ai_client_config(coord: Any) -> None:
    """A zone set up with AI not configured still refreshes the shared client's settings (Issue #1336).

    All zones hold the same AI values, so this zone's "AI off" is the install's: the shared client then
    reports ``disabled`` until the zones that still use it reload with the new values.
    """
    data = getattr(getattr(coord, "hass", None), "data", None)
    store = data.get(AI_SHARED_DATA_KEY) if isinstance(data, dict) else None
    client = store.get("client") if isinstance(store, dict) else None
    if client is not None:
        client.update_config(dict(coord.config))
