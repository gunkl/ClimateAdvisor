"""Data coordinator for Climate Advisor.

The coordinator is the central brain. It runs on a schedule, pulls forecast
data, classifies the day, triggers automations, sends briefings, and feeds
data to the learning engine.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import functools
import hashlib
import logging
import math
import statistics
import threading
from collections.abc import Callable, Coroutine, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import cached_property
from pathlib import Path
from time import monotonic as _monotonic
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast

if TYPE_CHECKING:
    from .ai_skills import AISkillRegistry
    from .claude_api import ClaudeAPIClient

from homeassistant.const import EVENT_CALL_SERVICE, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.issue_registry import EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, EventIssueRegistryUpdatedData
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import emitter_limiter as el
from . import (
    forecast_source,
    i18n,
    linked_group_live,  # Issue #1986
    linked_zones,  # Issue #1986
    log_capture,
    prediction_engines,
    process_offload,
    self_measure,
    window_span,
)
from . import ventilation as vent_input  # Issue #1914
from . import zone_capability as zc
from .ai_settings_sync import is_ai_configured
from .arrival_window import arrival_span
from .arrival_window_live import ArrivalWindowLive
from .automation import (
    AutomationEngine,
    AutomationEngineCallbacks,
    ComfortBand,
    CurrentHold,
    HvacCommandResult,
    OccupancyBankWrite,
    PreCoolDecision,
    _in_sleep_window,
    _latched,
    _noop_cancel,
    _refuse_if_shut_down,
    apply_tou_peak,
    arrival_edges,
    awake_comfort_edges,
    compute_pre_cool_target,
    fallback_edges_without_classification,
    hold_after_msg,
    hold_sentence_msg,
    indoor_resolver_kwargs,
    linked_sentence_msg,
    pre_cool_sleep_window_config,
    pre_cool_waking_date,
    resolve_active_band,
    resolve_pre_cool_modifier,
    resolve_pre_cool_modifier_for_night,
    sleep_sensor_counts,
    tou_bank_band,
)
from .awake_schedule_live import STATE_KEY as AWAKE_STATE_KEY
from .awake_schedule_live import AwakeScheduleLive
from .away_off_live import AwayOffLive
from .blower_balance_live import BlowerBalanceLive
from .blower_learning import STATE_KEY as BLOWER_BALANCE_STATE_KEY
from .blower_learning import WouldHelp
from .briefing import BriefingHumidity, BriefingText, generate_briefing
from .chart_live import ChartLive
from .chart_setback import linked_band
from .classifier import DayClassification, ForecastSnapshot, classify_day
from .comfort_family_decision import (
    COMFORT_MIN_ARMING_MARGIN_F,
    ComfortFamilyInputs,
    ComfortFamilyOutcome,
    decide_comfort_family,
)
from .comfort_period_runtime import ComfortPeriodWatch
from .comfort_periods import comfort_setting, early_edges, live_periods, saved_config
from .comfort_stall_live import ComfortStallLive
from .const import (
    AI_SHARED_DATA_KEY,
    ATTR_AI_STATUS,
    ATTR_AUTOMATION_STATUS,
    ATTR_BRIEFING,
    ATTR_BRIEFING_SHORT,
    ATTR_COMPLIANCE_SCORE,
    ATTR_CONTACT_STATUS,
    ATTR_DAY_TYPE,
    ATTR_EFFECTIVE_TARGET_TEMP,
    ATTR_FAN_OVERRIDE_SINCE,
    ATTR_FAN_RUNNING,
    ATTR_FAN_RUNTIME,
    ATTR_FAN_STATUS,
    ATTR_FORECAST_HIGH,
    ATTR_FORECAST_HIGH_TOMORROW,
    ATTR_FORECAST_LOW,
    ATTR_FORECAST_LOW_TOMORROW,
    ATTR_HVAC_ACTION,
    ATTR_HVAC_FAN_STATUS,
    ATTR_HVAC_RUNTIME_TODAY,
    ATTR_INDOOR_TEMP,
    ATTR_LAST_ACTION_REASON,
    ATTR_LAST_ACTION_TIME,
    ATTR_LEARNING_SUGGESTION_MSGS,
    ATTR_LEARNING_SUGGESTIONS,
    ATTR_NEXT_ACTION,
    ATTR_NEXT_AUTOMATION_ACTION,
    ATTR_NEXT_AUTOMATION_TIME,
    ATTR_OCCUPANCY_MODE,
    ATTR_OUTDOOR_TEMP,
    ATTR_THERMOSTAT_FAN_ONLY_RUNTIME_TODAY,
    ATTR_TREND,
    ATTR_TREND_MAGNITUDE,
    ATTR_WHF_STATUS,
    BLOWER_LEAD_IN_DEFER_S,
    BLOWER_OVERRUN_LINK_S,
    BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES,
    BRIEFING_TODAY_HIGH_DRIFT_THRESHOLD_F,
    COMPANION_CONSISTENCY_F,
    COMPANION_SENSOR_OFF,
    COMPANION_SENSOR_REFRESH_SECONDS,
    CONF_AI_ENABLED,
    CONF_AUTOMATION_GRACE_PERIOD,
    CONF_AWAKE_SCHEDULE_ENTITY,
    CONF_AWAY_DELAY_MINUTES,
    CONF_AWAY_STRATEGY_MAIN,
    CONF_AWAY_STRATEGY_SECOND,
    CONF_BRIEFING_NOTIFICATIONS_ENABLED,
    CONF_COOL_POWER_KW,
    CONF_ENERGY_RATE,
    CONF_FAN_ENTITY,
    CONF_FAN_MODE,
    CONF_FAN_REMOTE_ENTITY,
    CONF_FAN_STATE_ENTITY,
    CONF_FAN_STATE_FEEDBACK,
    CONF_FIREPLACE_ROOM_SENSOR,
    CONF_GUEST_TOGGLE,
    CONF_GUEST_TOGGLE_INVERT,
    CONF_HEAT_POWER_KW,
    CONF_HOME_TOGGLE,
    CONF_HOME_TOGGLE_INVERT,
    CONF_INDOOR_HUMIDITY_ENTITY,
    CONF_LINKED_HOUSE_HEATING,
    CONF_MANUAL_GRACE_PERIOD,
    CONF_NAT_VENT_HYSTERESIS_F,
    CONF_OUTDOOR_AIR_BLOCK_ENTITY,
    CONF_OUTDOOR_HUMIDITY_ENTITY,
    CONF_SENSOR_DEBOUNCE,
    CONF_SENSOR_POLARITY_INVERTED,
    CONF_SLEEP_HEAT,
    CONF_SLEEP_INDOOR_HUMIDITY_ENTITY,
    CONF_THERMOSTAT_COMPANION_SENSOR,
    CONF_THERMOSTAT_RECAL_GUARD,
    CONF_THRESHOLD_COOL,
    CONF_THRESHOLD_HOT,
    CONF_THRESHOLD_MILD,
    CONF_THRESHOLD_WARM,
    CONF_VACATION_TOGGLE,
    CONF_VACATION_TOGGLE_INVERT,
    DAY_TYPE_COLD,
    DAY_TYPE_HOT,
    DAY_TYPE_MILD,
    DAY_TYPE_WARM,
    DEFAULT_AUTOMATION_GRACE_SECONDS,
    DEFAULT_AWAY_STRATEGY,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_MANUAL_GRACE_SECONDS,
    DEFAULT_SENSOR_DEBOUNCE_SECONDS,
    DEFAULT_SETBACK_COOL,
    DEFAULT_SETBACK_HEAT,
    DEFAULT_THERMOSTAT_COMPANION_SENSOR,
    DEFAULT_THERMOSTAT_RECAL_GUARD,
    DEFAULT_THRESHOLD_COOL,
    DEFAULT_THRESHOLD_HOT,
    DEFAULT_THRESHOLD_MILD,
    DEFAULT_THRESHOLD_WARM,
    DOMAIN,
    DROPPED_CHANGE_RECHECK_MAX_ATTEMPTS,
    DROPPED_CHANGE_RECHECK_S,
    ECONOMIZER_EVENING_START_HOUR,
    ECONOMIZER_TEMP_DELTA,
    ENGINE_V3,
    EVENT_LOG_CAP,
    EVENT_LOG_MAX_AGE_HOURS,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
    HUMIDITY_INDOOR_FRESHNESS_MINUTES,
    HUMIDITY_MEDIAN_WINDOW_MINUTES,
    HVAC_CMD_FAIL_BANNER_MIN_AGE_MIN,
    INVESTIGATION_REPORT_HISTORY_CAP,
    INVESTIGATION_REPORTS_FILE,
    ISSUE_THERMAL_LEARNING_PAUSED,
    ISSUE_THERMOSTAT_RECALIBRATION,
    ISSUE_THERMOSTAT_RECALIBRATION_NO_ALTERNATE,
    MAX_PLAUSIBLE_OUTDOOR_F,
    MIN_PLAUSIBLE_OUTDOOR_F,
    NAT_VENT_HYSTERESIS_F,
    OBS_TYPE_HVAC_COOL,
    OBS_TYPE_HVAC_HEAT,
    OCCUPANCY_AWAY,
    OCCUPANCY_GUEST,
    OCCUPANCY_HOME,
    OCCUPANCY_TOGGLE_CONFIRM_SECONDS,
    OCCUPANCY_TOGGLE_KEYS,
    OCCUPANCY_VACATION,
    OUTDOOR_SENSOR_STALE_HOURS,
    PLAN_DAYS_AHEAD,
    PRED_ARCHIVE_HORIZON_HOURS,
    RECAL_ISSUE_QUIET_DAYS,
    REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION,
    REJECT_CYCLE_TOO_SHORT,
    REJECT_HVAC_MODE_SWITCH,
    REMOTE_BURST_WINDOW_SECONDS,
    REMOTE_CONFIRM_SECONDS,
    REMOTE_EVENT_MAX_AGE_SECONDS,
    REMOTE_OFFSET_CHECK_INTERVAL_S,
    REMOTE_SPEED_SENSOR_OBJECT_ID_HINTS,
    TEMP_SOURCE_CLIMATE_FALLBACK,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
    TEMP_SOURCE_WEATHER_SERVICE,
    THERMAL_BUCKET_INTERP_HALF_F,
    THERMAL_COLD_BUCKET_LIMIT_F,
    THERMAL_MILD_BUCKET_LIMIT_F,
    THERMAL_SOLAR_DAYTIME_END_H,
    THERMAL_SOLAR_DAYTIME_START_H,
    THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT,
    THERMOSTAT_NO_ACTION_NOTICE_S,
    THERMOSTAT_SOURCE_SECOND,
    THRESHOLD_HOT,
    THRESHOLD_MILD,
    THRESHOLD_WARM,
    TREND_THRESHOLD_MODERATE,
    TREND_THRESHOLD_SIGNIFICANT,
    V3_ARCHIVE_SAVE_MIN_INTERVAL_S,
    VERSION,
    WAKE_STEP_GRACE_S,
    WINDOW_OPPORTUNITY_MAX_LOW_F,
    WINDOWS_RECOMMENDED_HYSTERESIS_F,
    is_availability_recovery,
    is_unavailable_state,
)
from .cycle_recorder import CUT_LEARNING_EXCLUDED
from .cycle_recording_live import CycleRecordingLive
from .early_start_live import EarlyStartLive
from .emitter_live import EmitterLive
from .engine_inputs import (
    CoordinatorEngineInputs,
    EngineFacts,
    TouPeak,
    build_engine_facts,
    decide,
    decide_sync,
)
from .entity_health import (
    THERMOSTAT_CONFIG_KEY,
    EntityHealthIssue,
    entity_health_consequence_msg,
    run_entity_health_sweep,
)
from .fan_mode_resolver import (
    fan_control_enabled,
    is_thermostat_fan_physically_active,
    thermostat_blower_is_ca_fan,
)
from .fan_status import (
    FAN_STATUS_FIREPLACE,
    FAN_STATUS_THERMOSTAT,
    fan_entity_on,
    fan_transition_is_echo_of,
    is_ca_fan_running,
    is_dual_entity_transmitter_event,
    parse_remote_speed_event,
    parse_remote_timer_event,
    remote_event_is_echo_of,
    resolve_untracked_fan_status,
)
from .fireplace_live import FireplaceLive
from .forecast_source import first_non_none as _first_non_none
from .forecast_source import interpolate_outdoor as _interpolate_hourly_outdoor_temp
from .forecast_source import parse_hourly as _parse_forecast_entries
from .heat_sources_live import HeatSourcesLive
from .history_fits_live import HistoryFitsLive
from .humidity_facts import (
    HUMID_AIR_CEILING_LATCH,
    HUMID_AIR_WETTER_LATCH,
    SIGNAL_INDOOR,
    SIGNAL_OUTDOOR,
    DewPoint,
    DewPointHistory,
    HumidAirVerdict,
    ReconnectWatch,
    decision_dew_point,
    fmt_dp_log,
    humid_air_ceiling_from_config,
    humid_overcool_enabled,
    overcool_humid_from_facts,
    paired_glitch,
    read_dew_point,
    step_humid_latches,
)
from .humidity_sources import (
    ROLE_INDOOR_DAY,
    ROLE_INDOOR_SLEEP,
    ROLE_OUTDOOR,
    indoor_role_for,
    read_humidity_source,
    read_humidity_state,
)
from .hvac_action import (
    hvac_mode_word,
    is_hvac_action_active,
    is_hvac_compressor_active,
    is_session_running,
    thermostat_reports_running,
)
from .indoor_temp import (
    CompanionSensors,
    IndoorTempReading,
    discover_companion_sensors,
    discover_companion_temp_sensors,
    main_sensor_remote,
    read_indoor_sensors_f,
    resolve_indoor_temp_with_provenance,
)
from .learning import (
    SHUTDOWN_KIND_HA_STOP,
    SHUTDOWN_KIND_UNLOAD,
    DailyRecord,
    LearningEngine,
    estimate_daily_cost,
)
from .learning_exclusion import (
    PAUSE_REMINDER_AFTER_S,
    PAUSE_TAIL_S,
    REASON_RECAL,
    THERMAL_TAIL_ANNOUNCE_WINDOW_S,
    ThermalLearningPause,
    blocks_fits,
)
from .learning_exclusion import STATE_KEY as THERMAL_LEARNING_STATE_KEY
from .learning_exclusion import resolve as resolve_learning_exclusion
from .linked_group import normalize_house, normalize_order
from .linked_group_live import LinkedGroupRunner
from .linked_zones import LINKED_CHOICE_KEYS
from .nat_vent_cycling import NatVentBand, nat_vent_band
from .nat_vent_plan import (
    resolve_window_pair,
    resolve_with_fallback,
)
from .observations_live import ObservationsLive
from .occupancy_priority import OccupancyPriorityInputs, decide_occupancy_priority
from .operation_timeline import (
    TimelineSnapshot,
    VentilationPlan,
    evaluate_ventilation,
)
from .override_confirm_split import ca_expected_mode
from .peak_arrival import PeakArrival
from .recal_notice import STATE_KEY as RECAL_NOTICE_STATE_KEY
from .recal_notice import RecalNotice
from .record_text import msg_text, split_msg_fields
from .remote_offset import RemoteLoopComfortView, loop_tolerates_deviation
from .room_balance import LiveRoom
from .room_steering import uses_room_steering
from .room_targets import ComfortTally, restored_tally, room_comfort_from_state, room_comfort_to_state
from .room_tracker import RoomDemandTracker
from .rooms import fire_room, main_indoor_entity, stored_rooms
from .runtime_today import RuntimeToday
from .safety_hold import SafetyHold, away_delay_minutes
from .schedule_times import (
    CONF_SLEEP_TIME,
    CONF_WAKE_TIME,
    DEFAULT_SCHEDULE_TIMES,
    HELD_KEY,
    RELEASED_BY,
    apply_schedule_time,
    held_to_state,
    holds_until,
    next_schedule_event,
    normalize_schedule_time,
    restore_held,
    schedule_time,
    sleep_plan,
    time_for_next_event,
)
from .setpoint_combinations import (
    BAND_LABELS,
    MIN_HEAT_COOL_GAP_F,
    WARN_BAND_INVERTED,
    clamp_to_safety,
    narrow_band_findings,
    vacation_edges,
)
from .source_learning_live import SourceLearningLive
from .state import StatePersistence
from .status_text import CodedText, code_of, fan_status_text, msg_of, wire_of
from .storage_paths import resolve_entry_scoped_path, split_shared_list_file
from .swing import (
    pick_setpoint,
    within_band_step_recovery,
    within_thermostat_hysteresis,
)
from .swing_live import SwingLive
from .temperature import (
    display_delta,
    display_temp,
    ha_system_unit,
    is_sensor_stale,
    next_fallback_episode,
    outdoor_direction_ok_for_thermostat,
    read_attribute_temp_f,
    read_sensor_state_f,
    read_state_temp_f,
    reminder_due,
    stale_check_applies,
    to_fahrenheit,
    unit_key_from_attr,
    unit_mismatch,
)
from .temperature_settings import changes as temperature_setting_changes
from .temperature_settings import setting_f as temperature_setting_f
from .thermal_confidence import physics_eligibility
from .thermostat_profile import (
    FanProfile,
    ThermostatIdentity,
    ThermostatProfile,
    ThermostatProfileStore,
    evidence_kind,
    live_fan_profile,
)
from .thermostat_recal import STARTED as RECAL_STARTED
from .thermostat_recal import TIMED_OUT as RECAL_TIMED_OUT
from .thermostat_recal import RecalStep, ThermostatRecal
from .time_of_use_live import TimeOfUseLive
from .time_utils import instant_after, seconds_since
from .timeline_live import TimelineLive
from .timeline_surfaces import (
    CardLive,
    WindowsRecommendation,
    advises_opening,
    next_automation_candidates,
    timeline_windows,
    tou_bank_end_label,
    window_card_text,
)
from .timeline_surfaces import windows_recommendation as plan_windows_recommendation
from .v4_archive import V3Archive
from .v4_live import V4Live
from .ventilation_signal import (
    VentilationRecommendation,
    outdoor_air_ventilation_entity,
    ventilation_recommendation,
)
from .watch_live import WatchLive
from .weather_live import WeatherLive
from .whf_safety_decision import (
    WHF_ACTIVE_HVAC_MODES,
    WHF_OWN_COMMAND_ECHO_S,
    WHF_SENSOR_UNKNOWN_GRACE_S,
    SensorReading,
    WhfSafetySnapshot,
    sensor_reading,
)
from .whf_signal import WhfSignal, decide_whf_signal
from .window_advice_live import WindowAdviceLive
from .zone_part import PartSlot, async_start_parts, load_parts, save_parts, stop_parts, update_parts, zone_parts

_LOGGER = logging.getLogger(__name__)


# Issue #1532: cycle exclusions that say the house cannot be learned from, not that something broke.
_STRUCTURAL_CYCLE_REASONS = frozenset({REJECT_CYCLE_TOO_SHORT, REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION})
# Issue #1415: the one-time split of the old shared investigation-reports file runs in executor threads; two zones
# starting at once must not split it twice (each would copy, one would remove it under the other).
_INVESTIGATION_MIGRATION_LOCK = threading.Lock()

# Issue #1020: (role label, entity config key, source config key or None). A role with a
# source key is only checked when that source reads the entity's state (sensor/input_number).
_SENSOR_UNIT_ROLES: Final = (
    ("outdoor_temp", "outdoor_temp_entity", "outdoor_temp_source"),
    ("indoor_temp", "indoor_temp_entity", "indoor_temp_source"),
    ("sleep_indoor_temp", "sleep_indoor_temp_entity", None),
)


# Issue #805: how often to re-notify about an entity that is still missing/unavailable
# after the initial ok->missing transition notification. Long enough to never feel like
# spam (one message per day, not per 30-min cycle — the original bug's failure mode),
# short enough that a problem discovered "yesterday" surfaces again "today" if truly
# still unresolved rather than being silently forgotten after a single missed alert.
_ENTITY_HEALTH_REMINDER_SECONDS: float = 24 * 60 * 60

# Issue #625: short, Fan(WHF)-card-style cause labels for AutomationEngine._last_grace_trigger,
# shown on the Status card's grace branch instead of a free-text _last_action_reason sentence
# (which duplicated the Fan (WHF) card for fan-triggered grace periods, and was blank/stale
# for manual thermostat overrides, which never populate _last_action_reason at all). An
# unmapped/unknown trigger falls back to no cause segment rather than leaking a raw internal
# string like "sensor_closed_resume" onto the UI.
# Issue #1341: the values are catalog keys (status area), rendered in the viewer's language.
_GRACE_TRIGGER_LABELS: Final[dict[str, str]] = {
    "fan_manual_override": "status.grace_cause.fan_manual_override",
    "fan_off": "status.grace_cause.fan_off",
    "dashboard_resume": "status.grace_cause.dashboard_resume",
    "physical_drift_correction": "status.grace_cause.physical_drift_correction",
    "override_confirmed": "status.grace_cause.override_confirmed",
    "sensor_closed_resume": "status.grace_cause.sensor_closed_resume",
    "nat_vent_exit_resume": "status.grace_cause.nat_vent_exit_resume",
}

# Registered exceptions to the Status Card Ontology's "Next Automation must not
# contain time-of-day phrasing" rule (CLAUDE.md, Issue #527). The nat_vent_cutoff
# grant (Issue #534/#847-followup) is retired as of Issue #849: that candidate told
# the occupant to close/reopen windows, an action CA cannot execute (no window
# actuator) — the candidate itself was removed rather than reworded, so the
# exception it needed no longer applies. The mechanism stays available here for a
# future candidate that is a genuinely automation-executed action and needs a
# time-disambiguation exception — see tests/test_status_card_ontology.py, which
# structurally enforces that every clock-time-bearing candidate in
# _compute_next_automation_action() is either exception-tagged and listed here, or
# doesn't exist. Do not add an entry here without also adding the matching
# `# ontology-exception: <slug>` comment directly above the candidate, and vice versa
# — the test checks both directions.
_ONTOLOGY_TIME_EXCEPTIONS: Final[set[str]] = set()

# Issue #1455: what each humidity role is called in its source-change line and Activity row.
_HUMIDITY_ROLE_SUBJECT: Final[dict[str, str]] = {
    ROLE_INDOOR_DAY: "status.humidity_subject.indoor_day",
    ROLE_INDOOR_SLEEP: "status.humidity_subject.indoor_sleep",
    ROLE_OUTDOOR: "status.humidity_subject.outdoor",
}
# Issue #1341: source role / kind / reason codes -> catalog keys (log and Activity text; the logs render English).
_SOURCE_ROLE_KEYS: Final[dict[str, str]] = {
    "sleep_sensor": "status.source_role.sleep_sensor",
    "finer_sensor": "status.sensor_role.finer_sensor",
    "thermostat": "status.sensor_role.thermostat",
    "dedicated_sensor": "status.source_role.dedicated_sensor",
}
_COMPANION_REASON_KEYS: Final[dict[str, str]] = {
    "unavailable": "status.indoor_source.reason_unavailable",
    "stale": "status.indoor_source.reason_stale",
    "implausible": "status.indoor_source.reason_implausible",
    "ambiguous": "status.indoor_source.reason_ambiguous",
    "entity_missing": "status.indoor_source.reason_entity_missing",
    "non_numeric": "status.indoor_source.reason_non_numeric",
    "non_finite": "status.indoor_source.reason_non_finite",
    "not_proven": "status.indoor_source.reason_not_proven",
}
_HUMIDITY_KIND_KEYS: Final[dict[str, str]] = {
    "chosen": "status.humidity_kind.chosen",
    "weather_service": "status.humidity_kind.weather_service",
    "thermostat": "status.humidity_kind.thermostat",
    "device_sensor": "status.humidity_kind.device_sensor",
}


@dataclass
class _PendingFanRemoteBurst:
    """Accumulates a single physical QuietCool remote interaction's speed/timer fields
    (Issue #519) so they flush as ONE decision instead of two — a speed confirmation and a
    timer confirmation from one interaction arrive as separate packets moments apart (see
    docs/remote-capture-protocol.md in gunkl/quietcool-house-fan).

    ``was_running_before`` is snapshotted exactly ONCE, when the burst opens (the first
    speed/timer event of a new interaction) — critically NOT re-read at flush time, since by
    then the fan has typically already turned on and a post-hoc read would answer "yes" for
    nearly every case, including genuine off->on overrides. See
    ``ClimateAdvisorCoordinator._flush_fan_remote_burst()`` for how this drives the
    override-vs-comfort-only classification.
    """

    speed: str | None = None
    timer_hours: float | None = None
    has_timer: bool = False
    was_running_before: bool | None = None


# Next User Action flavor text for occupancy modes where there's nothing for the
# occupant to do (Issue #527). Date-seeded rotation (see _pick_daily_line()) picks
# one line per calendar day so the dashboard doesn't flicker between refreshes.
_AWAY_ACTION_MESSAGES: tuple[i18n.Msg, ...] = (
    i18n.Msg("status.next_action_away_1"),
    i18n.Msg("status.next_action_away_2"),
    i18n.Msg("status.next_action_away_3"),
    i18n.Msg("status.next_action_away_4"),
    i18n.Msg("status.next_action_away_5"),
    i18n.Msg("status.next_action_away_6"),
    i18n.Msg("status.next_action_away_7"),
    i18n.Msg("status.next_action_away_8"),
    i18n.Msg("status.next_action_away_9"),
    i18n.Msg("status.next_action_away_10"),
)
# Issue #1369: no "deep" here -- with the #1347 separate vacation setpoints a vacation band can be
# as mild as (or milder than) away, so these lines only claim what is always true.
_VACATION_ACTION_MESSAGES: tuple[i18n.Msg, ...] = (
    i18n.Msg("status.next_action_vacation_1"),
    i18n.Msg("status.next_action_vacation_2"),
    i18n.Msg("status.next_action_vacation_3"),
    i18n.Msg("status.next_action_vacation_4"),
    i18n.Msg("status.next_action_vacation_5"),
    i18n.Msg("status.next_action_vacation_6"),
    i18n.Msg("status.next_action_vacation_7"),
    i18n.Msg("status.next_action_vacation_8"),
    i18n.Msg("status.next_action_vacation_9"),
    i18n.Msg("status.next_action_vacation_10"),
)


# Issue #1659: the sensor-failure reasons the "sleep sensor not usable" line names, each a word in every language.
_SLEEP_REASON_WORDS = {
    "entity_missing": "status.indoor_source.why.entity_missing",
    "implausible": "status.indoor_source.why.implausible",
    "no_reading": "status.indoor_source.why.no_reading",
    "non_finite": "status.indoor_source.why.non_finite",
    "non_numeric": "status.indoor_source.why.non_numeric",
    "not_configured": "status.indoor_source.why.not_configured",
    "stale": "status.indoor_source.why.stale",
    "unavailable": "status.indoor_source.why.unavailable",
}


def _sleep_reason_word(reason: object) -> i18n.Code | str:
    """The ``why`` param of ``status.indoor_source.reason_sleep_unusable``: a catalog word, or the code as text."""
    code = str(reason)
    return i18n.Code(_SLEEP_REASON_WORDS[code]) if code in _SLEEP_REASON_WORDS else code.replace("_", " ")


def _instance_tag(coordinator: Any) -> str:
    """Entry id plus object id, so two instances of one zone are told apart in logs (#1102)."""
    return f"{getattr(coordinator, '_entry_id', '') or '?'}#{id(coordinator):x}"


def _coordinator_label(coordinator: Any) -> str:
    """Who-label for automation._refuse_if_shut_down's WARNING (Issue #1102)."""
    return f"Climate Advisor coordinator {_instance_tag(coordinator)}"


def _pick_daily_line(pool: tuple[Any, ...], salt: str) -> Any:
    """Deterministically pick one line from ``pool`` per calendar day.

    Stable across repeated calls within the same day (no flicker on the ~30-min
    update cycle); changes the next day. ``salt`` distinguishes independent pools
    (e.g. "away" vs "vacation") so they don't rotate in lockstep.
    """
    today = dt_util.now().date().isoformat()
    index = int(hashlib.sha256(f"{today}:{salt}".encode()).hexdigest(), 16) % len(pool)
    return pool[index]


# Issue #1341: automation-status code -> catalog key (one literal per key, so the key audit sees every use).
_AUTO_STATUS_KEYS: Final[dict[str, str]] = {
    "disabled": "status.auto.disabled",
    "fireplace_away": "status.auto.fireplace_away",  # Issue #1545
    "starting_weather": "status.auto.starting_weather",
    "starting_init": "status.auto.starting_init",
    "windows_planned": "status.auto.windows_planned",
    "nat_vent": "status.auto.nat_vent",
    "nat_vent_soft_start": "status.auto.nat_vent_soft_start",
    "paused_away": "status.auto.paused_away",
    "paused_vacation": "status.auto.paused_vacation",
    "paused_door_window": "status.auto.paused_door_window",
    "override_pending": "status.auto.override_pending",
    "override_stuck": "status.auto.override_stuck",
    "resumed_door_window": "status.auto.resumed_door_window",
    "grace_period": "status.auto.grace_period",
    "tou_precondition": "status.auto.tou_precondition",
    "arrival": "status.auto.arrival",  # Issue #1981
    "early_start": "status.auto.early_start",  # Issues #2004 / #2008
    "tou_high_cost": "status.auto.tou_high_cost",
    "tou_high_cost_idle": "status.auto.tou_high_cost_idle",
    "tou_high_cost_lower": "status.auto.tou_high_cost_lower",  # Issue #1984
    "tou_high_cost_off": "status.auto.tou_high_cost_off",  # Issue #1984 (part C)
    "tou_high_cost_arrival": "status.auto.tou_high_cost_arrival",  # Issue #1984: someone came home
    "active_vacation": "status.auto.active_vacation",
    "active_away": "status.auto.active_away",
    "active_guest": "status.auto.active_guest",
    "tou_skipped": "status.auto.tou_skipped",  # Issues #1558/#1565
    "active": "status.auto.active",
}


def _f_text(value: float | None) -> str:
    """A temperature setting for a log line (Issue #1915): ``blank`` for an unset vacation temperature."""
    return "blank" if value is None else f"{value:g}"


def _clock_time(value: datetime | time) -> i18n.Time:
    """A wall-clock ``i18n.Time`` param for a datetime (shown in local time) or a bare ``time`` (today's date)."""
    if isinstance(value, datetime):
        return i18n.Time(dt_util.as_local(value))
    now = dt_util.now()
    return i18n.Time(datetime.combine(now.date(), value, tzinfo=now.tzinfo))


def _fan_status_coded(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Return a fan-status computation's token as a ``CodedText`` (None stays None): the same English string, plus
    the stable code and the message. A decorator, so the computation reads as before (Issue #1341)."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> CodedText | None:
        token = fn(*args, **kwargs)
        return fan_status_text(token) if token is not None else None

    return wrapper


def _msg_wire(msg: Any) -> dict | None:
    """``Msg.to_wire()`` of a row's message, or None (a row without one, or an older row type; Issue #1341)."""
    return msg.to_wire() if isinstance(msg, i18n.Msg) else None


def _invariant_rows(violations: Any) -> list[dict[str, Any]]:
    """Status-payload rows for the invariant violations, with the ``detail_msg`` wire sibling (Issue #1341)."""
    return [
        {"invariant": v.name, "detail": v.detail, "detail_msg": _msg_wire(getattr(v, "detail_msg", None))}
        for v in violations
    ]


def _entity_health_rows(issues: Any) -> list[dict[str, Any]]:
    """Status-payload rows for the entity-health issues, with ``friendly_name_msg`` / ``detail_msg`` siblings."""
    return [
        {
            "config_key": i.config_key,
            "entity_id": i.entity_id,
            "friendly_name": i.friendly_name,
            "friendly_name_msg": _msg_wire(getattr(i, "friendly_name_msg", None)),
            "criticality": i.criticality,
            "status": i.status,
            "detail": i.detail,  # Issue #1181: what Climate Advisor is doing about it
            "detail_msg": _msg_wire(getattr(i, "detail_msg", None)),
        }
        for i in issues
    ]


def _clock_text(value: datetime | time) -> CodedText:
    """A clock time as status text (``status.clock``): the English text is ``3:45 PM``; ``msg`` follows the language."""
    return CodedText("clock", i18n.Msg("status.clock", t=_clock_time(value)))


def _label_text(label: i18n.Msg | str) -> CodedText:
    """An automation-candidate label (a catalog message, or plain text the timeline still produces) as status text."""
    msg = msg_of(label)  # a bare Msg, or a CardText from the timeline that carries one (it must not lose it)
    if msg is not None:
        return CodedText(msg.key.rsplit(".", 1)[-1], msg)
    return CodedText("timeline_step", None, text=str(label))


def _fan_status_compound(status: str | None, *, rate: Any = "", blind: Any = "") -> CodedText | None:
    """A fan-card value (a ``fan_status`` token) plus the rate-limit / indoor-blind notes (Issue #1341).

    The result IS the English text (token + notes); ``code`` is the token's code; ``msg`` renders token and notes
    in the viewer's language. A plain-string input (tests, legacy) is looked up in the token table.
    """
    if status is None:
        return None
    base = status if isinstance(status, CodedText) else fan_status_text(status)
    rate_msg = msg_of(rate) or ""
    blind_msg = blind if isinstance(blind, i18n.Msg) else (msg_of(blind) or "")
    if not rate_msg and not blind_msg:
        return base
    if base.msg is None:  # a token outside the enum: no catalog message to compose with
        extra = "".join(i18n.render_en(m) for m in (rate_msg, blind_msg) if m)
        return CodedText(base.code, None, text=f"{base}{extra}")
    return CodedText(
        base.code,
        i18n.Msg("status.fan_status.compound", base=base.msg, rate=rate_msg, blind=blind_msg),
    )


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
class _RecheckState:
    """The part of a thermostat State the change handler reads (Issue #1603 dropped-change re-check)."""

    state: str
    attributes: Mapping[str, Any]


@dataclass(frozen=True)
class _RecheckEvent:
    """A synthetic thermostat-change event for the dropped-change re-check (Issue #1603)."""

    data: dict[str, Any]
    context: Any = None
    recheck_attempt: int = 0


def _state_value(state: Any, key: str) -> Any:
    """``state.state`` for ``"state"``, else that attribute (dropped-change re-check keys, Issue #1603)."""
    return state.state if key == "state" else state.attributes.get(key)


def _call_later(obj: Any, delay: float, fn: Any) -> Callable[[], None]:
    """``async_call_later`` unless the coordinator is latched (Issue #1580; mirror of automation._call_later)."""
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


def _whf_safety_after_event(after: Callable[[Any, Any], None]) -> Callable[[Any], Any]:
    """Run ``after(self, event)`` once the decorated state-change listener has finished (Issue #1144).

    The WHF safety rules are about the fan's physical state, so the check must run whatever the listener
    decided (it has many early returns for attribution/echo reasons) and AFTER it has recorded any override
    (avoiding the #1130 refresh race). A decorator rather than a wrapper method so a test that binds the
    listener onto a stub with ``types.MethodType`` still runs it as one function.
    """

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        async def wrapped(self: Any, event: Any, **kwargs: Any) -> Any:  # kwargs: the #1603 re-check flag
            try:
                return await fn(self, event, **kwargs)
            finally:
                try:
                    after(self, event)
                except Exception:  # a safety hook must never break the listener it follows
                    _LOGGER.debug("WHF safety post-listener hook failed", exc_info=True)

        return wrapped

    return decorate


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


def _whf_safety_after_call(trigger: str) -> Callable[[Any], Any]:
    """Like ``_whf_safety_after_event`` for a method with no event argument (the RF burst flush)."""

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        async def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(self, *args, **kwargs)
            finally:
                _whf_request_check(self, trigger)

        return wrapped

    return decorate


def _whf_request_check(coordinator: Any, trigger: str) -> None:
    request = getattr(coordinator, "_request_whf_safety_check", None)
    if request is not None:
        request(trigger)


def _whf_after_fan_event(coordinator: Any, event: Any) -> None:
    _whf_request_check(coordinator, "fan_entity")


def _whf_after_thermostat_event(coordinator: Any, event: Any) -> None:
    old, new = event.data.get("old_state"), event.data.get("new_state")
    if old is not None and new is not None and old.state != new.state:
        _whf_request_check(coordinator, "thermostat_mode")
    elif old is not None and new is not None and old.attributes.get("hvac_action") != new.attributes.get("hvac_action"):
        # Issue #1288: the rule-2 state backstop is about the compressor really running, which is an attribute.
        _whf_request_check(coordinator, "thermostat_action")


def _whf_after_sensor_event(coordinator: Any, event: Any) -> None:
    new = event.data.get("new_state")
    if new is not None and new.state in ("unavailable", "unknown"):
        arm = getattr(coordinator, "_arm_whf_unknown_sensor_check", None)
        if arm is not None:
            arm()
    _whf_request_check(coordinator, "sensor_changed")


def _briefing_display(hass: Any, text: Any) -> str:
    """A stored briefing text in the current language (``hass.config.language``, Issue #1341).

    ``_last_briefing`` / ``_last_briefing_short`` stay the English strings (the AI context and records read them);
    one that carries its message (``BriefingText``) renders that message, so a language change shows on the next
    read. A text with no message (a state stored before this version, a stub) is shown as it is.
    """
    rendered = getattr(text, "rendered", None)
    shown: str = rendered(i18n.hass_language(hass)) if callable(rendered) else text
    return shown


def _briefing_msg_wire(text: Any) -> dict | None:
    """The wire form of the message a briefing text carries (None for a plain string)."""
    msg = getattr(text, "msg", None)
    return msg.to_wire() if msg is not None else None


# Issue #1692: slots a newer ``briefing.full.*`` message needs that a briefing stored by an older version lacks (an
# absent paragraph, the ``briefing._slots`` convention), so today's restored briefing still renders after an upgrade.
_BRIEFING_FULL_SLOTS_ADDED: dict[str, str] = {"has_humidity": "no", "humidity": ""}


# Issue #2058: a message removed from the catalog -> the one that says it now, so a briefing saved before the update
# shows words after the restart, never the raw key.
_BRIEFING_KEYS_REPLACED: dict[str, str] = {"briefing.cold.bedtime_conservative": "briefing.cold.bedtime"}


def _current_briefing_keys(node: Any) -> Any:
    """A stored briefing message with every removed key (nested messages included) replaced by its current one."""
    if isinstance(node, dict):
        out = {k: _current_briefing_keys(v) for k, v in node.items()}
        key = out.get("key")
        if isinstance(key, str) and key in _BRIEFING_KEYS_REPLACED:
            out["key"] = _BRIEFING_KEYS_REPLACED[key]
        return out
    if isinstance(node, list):
        return [_current_briefing_keys(v) for v in node]
    return node


def _restore_briefing_text(text: str, wire: Any) -> str:
    """A stored briefing: its English plus, when a message was stored, the message (a malformed one is dropped)."""
    if isinstance(wire, dict):
        try:
            wire = _current_briefing_keys(wire)
            key = wire.get("key")
            params = wire.get("params")
            if isinstance(key, str) and key.startswith("briefing.full.") and isinstance(params, dict):
                wire = {**wire, "params": {**_BRIEFING_FULL_SLOTS_ADDED, **params}}  # a briefing stored before 0.9.76
            return BriefingText(text, i18n.Msg.from_wire(wire))
        except KeyError, TypeError, ValueError, i18n.I18nError:
            _LOGGER.warning("Stored briefing message could not be read; showing the stored English text")
    return text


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
        "history_fits",
        "observations",
        "watch",
        "comfort_stall",
        "swing",
        "window_advice",
        "weather",
        "timeline",
        "chart",
    )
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
    history_fits = PartSlot(HistoryFitsLive)  # Issues #137 / #147 / #587: learning from the chart's history
    observations = PartSlot(ObservationsLive)  # Issues #114 / #121 / #587: learning from what happens now
    watch = PartSlot(WatchLive)  # Issues #749 / #1128: household promises, hard invariants and incidents
    comfort_stall = PartSlot(ComfortStallLive)  # Issue #1048: off target for hours with nothing running
    swing = PartSlot(SwingLive)  # Issues #1234 / #1233: the thermostat's swing and the overshoot after a run
    window_advice = PartSlot(WindowAdviceLive)  # Issues #817 / #1692 / #1876: when to open and close the windows
    weather = PartSlot(WeatherLive)  # Issues #1337 / #1860: the daily and hourly forecast, kept through an outage
    timeline = PartSlot(TimelineLive)  # Issue #1230: the plan of the day, and tonight's bedroom strategy
    chart = PartSlot(ChartLive)  # the Status chart: its history rows and what the dashboard draws

    # Issue #1545: a class-level default so a coordinator built without ``__init__`` (test stubs) reads "switch on,
    # nothing paused". ``__init__`` always assigns the instance's own pause state; nothing mutates this one.
    _thermal_learning: ThermalLearningPause = ThermalLearningPause()

    # Issue #912: session_mode -> (on_since attr name, DailyRecord field name).
    # Centralizes the "which mode -> which timer/field" decision so it is made once,
    # not re-implemented at each of the turn-on/turn-off/glide/restart-reconciliation
    # call sites. heat/cool share the pre-existing hvac_runtime_minutes counter;
    # fan_only gets its own counter so a thermostat fan-only run (or WHF-driven
    # fan_only state) is never blended into a number that implies the compressor/
    # burner ran (see hvac_runtime_minutes vs. thermostat_fan_only_runtime_minutes
    # in learning.py's DailyRecord, and automation.py's separate, unrelated WHF
    # fan_runtime_minutes counter — these are three physically distinct things).
    _RUNTIME_TRACKING: dict[str, tuple[str, str]] = {
        "heat": ("_hvac_on_since", "hvac_runtime_minutes"),
        "cool": ("_hvac_on_since", "hvac_runtime_minutes"),
        "fan_only": ("_thermostat_fan_only_on_since", "thermostat_fan_only_runtime_minutes"),
    }

    # #1230 R5c: heat/cool also accumulate into a per-mode field so the optional daily cost estimate can use
    # each mode's own power rating. hvac_runtime_minutes stays the combined total.
    runtime_today: RuntimeToday | None = None  # Issue #2066: set by the sensor platform; class default as below
    awake: AwakeScheduleLive | None = None  # Issue #2008; class default for partially built coordinators in tests
    _RUNTIME_MODE_FIELD: dict[str, str] = {
        "heat": "hvac_heat_runtime_minutes",
        "cool": "hvac_cool_runtime_minutes",
    }

    def _apply_estimated_cost(self, record: DailyRecord) -> None:
        """Fill ``record.estimated_cost`` from the optional energy settings (None when any input is missing)."""
        cfg = self.config
        # owner decision 2026-11-13: a thermostat that has never reported heating/cooling has no measured runtime, so
        # its cost is unknown (None) from day one, never a 0.00 that reads as "nothing ran". (Only once the watch
        # exists: a partially built test coordinator has none.)
        if isinstance(getattr(self, "_hvac_report_watch", None), dict) and not self._thermostat_has_reported_runs():
            record.estimated_cost = None
            return
        record.estimated_cost = estimate_daily_cost(
            record.hvac_heat_runtime_minutes,
            record.hvac_cool_runtime_minutes,
            record.hvac_runtime_minutes,
            cfg.get(CONF_ENERGY_RATE),
            cfg.get(CONF_HEAT_POWER_KW),
            cfg.get(CONF_COOL_POWER_KW),
        )

    # Issue #1048 change 9: when the equipment last ran, for the comfort stall alert (``comfort_stall``). A class-level
    # default so coordinators built via object.__new__ in tests still work. Not persisted.
    _equipment_last_active: dict[str, datetime] | None = None  # "heat"/"cool" -> last hvac_action seen
    # Issue #1443: the coordinator is the single owner of the facts the engine's decisions read (it passes them in at
    # each decision call, see engine_facts and engine_inputs.decide; no engine copy). Class-level defaults so
    # object.__new__ stubs work.
    _thermal_model: dict = {}  # learning.get_thermal_model()'s last answer; replaced, never mutated in place
    # Loop-computed once per cycle; read (never recomputed) by the executor-thread chart path.
    _occupancy_restore_held_cache: bool = False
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
        self._unsub_dw_listeners: list[Any] = []
        self._resolved_sensors: list[str] = []
        # Restart-cause diagnostics (Issue #403): set True when a homeassistant.restart/stop
        # service call is observed before shutdown, so async_shutdown() can distinguish a
        # user-initiated restart from a crash.
        self._user_initiated_shutdown = False
        # Target-band single-choke-point resolution (Issue #514): resolved once per cycle
        # by _resolve_target_band_schedule(), cached here, consumed by the main-cycle and
        # daily-briefing calls to _build_predicted_indoor_future() via band_schedule=.
        self._target_band_schedule: list[dict] | None = None

        # Sub-components
        # Issue #796: entry_id threaded through so each zone's persistence,
        # chart log, and learning DB write to their own entry-scoped file
        # instead of colliding on a shared fixed filename — see storage_paths.py.
        self._state_persistence = StatePersistence(Path(hass.config.config_dir), entry_id=self._entry_id)
        # Issue #543: chart_log.load() does blocking file I/O — moved to
        # async_restore_state() where it can be awaited via the executor.
        self.chart.open_file(Path(hass.config.config_dir), self._entry_id)
        self.weather.open_files(Path(hass.config.config_dir), self._entry_id)
        # Issue #1492: what v3 said 1/4/12/24 h ahead, same first-write-wins format in its own file, so the live
        # scorecard can compare v3 at every look-ahead. Written only while v3's curve is built; read by nothing that
        # decides. load() is blocking -> async_restore_state().
        self._v3_archive = V3Archive(Path(hass.config.config_dir), entry_id=self._entry_id)
        self._v3_last_archive_save: float | None = None
        self.v4.open_files(Path(hass.config.config_dir), self._entry_id)
        self.emitter.open_files(Path(hass.config.config_dir), self._entry_id)
        self.cycles.open_files(Path(hass.config.config_dir), self._entry_id)
        # Issue #1230 R6b: the primary engine drives the decisions. ``_control_path`` is what they read as the predicted
        # indoor curve (None = v3's own ``_last_predicted_indoor``, read live); ``_control_cyclers`` maps an engine id
        # to its pre-decision cycle.
        self._control_path: list[dict] | None = None
        self._control_mode: str | None = None  # last logged: "defaults" | "<engine id>"
        self._control_cyclers: dict[str, Any] = {
            "v4": self.v4.control_cycle,
            "emitter": self.emitter.control_cycle,
        }
        self.timeline.enable()
        # Issue #1749: the Windows recommended entities' refresh callbacks (the tick and the planning steps call them)
        self._windows_reco_listeners: list[Callable[[], None]] = []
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
        self.automation_engine._control_model_provider = self.control_thermal_model
        self.automation_engine.set_bedtime_advice_provider(self.window_advice.bedtime_advice_holds_at)  # Issue #1876
        # Issue #1517: and the primary's house model (engine-neutral stepper) for the lead times; None on a v3 zone.
        self.automation_engine._control_stepper_provider = self.control_house_stepper
        # Issue #1956 (Radiant overshoot control, alpha): the emitter model's live coast, learned numbers and stops.
        self.automation_engine.set_emitter_alpha_hooks(
            el.EmitterAlphaHooks(
                coast=self.emitter.coast_now,
                k=self.emitter.overshoot_k,
                fraction=self.emitter.early_stop_fraction,
                stepper=self.emitter.stepper,
            )
        )
        # Issue #1556/#1566: and this zone's learned thermostat fan profile for every fan_mode read/write.
        self.automation_engine._fan_profile_provider = self._fan_profile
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
        # hass.data[AI_SHARED_DATA_KEY] in async_restore_state(), which sets self.claude_client.
        self.claude_client: ClaudeAPIClient | None = None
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
        self._climate_unit_checked: bool = False
        self._ha_unit_checked: bool = False  # Issue #1021
        self._sensor_unit_checked: set[str] = set()  # Issue #1020
        self._unit_check_info: dict[str, Any] = {}  # Issues #1020/#1021

        # State
        self._current_classification: DayClassification | None = None
        # Issue #817 Part 2: when self._current_classification was last (re)computed from a
        # real forecast fetch — lets _async_send_briefing() reuse a same-cycle classification
        # instead of independently re-fetching/re-classifying, which was the source of two
        # back-to-back weather.get_forecasts calls returning different today_high within under
        # a second. Not set on state-restore (_async_restore_state) — a restored classification
        # is intentionally treated as not fresh, so the first briefing after a restart still
        # does a real fetch.
        self._classification_fetched_at: datetime | None = None
        self._today_record: DailyRecord | None = None
        self._briefing_sent_today = False
        self._last_briefing: str = ""
        self._last_briefing_short: str = ""
        self._briefing_day_type: str | None = None
        # today_high baked into the last-generated briefing text, tracked
        # alongside _briefing_day_type so the mid-day regen gate can also
        # fire on a meaningful value drift, not just a category change.
        self._briefing_today_high: float | None = None
        # Issue #1211: the classifier's windows answer baked into the last briefing text (drift trigger #4).
        self._briefing_windows_recommended: bool | None = None
        # nat_vent_cutoff/reason baked into the last-generated briefing text (Issue #847,
        # extended to HOT days and evening_open_time by Issue #876) — tracked alongside
        # _briefing_day_type/_briefing_today_high so the mid-day regen gate can also fire
        # when the HOT/WARM/MILD-day window-close or evening-open time (or the close
        # reason) has drifted, even when day_type/today_high haven't moved.
        self._briefing_nat_vent_cutoff: datetime | None = None
        self._briefing_nat_vent_cutoff_reason: str | None = None
        self._briefing_evening_open_time: datetime | None = None
        # Issue #1404: the time-of-use bank baked into the briefing text (drift trigger: the bank opened or ended).
        self._briefing_tou_bank: tuple | None = None
        self._briefing_humid_blocking: bool | None = None  # Issue #1692: the humid-air guard as the text was written
        # Issue #1867: the "Outdoor air not suitable" entity as the briefing text was written, and as last seen
        # (None = not read yet; the first read that finds it on counts as turning on).
        self._briefing_outdoor_air_blocking: bool | None = None
        self._outdoor_air_was_blocked: bool | None = None
        self._door_open_timers: dict[str, Any] = {}
        self._door_open_timer_expiry: dict[str, str] = {}
        # Issue #645: last_changed timestamps known to be a reconnect/availability blip
        # (old_state was unavailable/unknown, not a genuine off->on transition) rather than
        # a real door-open event — see _async_door_window_changed()/_sensor_debounce_pending().
        self._sensor_reconnect_blip_last_changed: dict[str, Any] = {}

        # Overnight pre-cool phase (Issue #258): scheduled once per warming-trend day
        self._pre_cool_trigger_scheduled: bool = False
        self._pre_cool_trigger_cancel: Any | None = None
        self._pre_cool_status: str | None = None  # surfaced in status API
        self._pre_cool_trigger_dt: datetime | None = None  # full tz-aware trigger datetime
        self._pre_cool_target: float | None = None  # pre-cool ceiling target temp
        # Issue #1378: PreCoolDecision (waking date, modifier, deciding day's high/low) of the night the pending/last
        # trigger was decided for. Survives the 23:59 day reset while that night is still ahead; after midnight the
        # night is re-checked on the fresh forecast for its waking day, not on D+1's "tomorrow" (D+2).
        self._pre_cool_decided: PreCoolDecision | None = None
        # #437 follow-up: tracks natural_vent_active across _emit_event() calls so a
        # True->False transition (nat-vent genuinely exiting, any of its 6 real exit
        # paths) can pull a pending pre-cool trigger earlier instead of leaving it on
        # the STATIC classification-time schedule.
        self._nat_vent_was_active: bool = False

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
        self._thermal_model: dict = {}
        self._last_predicted_indoor: list[dict] = []
        # Issue #874: retry-style escalation for hourly-forecast-interpolation failures.
        # Streak resets on success; not persisted, so it naturally resets on coordinator restart.
        self._hourly_interp_unavailable_streak: int = 0
        # Issue #874: dedup window for the "WHF _fan_active=True but physical state=off"
        # stale-flag warning, shared by both _compute_whf_status() and _compute_fan_status()
        # so the same real drift condition logs at most once per 60s regardless of which
        # function (or how many times either function) is called per update cycle.
        self._whf_stale_flag_warned_at: datetime | None = None
        # Issue #988: dedup window for the HVAC-fan-mode sibling of the warning above
        # ("HVAC fan _fan_active=True but thermostat reports fan off"). Kept as its own field,
        # not shared with _whf_stale_flag_warned_at, because FAN_MODE_BOTH can have both
        # conditions live at the same time and one must not suppress logging the other.
        self._hvac_fan_stale_flag_warned_at: datetime | None = None
        self._pred_archive: dict[int, float] = {}

        # Observe-only mode: when disabled, automation still runs but skips actions
        self._automation_enabled: bool = True
        # Issue #1545: the "Thermal learning" switch (default on) and its after-heat tail; persisted like the flag above
        self._thermal_learning = ThermalLearningPause()
        self._thermal_learning_reminded = False  # the 7-day Repairs reminder is raised (in memory; re-derived at start)
        # Issue #1880: the recalibration notice's last trip and "Ignore forever" flag (saved, RECAL_NOTICE_STATE_KEY)
        self._recal_notice = RecalNotice()

        # HVAC runtime tracking
        self._hvac_on_since: datetime | None = None
        # Issue #912: separate on-since timer + session-mode memory so a thermostat
        # fan_only run is tracked (and reported) distinctly from real heat/cool
        # runtime. self._hvac_session_mode persists the mode decided at turn-on
        # (previously only a local variable) so flush-time logic can consult it.
        self._thermostat_fan_only_on_since: datetime | None = None
        self._hvac_session_mode: str | None = None
        self._hvac_session_entity: str | None = None  # Issue #1546: the source whose run the session is
        # Owner decision 2026-11-13: a run exists only when the thermostat reports heating/cooling. For the notice of a
        # thermostat that never does: the climate entity watched, the heat/cool-mode seconds since its last
        # heating/cooling report, and whether it ever reported one (persisted as ``hvac_action_report``).
        self._hvac_report_watch: dict[str, Any] = {}
        # Issues #1566-#1568: what this zone's thermostat(s) were observed to do, per device fingerprint (persisted as
        # ``thermostat_profiles``); the timestamp of the last evidence sample; the last profile line logged.
        self._thermostat_profiles = ThermostatProfileStore()
        self._thermostat_profile_last_ts: float | None = None
        self._thermostat_profile_logged: tuple[Any, ...] | None = None
        # epoch seconds of the last burner/compressor stop (heating/cooling -> anything else), for the blower overrun
        self._last_compressor_stop_ts: float | None = None
        self._last_outdoor_temp: float | None = None  # most recent outdoor reading for gate checks
        # Issue #1032: dedicated-outdoor-sensor fallback state. `_reason` is the live status (drives the
        # Settings text); `_announced` is what the Activity Log last reported, so events fire on transitions only.
        self._outdoor_sensor_fallback_reason: str | None = None
        self._outdoor_sensor_fallback_announced: str | None = None
        self._outdoor_sensor_fallback_since: datetime | None = None
        # Issue #1033: per-zone indoor sensor failure episodes (roles: primary, sleep).
        self._indoor_primary_fallback_reason: str | None = None
        self._indoor_primary_fallback_announced: str | None = None
        self._indoor_primary_fallback_since: datetime | None = None
        self._indoor_sleep_fallback_reason: str | None = None
        self._indoor_sleep_fallback_announced: str | None = None
        self._indoor_sleep_fallback_since: datetime | None = None
        self._structural_watchdog_warned: bool = False  # Issue #1532: in-memory, once per run (nothing stored)
        self._startup_hvac_initialized: bool = False  # Issue #96: prevents repeated late-start init
        self._untracked_fan_active: bool = False  # Issue #331 follow-up: entry/exit dedup for fan_running_untracked
        self._fan_state_entity_unavailable_warned: bool = False  # Issue #359: WHF Type 2 fallback warning dedup
        # Issue #1144: one-shot armed when a door/window sensor goes unavailable, so the WHF safety
        # check re-runs once it has been unknown for the 60 s benefit of the doubt (cancelled on shutdown).
        self._whf_unknown_sensor_cancel: Callable[[], None] | None = None
        self._lead_in_recheck_cancel: Callable[[], None] | None = None  # Issue #1535: the lead-in fan re-check
        self._dropped_change_recheck_cancel: Callable[[], None] | None = None  # Issue #1603: dropped change re-check
        self._dropped_change: dict[str, Any] | None = None  # Issue #1603: what the re-check will judge again
        self._whf_release_reclassify_cancel: Callable[[], None] | None = None  # Issue #1215
        self._whf_safety_started_at: datetime | None = None
        # Issue #1389: set up during Home Assistant's own start (not a reload) -- an unreadable door/window
        # sensor's 60 s grace waits for HA to finish starting (_whf_sensors_readable_at), since a group helper
        # or a slow integration reads unavailable until then.
        self._whf_ha_starting: bool = False
        self._whf_sensors_readable_at: datetime | None = None
        # Issue #1288: when the fan (physically on) and the compressor (heating/cooling) were first seen on together.
        self._whf_overlap_since: datetime | None = None
        # Issue #1178: when the whole-house-fan entity last woke from unavailable/unknown (a reconnect, not a press).
        self._whf_reconnect_changed_at: datetime | None = None
        # Issue #805: transient (not persisted) entity-health transition tracker, keyed by
        # config_key -> {"status": str, "first_seen": datetime, "last_notified": datetime}.
        # Not persisted across restarts by design — a restart re-evaluates from scratch,
        # which is desirable since a restart is itself the most common way an entity
        # reappears (and is exactly when "still missing" should notify fresh, not wait
        # out a stale reminder window from before the restart).
        self._entity_health_state: dict[str, dict[str, Any]] = {}
        self._last_commanded_fan_state: bool | None = None  # Issue #361: command-only mode — last on/off commanded
        # Issue #495: last QuietCool RF remote event.* state (== the event's own timestamp)
        # that was actually acted on — dedups a stale unavailable->restore re-announcing an
        # old event as if it were a fresh press. Not persisted: a stale restore right after
        # restart is already covered by _suppress_during_startup_coalescing.
        self._last_fan_remote_event_ts: str | None = None
        # Issue #519: pending burst accumulator for combining a single physical remote
        # interaction (e.g. speed + timer confirmed as separate packets moments apart) into
        # one decision. None when no burst is pending. Session-only, never persisted.
        self._fan_remote_burst: _PendingFanRemoteBurst | None = None
        self._fan_remote_burst_cancel: Callable[[], None] | None = None
        # Issue #1198: a flushed press whose fan still reads off waits REMOTE_CONFIRM_SECONDS for the
        # fan to report on before it is recorded as an override. One slot, last press wins.
        self._fan_remote_confirm_burst: _PendingFanRemoteBurst | None = None
        self._fan_remote_confirm_cancel: Callable[[], None] | None = None
        # Issue #519: resolved sibling ambient-speed sensor entity_id (via entity/device
        # registry, keyed off CONF_FAN_REMOTE_ENTITY). Cached once found; a miss is NEVER
        # cached (the registry can populate asynchronously at startup — see
        # _resolve_fan_remote_speed_sensor()).
        self._fan_remote_speed_sensor_eid: str | None = None
        # Issue #1230 R1: temperature sensors on the climate entity's own device (chart_log ``indoor_sensors``), cached
        # with the monotonic time they were resolved; see ``_companion_temp_sensors``.
        self._companion_temp_sensors_cache: tuple[tuple[str, ...], float] | None = None
        # Issue #1414: the same cache pattern for any (entity, device class, exclude non-room) lookup (chart humidity).
        self._companion_sensors_cache: dict[tuple[str, str, bool], tuple[tuple[str, ...], float]] = {}
        # Issue #1230 R1b: the same candidates + 'finer' latch feed the resolver for control; shared with the engine.
        self._companion = CompanionSensors()
        self.automation_engine.indoor_companion = self._companion
        # Issue #1676: the thermostat's recalibration after a heating shutdown, shared with the engine the same way.
        self._recal = ThermostatRecal()
        self.automation_engine.indoor_recal = self._recal
        # Issue #1826: the welcome-home text names the zone when two or more zones exist.
        self.automation_engine.welcome_zone_name = self._welcome_zone_name
        # Issue #1690 / #1689: the decision dew point's state (all event-loop writes; the readers are pure): the
        # reconnect memory shared with the outdoor temperature path, the 15-minute samples, and the humid latches.
        self._reconnect_watch = ReconnectWatch()
        self._dew_point_history = DewPointHistory(timedelta(minutes=HUMIDITY_MEDIAN_WINDOW_MINUTES))
        self._humid_latch_state: dict[str, bool] = {}
        with contextlib.suppress(Exception):
            self._companion_temp_sensors()  # resolve the candidates now so the first reading already knows them
        # Funnel state (``_refresh_indoor_sensor_health``): the companion in use now / last announced, and the
        # one-time ambiguity note. Event loop only.
        self._indoor_companion_in_use: str | None = None
        self._indoor_companion_reason: str | None = None
        self._indoor_companion_ambiguous_logged: bool = False
        # Issue #1230 R1c / #1455: the source CA last announced per reading ("indoor" temperature, "humidity:<role>"),
        # a key is absent until its first announcement. Event loop only (see _announce_source).
        self._sources_announced: dict[str, str | None] = {}
        self._indoor_source_announced_role: str | None = None
        self._indoor_source_companions_seen: set[str] = set()
        self._indoor_source_left_sleep_failed: bool = False
        self._indoor_source_announced_recal: bool = False
        self._last_violation_check: datetime | None = None
        # Solar phase offset (Issue #147)
        self._solar_phase_offset: float = THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT

        # GitHub issues cache — separate TTL for open vs closed issues
        self._github_open_cache: list[dict] | None = None
        self._github_open_cache_ts: float = 0.0
        self._github_closed_cache: list[dict] | None = None
        self._github_closed_cache_ts: float = 0.0

        # Occupancy state machine
        self._occupancy_mode: str = OCCUPANCY_HOME
        self._occupancy_away_since: datetime | None = None
        self._unsub_occupancy_listeners: list[Any] = []
        self._occupancy_away_timer_cancel: Any | None = None
        # Issue #1739: last real (on/off) effective value per toggle entity, so an unavailable/unknown toggle keeps
        # it; the 60 s confirmation timer for a toggle change that would move the mode (and the entity that armed it).
        self._occupancy_toggle_last_known: dict[str, bool] = {}
        self._occupancy_mode_restored: bool = False  # a same-day occupancy mode was restored from disk
        self._occupancy_toggle_confirm_cancel: Any | None = None
        self._occupancy_toggle_confirm_entity: str | None = None
        self._occupancy_toggle_confirm_mode: str | None = None  # the mode the pending confirmation would move to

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
            sensor_check=self._any_sensor_open,
            # Issue #1181: the pause-ENDING read -- open, or dark with its last real reading open.
            sensor_hold_check=self._any_sensor_holding_open,
            # Issue #504: lets check_natural_vent_conditions()'s idle_open branch tell
            # whether any currently-open monitored sensor is still within its
            # CONF_SENSOR_DEBOUNCE settle window. Issue #623: _door_open_timers alone
            # raced against the event listener that populates it — see
            # _sensor_debounce_pending()'s docstring for why last_changed is also
            # checked.
            sensor_debounce_pending=self._sensor_debounce_pending,
            # Issue #1227: per-sensor "open and past its own delay" for every HVAC-changing decision.
            sensor_settled_open=self._any_sensor_settled_open,
            # Issue #1289: per-sensor "reads open (not dark) and past its own delay" -- the nat-vent START read.
            sensor_open_settled=self._any_sensor_open_and_settled,
            emit_event=self._emit_event,
            # the engine ignores the callback's return value, so the task this lambda returns is dropped as before
            request_refresh=cast(Callable[[], None], lambda: self.hass.async_create_task(self.async_request_refresh())),
            push_card_status=self._push_override_card_status,
            # Issue #359: post-grace fan check callback — called by engine when any
            # grace period expires.
            post_grace_fan_check=self._on_post_grace_fan_check,
            # Issue #1390: re-run the reconcile once its deferred turn-off can land.
            deferred_reconcile=self._on_deferred_reconcile,
            # Issue #423: physical fan ground-truth callbacks for
            # _reconcile_fan_physical_drift().
            get_fan_physical_state=self._get_fan_physical_state,
            is_recent_fan_command=self._is_recent_fan_command,
            # Issue #495: reclassify callback — called by _release_whf_and_reclassify()
            # when a manual/remote WHF session ends, reusing the existing fan-off
            # reassert path (Issue #359 Fix A) so the thermostat converges on CA's
            # current classification rather than a blindly-restored, potentially
            # hours-stale captured mode.
            reclassify=self._on_whf_release_reclassify,
            # Issue #1144: ground-truth snapshot for the WHF safety enforcer.
            get_whf_safety_snapshot=self._build_whf_safety_snapshot,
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
        self._note_equipment_activity(new_state.attributes.get("hvac_action"), old_state.attributes.get("hvac_action"))
        if (
            is_session_running(old_state.state, old_action)
            and not is_session_running(new_state.state, new_action)
            and getattr(self, "_hvac_session_mode", None) is not None
            and getattr(self, "_hvac_session_entity", None) == entity
        ):
            # the run that started while this source led ends here (it is no longer the lead); a run of the other
            # source (Both, or a hand change) never ends a session that belongs to the source in use
            await self._track_hvac_runtime_edges(old_state, new_state, entity=entity)
        if entity == self.config.get("climate_entity") and (
            is_hvac_compressor_active(new_action) or is_hvac_compressor_active(old_action)
        ):
            self._note_hvac_action_reported()  # the main thermostat reports its runs wherever it is in the routing
        if entity == self.config.get("climate_entity") and not self._startup_coalesce_active:
            # the main thermostat's own reading is the room temperature (climate fallback, or a companion source
            # resolved from it): its changes drive the reactive checks even while the other source leads
            _new_t = new_state.attributes.get("current_temperature")
            if _new_t is not None and _new_t != old_state.attributes.get("current_temperature"):
                if self.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK) == TEMP_SOURCE_CLIMATE_FALLBACK:
                    self._refresh_indoor_sensor_health()
                await self._async_run_temp_reactive_checks()

    def _whf_check_after_other_thermostat(self, event: Event) -> None:
        """The whole-house fan's safety check once ``sources`` has handled a change of the thermostat not in use, as
        ``_whf_safety_after_event`` runs it after the coordinator's own listeners. Never raises."""
        try:
            _whf_after_thermostat_event(self, event)
        except Exception:  # noqa: BLE001 - a safety hook must never break the listener it follows
            _LOGGER.debug("WHF safety post-listener hook failed", exc_info=True)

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
            if engine.command_adjustments_applied():
                await decide(self, engine.release_command_adjustments)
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
            self._request_whf_safety_check("automation_enabled")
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
                outcome = engine.reconcile_stop_early(dt_util.now())
                if outcome == "restarted":
                    decided.append("the early turn-down had started and is re-evaluated against the new bedtime")
                elif outcome == "kept":
                    decided.append("the early turn-down had already started and stays")
            decided.extend(self._replan_pre_cool_for_new_times())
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
                decided.extend(self._replan_pre_cool_for_new_times())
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

    def _replan_pre_cool_for_new_times(self) -> list[str]:
        """Re-plan a pending overnight pre-cool after a wake-up time or bedtime change; what was already decided."""
        if not getattr(self, "_pre_cool_trigger_scheduled", False):
            return []
        trigger = getattr(self, "_pre_cool_trigger_dt", None)
        if trigger is None or trigger <= dt_util.now():
            return ["tonight's pre-cool has already started and is kept"]
        self._cancel_pre_cool_trigger()
        self._pre_cool_trigger_scheduled = False
        self._pre_cool_trigger_dt = None
        self._pre_cool_target = None
        self._pre_cool_status = None
        self._maybe_schedule_pre_cool()
        if self._pre_cool_trigger_scheduled:
            return ["the overnight pre-cool was re-planned"]
        return [
            "no overnight pre-cool is planned for the new time (it has passed or is not needed); the old one is dropped"
        ]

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
        self._unsub_listeners.append(
            async_track_time_change(
                self.hass,
                self._async_send_briefing_scheduled,
                hour=briefing_time.hour,
                minute=briefing_time.minute,
                second=0,
            )
        )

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

        # Issue #1144: cheap always-on WHF safety tick (rule 1 within 30 s). Returns immediately unless the
        # whole-house fan is physically on, so it costs two state reads per 15 s on every other install.
        self._whf_safety_started_at = dt_util.utcnow()
        self._unsub_listeners.append(
            async_track_time_interval(
                self.hass,
                self._zone_scoped_sync(self._async_whf_safety_tick),
                timedelta(seconds=15),
            )
        )
        # Issue #1389: on HA's own start the door/window sensors are not readable yet (unavailable until their
        # integration loads); the unreadable-sensor grace starts once HA has started. A reload (HA running) is
        # unchanged: the sensors are already loaded, so their own ages are the truth.
        if getattr(self.hass, "is_running", True) is False:
            self._whf_ha_starting = True
            self._unsub_listeners.append(async_at_started(self.hass, self._zone_scoped_sync(self._on_whf_ha_started)))

        # Listeners: door/window sensors (resolve groups into individual sensors)
        self._resolved_sensors = self._resolve_monitored_sensors()
        self._subscribe_door_window_listeners()

        # Listeners: occupancy toggles
        self._subscribe_occupancy_listeners()
        # Issue #1565: each TOU schedule's enable entity (a change re-resolves the schedules at once). Started here and
        # not with the other parts: reading the hours waits for Home Assistant, and that must stay before the
        # thermostat listeners below are on.
        self.tou.watch_conditions()
        await self.tou.async_start_hours()  # Issue #891: before the first plan
        await self._comfort_period_watch.async_start()  # Issue #2004: before the first plan
        _restored_engine_mode = self.automation_engine._occupancy_mode
        self._seed_unresolved_toggles_from_restored_mode()  # Issue #1739
        self._occupancy_mode = self._compute_occupancy_mode()
        # Issue #1984: a change of occupancy while Home Assistant was off counts from now
        if self._occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            self.tou.left()
        else:
            self.tou.arrived(dt_util.now())
        # Issue #1354: the live toggles win over a restored mode (the engine is single, no shadow engine to sync).
        # A restore from another day no longer carries the mode, and a same-day one may be stale.
        self.automation_engine.set_occupancy_mode(self._occupancy_mode)
        if _restored_engine_mode != self._occupancy_mode:
            _LOGGER.info(
                "Occupancy at startup: engine %s -> live toggles %s", _restored_engine_mode, self._occupancy_mode
            )
        if self._occupancy_mode not in {OCCUPANCY_HOME, OCCUPANCY_GUEST} and self._occupancy_away_since is None:
            # Count away minutes from startup. No 15-minute away timer and no handle_occupancy_*() here: the
            # setback reaches the thermostat through the normal plan application (startup coalesce).
            self._occupancy_away_since = dt_util.now()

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
        # Listener: the "Outdoor air not suitable" entity (Issue #1867)
        self._subscribe_outdoor_air_listener()

        # Listeners: fan entity (for detecting manual fan overrides)
        fan_entity = self.config.get(CONF_FAN_ENTITY)
        if fan_entity:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass,
                    fan_entity,
                    self._zone_scoped(self._async_fan_entity_changed),
                )
            )

        # Listeners: fan state entity (Issue #359: WHF Type 2 dual-entity support)
        # When a separate physical-state entity is configured and differs from the command entity,
        # register an additional listener so physical on/off transitions are detected.
        _fan_state_entity = self.config.get(CONF_FAN_STATE_ENTITY)
        if _fan_state_entity and _fan_state_entity != fan_entity:
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass,
                    _fan_state_entity,
                    self._zone_scoped(self._async_fan_entity_changed),
                )
            )

        # Listeners: fan RF remote event entity (Issue #486). Optional — when unset, no
        # subscription is created and behavior is byte-for-byte unchanged from before this
        # feature existed. See docs/fan-remote-spec.md for the firmware event contract.
        fan_remote_entity = self.config.get(CONF_FAN_REMOTE_ENTITY)
        if fan_remote_entity:
            # Issue #1198: seed the last-seen event timestamp from the entity's current state, so a
            # later unavailable -> restored re-announcement of the SAME press is a duplicate even if
            # no event was acted on since this coordinator started (memory-only; never persisted).
            _remote_now = self.hass.states.get(fan_remote_entity)
            if _remote_now is not None and not is_unavailable_state(_remote_now.state):
                self._last_fan_remote_event_ts = _remote_now.state
            self._unsub_listeners.append(
                async_track_state_change_event(
                    self.hass,
                    fan_remote_entity,
                    self._zone_scoped(self._async_fan_remote_changed),
                )
            )

        # Issue #361: log fan control mode (state-feedback vs command-only) at startup
        _fan_mode_cfg = self.config.get(CONF_FAN_MODE, "")
        if _fan_mode_cfg not in ("", "none", None, FAN_MODE_DISABLED):
            _feedback_mode = "state-feedback" if self._fan_state_feedback_enabled() else "command-only"
            _LOGGER.info(
                "Fan control mode: %s (fan_entity=%s, fan_state_entity=%s, fan_state_feedback=%s)",
                _feedback_mode,
                self.config.get(CONF_FAN_ENTITY, ""),
                self.config.get(CONF_FAN_STATE_ENTITY, ""),
                self._fan_state_feedback_enabled(),
            )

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
                self._refresh_indoor_sensor_health()  # Issue #1033: unconditional, not fan-gated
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
                if ae._fan_active or ae._natural_vent_active:
                    self.hass.async_create_task(
                        decide(
                            self,
                            ae.fan_thermostat_check,
                            indoor=self._get_indoor_temp(),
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
        # configured, _get_indoor_temp() swaps to it during the sleep window — but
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
        # the shared outdoor value (Status, engine copy, windows gate) via _refresh_outdoor_temp();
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
                    self._reconnect_watch_for().note(
                        _outdoor_temp_entity, event.data.get("old_state"), event.data.get("new_state")
                    )
                self._refresh_outdoor_temp(min_delta_f=0.1)
                ae = self.automation_engine
                if ae._fan_active or ae._natural_vent_active:
                    self.hass.async_create_task(
                        decide(
                            self,
                            ae.fan_thermostat_check,
                            indoor=self._get_indoor_temp(),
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
        await decide(self, self.automation_engine.start_min_fan_runtime_cycles)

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

        # Issue #1880: the occupant's Unignore of the recalibration notice drops "Ignore forever"; a deleted notice
        # drops it too (the next trip is a new notice).
        @callback
        def _on_issue_registry_updated(event: Event[EventIssueRegistryUpdatedData]) -> None:
            self._on_recal_issue_updated(event.data)

        self._unsub_listeners.append(
            self.hass.bus.async_listen(
                EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, self._zone_scoped_sync(_on_issue_registry_updated)
            )
        )

        self._perf_start()
        self._log_narrow_setpoint_bands()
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

    def _log_narrow_setpoint_bands(self) -> None:
        """Name a narrow or inverted setpoint band as the cause of what follows from it (Issue #1514).

        Setup warns about these (``setpoint_combinations``, Issue #1347) and saves them on a second submit. What follows
        from them is expected (owner ruling 2026-11-10): heat and AC taking turns, and at night natural ventilation
        aiming at ``sleep_heat + hysteresis``, which a sleep band narrower than that puts outside the band. Logged once
        per start (a reload re-runs setup) so the cause is in the log next to the behaviour.
        """
        state = self.hass.states.get(self.config.get("climate_entity", ""))
        attrs: Mapping[str, Any] = (state.attributes or {}) if state is not None else {}
        modes = attrs.get("hvac_modes")
        supports_heat = supports_cool = None
        if isinstance(modes, (list, tuple)) and modes:
            supports_heat = any(m in modes for m in ("heat", "heat_cool", "auto"))
            supports_cool = any(m in modes for m in ("cool", "heat_cool", "auto"))
        values = {k: self.config.get(k) for k in BAND_LABELS} | {
            k: self.config.get(k) for k in ("comfort_cool", "setback_cool", "sleep_cool")
        }
        for field, key in narrow_band_findings(
            values, supports_heat=supports_heat, supports_cool=supports_cool
        ).items():
            label = BAND_LABELS.get(field, field)
            _LOGGER.warning(
                "Setpoint band '%s' is %s (setup warns under a %.0f F gap; it was saved after that warning). Expected "
                "while it is in force: the heat and AC may take turns%s",
                label,
                "inverted: heat at or above cool" if key == WARN_BAND_INVERTED else "narrow",
                MIN_HEAT_COOL_GAP_F,
                ", and overnight natural ventilation may aim outside the sleep band" if label == "sleep" else "",
            )

    @callback
    def _async_whf_safety_tick(self, now: datetime) -> None:
        """15 s WHF safety tick (Issue #1144): ask the enforcer only while the fan is physically on."""
        self._whf_safety_tick_body()

    def _whf_safety_tick_body(self) -> None:
        """The tick's logic, undecorated so unit tests can run it (``@callback`` is a MagicMock in the stub layer)."""
        if self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return
        if self._get_fan_physical_state() is not True:
            return
        self._request_whf_safety_check("tick")

    def _request_whf_safety_check(self, trigger: str) -> None:
        """Queue a WHF safety check on the engine (Issue #1144). Sync, never raises into a listener."""
        engine = getattr(self, "automation_engine", None)
        if engine is None:
            return
        try:
            self._whf_rule2_overlap_for_s()  # Issue #1288: every trigger moves the overlap clock, checked or not
        except Exception:
            _LOGGER.debug("WHF rule-2 overlap tracking failed", exc_info=True)
        try:
            decide_sync(self, engine.request_whf_safety_check, trigger)
        except Exception:
            _LOGGER.warning("WHF safety check request failed: trigger=%s", trigger, exc_info=True)

    def _whf_rule2_overlap_for_s(self) -> float | None:
        """Seconds the fan has read physically on beside a heating/cooling thermostat, continuously (Issue #1288).

        Ground truth only: the fan's physical reading (a command-only fan never overlaps here) and the thermostat's
        live mode plus ``hvac_action``. The clock starts at the first observation of both together -- every WHF
        trigger (fan and thermostat state changes, including an ``hvac_action``-only change, and the 15 s tick)
        passes through here -- and resets the moment either reads off. Feeds the rule-2 state backstop.
        """
        fan_mode = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        state = self._guard_climate_state()
        both = (
            fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH)
            and state is not None
            and state.state in WHF_ACTIVE_HVAC_MODES
            and is_hvac_compressor_active(state.attributes.get("hvac_action"))
            and self._get_fan_physical_state() is True
        )
        if not both:
            self._whf_overlap_since = None
            return None
        now = dt_util.utcnow()
        since = getattr(self, "_whf_overlap_since", None)
        if not isinstance(since, datetime):
            since = self._whf_overlap_since = now
        return max(0.0, (now - since).total_seconds())

    def _whf_sensor_readings(self) -> tuple[tuple[SensorReading, ...], list[str]]:
        """The one reading of the door/window sensors for every "is the house sealed" judge (Issue #1177).

        Feeds the WHF safety enforcer's snapshot, Climate Advisor's own fan-start gate, the ceiling guard's
        "the fan cannot run" test and the P9 promise reading, so they cannot disagree. A sensor that is
        unavailable/unknown carries ``unknown_for_s`` (``house_is_sealed`` counts it open for 60 s, closed
        after); a MISSING entity is aged from ``_whf_safety_started_at`` the same way (an unknown start counts as
        past the grace). Returns the readings and the ids of sensors that have been unreadable past the grace.
        """
        now = dt_util.utcnow()
        started = getattr(self, "_whf_safety_started_at", None)
        since_start = max(0.0, (now - started).total_seconds()) if isinstance(started, datetime) else None
        readable_for = self._whf_sensor_readable_for_s(now)
        readings: list[SensorReading] = []
        stale: list[str] = []
        for sensor_id in getattr(self, "_resolved_sensors", []) or []:
            state = self.hass.states.get(sensor_id)
            changed = getattr(state, "last_changed", None)
            age = max(0.0, (now - changed).total_seconds()) if isinstance(changed, datetime) else None
            reading = sensor_reading(
                state=state.state if state is not None else None,
                is_open=self._state_is_open(state),
                age_s=age,
                since_start_s=since_start,
                readable_for_s=readable_for,
            )
            readings.append(reading)
            if reading.unknown_for_s is not None and reading.unknown_for_s > WHF_SENSOR_UNKNOWN_GRACE_S:
                stale.append(sensor_id)
        return tuple(readings), stale

    def _whf_sensor_readable_for_s(self, now: datetime) -> float | None:
        """Seconds the door/window sensors have been readable, for the unreadable-sensor grace (Issue #1389).

        0.0 while Home Assistant is still starting (a sensor reading unavailable then is still loading, not
        dead), the seconds since HA started once it has, and None when this integration was set up with HA
        already running (a reload: no clamp, the sensors' own ages decide as before).
        """
        if getattr(self, "_whf_ha_starting", False):
            return 0.0
        readable_at = getattr(self, "_whf_sensors_readable_at", None)
        if isinstance(readable_at, datetime):
            return max(0.0, (now - readable_at).total_seconds())
        return None

    @callback
    def _on_whf_ha_started(self, _hass: Any = None) -> None:
        """Home Assistant finished starting: the unreadable-sensor grace starts now (Issue #1389).

        A sensor still unreadable gets its 60 s from here, and the safety check re-runs when it ends so a
        genuinely dead sensor on a sealed house is still acted on (seconds later than before, not never).
        """
        self._whf_ha_starting = False
        self._whf_sensors_readable_at = dt_util.utcnow()
        readings, _stale = self._whf_sensor_readings()
        if any(r.unknown_for_s is not None for r in readings):
            _LOGGER.info(
                "WHF safety: Home Assistant started with a door/window sensor still unreadable — its 60 s grace"
                " starts now (Issue #1389)"
            )
            self._arm_whf_unknown_sensor_check()

    def _build_whf_safety_snapshot(self) -> WhfSafetySnapshot:
        """Ground truth for the WHF safety enforcer (Issue #1144): fan state and age, sensor readings.

        A sensor that is unavailable/unknown/missing carries ``unknown_for_s`` (the enforcer counts it open
        for 60 s, closed after). Ages come from HA's own ``last_changed``, so they survive anything this
        integration does to its internal flags.
        """
        now = dt_util.utcnow()

        def _age(state: Any) -> float | None:
            changed = getattr(state, "last_changed", None)
            if isinstance(changed, datetime):
                return max(0.0, (now - changed).total_seconds())
            return None

        readings, stale = self._whf_sensor_readings()

        fan_state_id = self.config.get(CONF_FAN_STATE_ENTITY) or self.config.get(CONF_FAN_ENTITY)
        fan_state = self.hass.states.get(fan_state_id) if fan_state_id else None
        if fan_state is None or fan_state.state in ("unavailable", "unknown"):
            fan_state = self.hass.states.get(self.config.get(CONF_FAN_ENTITY) or "") or fan_state
        fan_on = self._get_fan_physical_state()
        fan_on_for_s = _age(fan_state) if fan_state is not None else None
        return WhfSafetySnapshot(
            fan_on=fan_on,
            fan_on_for_s=fan_on_for_s,
            sensors=readings,
            stale_names=tuple(stale),
            occupant_fan_on_at=self._occupant_fan_on_at_from_ground_truth(fan_on, fan_on_for_s),
            occupant_hvac_on_at=self._occupant_hvac_on_at_from_ground_truth(),
            overlap_for_s=self._whf_rule2_overlap_for_s(),
        )

    def _occupant_fan_on_at_from_ground_truth(self, fan_on: bool | None, fan_on_for_s: float | None) -> datetime | None:
        """When the occupant turned the whole-house fan on, from its physical on-time (Issue #1144).

        Event-based fan-override detection can be skipped -- startup coalescing (Issue #491, seed 7000031: 5
        minutes of AC beside the fan) or another fan override already active (Issue #1168: a blower override
        under ``both`` makes the fan listener ignore the WHF turning on) -- and then no WHF-press stamp exists, so
        the enforcer's newest-action-wins rule 2 could not see the fan-on as newer than the AC. This ground-truth
        stamp is the state-based backstop for every such case; the engine prefers its own press stamp when it has
        one. Climate Advisor's own fan activity never counts (owner decision 7): a CA-owned fan
        (``_fan_active`` / nat-vent) or an on-transition within ``WHF_OWN_COMMAND_ECHO_S`` of CA's last real
        fan command is not an occupant action. A fan that was already on when Home Assistant started has no
        transition to date, so it yields no stamp.
        """
        ae: AutomationEngine | None = self.automation_engine  # None on a partially built coordinator (tests)
        if ae is None:
            return None
        if fan_on is not True or fan_on_for_s is None or ae._fan_active or ae._natural_vent_active:
            return None
        on_at = dt_util.now() - timedelta(seconds=fan_on_for_s)
        if not self._transition_after_startup(on_at):
            return None
        own = ae._fan_toggle_command_time
        if isinstance(own, datetime) and abs((on_at - own).total_seconds()) <= WHF_OWN_COMMAND_ECHO_S:
            return None
        # Issue #1178: an entity that woke from unavailable/unknown already on was reconnected, not pressed.
        reconnected = getattr(self, "_whf_reconnect_changed_at", None)
        if isinstance(reconnected, datetime) and abs((on_at - reconnected).total_seconds()) <= WHF_OWN_COMMAND_ECHO_S:
            return None
        return on_at

    def _occupant_hvac_on_at_from_ground_truth(self) -> datetime | None:
        """When the occupant turned HVAC on (heat/cool/heat_cool/auto), from the thermostat's mode age (Issue #1144).

        The mirror of ``_occupant_fan_on_at_from_ground_truth``: thermostat override detection is suppressed
        during startup coalescing (Issue #321), so ``handle_manual_override`` never stamps the occupant's HVAC-on
        and rule 2 would wrongly let an OLDER fan win over it (the enforcer would suppress the occupant's heat).
        Climate Advisor's own mode writes never count: a mode change within ``WHF_OWN_COMMAND_ECHO_S`` of CA's last
        HVAC command is CA's.
        """
        ae = self.automation_engine
        if not getattr(self, "_startup_coalesce_active", False) or ae is None:
            return None
        state = self.hass.states.get(self._control_climate_entity())
        changed = getattr(state, "last_changed", None) if state is not None else None
        if state is None or state.state not in WHF_ACTIVE_HVAC_MODES or not isinstance(changed, datetime):
            return None
        if not self._transition_after_startup(changed):
            return None
        for own in (ae._last_commanded_hvac_time, ae._hvac_command_time):
            if isinstance(own, datetime) and abs((changed - own).total_seconds()) <= WHF_OWN_COMMAND_ECHO_S:
                return None
        return changed

    def _transition_after_startup(self, when: datetime) -> bool:
        """True when ``when`` is a real state change after this integration started (not a restored state)."""
        started = getattr(self, "_whf_safety_started_at", None)
        if not isinstance(started, datetime):
            return True
        return when > started

    def _arm_whf_unknown_sensor_check(self) -> None:
        """Re-run the WHF safety check once a just-unavailable sensor passes the 60 s grace (Issue #1144)."""
        if self._whf_unknown_sensor_cancel is not None:
            self._whf_unknown_sensor_cancel()

        @callback
        def _fire(_now: Any) -> None:
            self._whf_unknown_sensor_cancel = None
            self._request_whf_safety_check("sensor_unavailable")

        self._whf_unknown_sensor_cancel = _call_later(
            self, WHF_SENSOR_UNKNOWN_GRACE_S + 1.0, self._zone_scoped_sync(_fire)
        )

    @callback
    def _async_thermal_sample_tick(self, now: datetime) -> None:
        """Sample active thermal observations on the 5-min tick."""
        self._refresh_outdoor_temp()
        # Issue #1230 R3a: an engine event marked the timeline stale (override, grace, pause): re-evaluate now.
        self.timeline.tick()
        self._push_windows_recommendation()  # Issue #1749: a live reading moved since the cycle (writes only on change)
        # Issue #1211 (O4): the planned window period can end with the clock; nothing else fires then.
        self._schedule_planned_window_exit_check()
        # Issue #1128: the household promises' heartbeat (a 45 minute rule cannot ride a 30 minute poll).
        self.watch.tick()
        # Issue #1033: health monitoring must never abort thermal sampling.
        try:
            self._refresh_indoor_sensor_health()
        except Exception:
            _LOGGER.warning("Indoor sensor health refresh failed on thermal tick; sampling continues", exc_info=True)
        # Issue #1037: the one periodic, source-independent place that can notice the indoor
        # reading returning after a blind-fan stop (the stop cancels the engine's own backstop,
        # and the climate-attribute / sleep-sensor listeners don't fire for a dedicated sensor).
        # Separate from the #1033 funnel above, which must never call into the engine.
        try:
            _indoor_now = self._get_indoor_temp()
            if _indoor_now is not None:
                self.automation_engine.note_indoor_available(_indoor_now)
        except Exception:
            _LOGGER.warning("Blind-fan recovery check failed on thermal tick; sampling continues", exc_info=True)
        self.chart.tick_heating_output()  # Issue #1987 (never raises)
        self.chart.tick_neighbour()  # Issue #1986 (never raises)
        self.cycles.tick()  # Issue #1512: coast windows that elapsed, outdoor, flags
        self.source_learning.observe(dt_util.now())  # Issue #1546 (part 2): which source runs (never raises)
        self._tick_thermal_learning(dt_util.now())  # Issue #1545: end of the after-heat tail, the 7-day reminder
        self._tick_recal_notice(dt_util.now())  # Issue #1880: delete the recalibration notice after a quiet week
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
            self._sample_humidity_facts(dt_util.now())
        except Exception:  # noqa: BLE001 - a humidity sample must never break thermal sampling
            _LOGGER.debug("dew point sample failed", exc_info=True)
        self.window_advice.tick()  # Issues #1692 / #1876: close-the-windows notices, after the sample (never raises)
        if self.awake is not None:
            self.awake.tick(dt_util.now())  # Issue #2008: an awake schedule that stays unreadable
        if (getattr(self, "config", None) or {}).get(CONF_OUTDOOR_AIR_BLOCK_ENTITY):
            self._spawn(self._async_outdoor_air_update("tick"))  # Issue #1867: the stop's backstop (never raises)
        if humid_overcool_enabled(getattr(self, "config", None)):
            # Issue #1694: the humid-overcool decision on the same tick as its latch (option on only).
            self._spawn(self._async_overcool_tick())
        try:  # owner decision 2026-11-13: watch for a thermostat that never reports heating/cooling
            self._tick_hvac_action_watch()
        except Exception:  # noqa: BLE001 - a notice must never break thermal sampling
            _LOGGER.debug("hvac action watch failed", exc_info=True)
        try:  # Issues #1566-#1568: learn what this thermostat's fan modes do from its own reports
            self._tick_thermostat_profile()
            self._thermostat_profile_tick_failed = False
        except Exception:  # noqa: BLE001 - learning must never break thermal sampling
            # WARNING once per failure streak, DEBUG while it continues (a persistent fault would flood every 5 min).
            _log = _LOGGER.debug if getattr(self, "_thermostat_profile_tick_failed", False) else _LOGGER.warning
            _log("Thermostat profile tick failed; thermal sampling continues", exc_info=True)
            self._thermostat_profile_tick_failed = True
        self.observations.sample()

    def _refresh_outdoor_temp(self, min_delta_f: float = 0.0) -> None:
        """Refresh the shared outdoor value between 30-min cycles (Issues #511, #1032).

        Called by the 5-min tick (all sources) and by the dedicated-sensor state listener
        (``min_delta_f=0.1`` so a chatty sensor does not fan out entity updates for sub-0.1°F
        changes). Weather-service installs refresh the interpolated estimate (#511). Sensor /
        input_number installs re-read the sensor — this is also the only periodic check that can
        notice a stale/frozen sensor, since a frozen sensor emits no state changes (#1032). Before
        #1032 sensor installs were skipped here on the false premise that their listener already
        kept them live; that listener only acted while the fan / nat-vent was active.
        """
        source = self.config.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE)
        weather_entity = self.config.get("weather_entity")
        weather_state = self.hass.states.get(weather_entity) if weather_entity else None
        # Issue #1337: with the weather service down, a weather fallback would be the 65°F placeholder (an unavailable
        # entity has no temperature). The sensor or the kept forecast is used instead, else the last value stays.
        weather_down = weather_state is None or is_unavailable_state(weather_state.state)
        if source in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            weather_attrs = weather_state.attributes if weather_state else {}
        elif weather_state:
            weather_attrs = weather_state.attributes
        else:
            weather_attrs = {}
        value = self._get_outdoor_temp(weather_attrs, weather_down=weather_down)
        if value is None:
            return
        previous = getattr(self, "_last_outdoor_temp", None)
        if min_delta_f > 0 and previous is not None and abs(value - previous) < min_delta_f:
            return
        self._apply_outdoor_temp(value, record_history=False)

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
        # getattr: partially built coordinators (tests via __new__) have no archive. Kept in the self.<attr>.<method>
        # shape so the tests/test_executor_offload.py AST guard still sees it.
        if getattr(self, "_v3_archive", None) is not None:  # Issue #1492: same contract (load() never raises)
            await self._executor_job(self._v3_archive.load)
        await self.cycles.async_load()  # Issue #1512: same contract
        await self.v4.async_load()  # Issue #1230 R1: same contract
        await self.emitter.async_load()  # Issue #1775: a no-op for a forced-air zone
        if isinstance(self.source_learning, SourceLearningLive):
            await self.source_learning.async_load()  # Issue #1546 (part 2): never raises; one thermostat: reads nothing
        await self._executor_job(self.learning.load_state)
        state = await self._executor_job(self._state_persistence.load)

        # Issue #1356: investigation reports are their own file, not part of the state file, so they load on
        # every restore -- including the one with no state file at all (before the `if not state` return).
        if self.claude_client:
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
            _watch = state.get("hvac_action_report")
            if isinstance(_watch, dict) and _watch.get("entity") == self.config.get("climate_entity"):
                self._hvac_report_watch = {
                    "entity": _watch.get("entity"),
                    "unreported_s": float(_watch.get("unreported_s") or 0.0),
                    "ever_reported": bool(_watch.get("ever_reported", False)),
                }
        # Issues #1566-#1568: what each thermostat's fan modes were observed to do, kept across restarts and releases
        # (never re-learned from scratch). Loaded into the same store the engine's provider reads.
        with _restored_part("thermostat profiles"):
            if isinstance(state.get("thermostat_profiles"), dict):
                if not isinstance(getattr(self, "_thermostat_profiles", None), ThermostatProfileStore):
                    self._thermostat_profiles = ThermostatProfileStore()
                self._thermostat_profiles.load(state["thermostat_profiles"])
        with _restored_part("companion fan"):
            self._restore_companion_proven(state.get("companion_proven"))  # Issue #1775
        with _restored_part("room comfort"):
            self._restore_room_comfort(state.get("room_comfort"))  # Issue #1587: carries its own day; today's only
        with _restored_part("record of yesterday"):
            if state_date == yesterday_str and state.get("today_record"):
                try:
                    recovered = DailyRecord.from_dict(state["today_record"])
                    self._apply_estimated_cost(recovered)
                    self.learning.record_day(recovered)
                    await self._executor_job(self.learning.save_state)
                    _LOGGER.info("Recovered yesterday's record during startup")
                except (TypeError, KeyError) as err:
                    _LOGGER.warning("Failed to recover yesterday's record: %s", err)

        # Restore AI stats regardless of date boundary — monthly budget and cumulative
        # counters must persist across reboots. Daily counters self-correct via
        # _reset_daily_counters_if_needed() inside restore_persistent_stats().
        # Issue #1336: the client is shared by every zone, so only the first zone's saved stats are applied (every
        # zone saves the same install-wide counters).
        with _restored_part("AI counters"):
            if self.claude_client and not getattr(self.claude_client, "stats_restored", False):
                ai_stats = state.get("ai_stats")
                if ai_stats and isinstance(ai_stats, dict):
                    self.claude_client.restore_persistent_stats(ai_stats)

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
                self._sensor_last_readings().update(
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
            self._thermal_learning = ThermalLearningPause.from_state(state.get(THERMAL_LEARNING_STATE_KEY))
        with _restored_part("recalibration notice"):
            self._restore_recal_notice(state.get(RECAL_NOTICE_STATE_KEY))  # Issue #1880, regardless of date
        if self._thermal_learning.enabled:
            self._clear_thermal_learning_reminder()  # a notice left by an earlier run is stale
        else:
            _LOGGER.info(
                "Thermal learning pause restored (switch off since %s) from state saved %s",
                self._thermal_learning.off_since,
                state.get("last_saved"),
            )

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

        # Automation state. restore_state() does not restore _natural_vent_active or the classification
        # (its own documented clean-slate design); the fan-activity hints it keeps feed
        # reconcile_fan_on_startup().
        auto_state = state.get("automation_state", {})
        with _restored_part("automation state"):
            if auto_state:
                decide_sync(self, self.automation_engine.restore_state, auto_state)

        # Grace state is cleared by restore_state() (clean-slate design, Issue #282).
        # The coordinator does not reschedule grace timers on restart.

        # Prediction archive (Issue #1359): time-stamped (epoch keys) and self-expiring, so restored on any
        # restart. Entries older than the 7-day expiry used in the update cycle are dropped.
        raw_archive = None if unit_changed else state.get("pred_archive")
        with _restored_part("prediction archive"):
            if isinstance(raw_archive, dict):
                restored: dict[int, float] = {}
                for k, v in raw_archive.items():
                    try:
                        restored[int(k)] = float(v)
                    except ValueError, TypeError:
                        continue
                _archive_expire_cutoff = int((dt_util.now() - timedelta(days=7)).timestamp())
                self._pred_archive = {k: v for k, v in restored.items() if k >= _archive_expire_cutoff}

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
        record_data = state.get("today_record")
        with _restored_part("record of today"):
            if record_data:
                try:
                    self._today_record = DailyRecord.from_dict(record_data)
                except (TypeError, KeyError) as err:
                    _LOGGER.warning("Failed to restore today's record: %s", err)

        # Briefing state
        with _restored_part("briefing"):
            briefing = state.get("briefing_state", {})
            self._briefing_sent_today = briefing.get("sent_today", False)
            # Issue #1341: the stored English plus (new in this version) the message it was rendered from, so the text
            # re-renders in the current language. A state saved before this has no message: it shows its stored English.
            self._last_briefing = _restore_briefing_text(briefing.get("last_text", ""), briefing.get("last_msg"))
            self._last_briefing_short = _restore_briefing_text(
                briefing.get("last_text_short", ""), briefing.get("last_msg_short")
            )
            self._briefing_day_type = briefing.get("briefing_day_type")
            self._briefing_today_high = briefing.get("briefing_today_high")
            self._briefing_windows_recommended = briefing.get("briefing_windows_recommended")
            # Issue #1692: missing (a state saved before 0.9.76) = written while not blocking
            self._briefing_humid_blocking = bool(briefing.get("briefing_humid_blocking", False))
            # Issue #1867: missing (a state saved before 1.0.29) = written while not blocking
            self._briefing_outdoor_air_blocking = bool(briefing.get("briefing_outdoor_air_blocking", False))
            _restored_nat_vent_cutoff = briefing.get("briefing_nat_vent_cutoff")
            try:
                self._briefing_nat_vent_cutoff = (
                    datetime.fromisoformat(_restored_nat_vent_cutoff) if _restored_nat_vent_cutoff else None
                )
            except TypeError, ValueError:
                self._briefing_nat_vent_cutoff = None
            self._briefing_nat_vent_cutoff_reason = briefing.get("briefing_nat_vent_cutoff_reason")
            _restored_evening_open_time = briefing.get("briefing_evening_open_time")
            try:
                self._briefing_evening_open_time = (
                    datetime.fromisoformat(_restored_evening_open_time) if _restored_evening_open_time else None
                )
            except TypeError, ValueError:
                self._briefing_evening_open_time = None

        # Occupancy state (same-day only; async_setup() then lets the live toggles win, Issue #1354) —
        # sync to engine so guards are active from startup (Issue #85)
        _saved_mode = state.get("occupancy_mode")
        self._occupancy_mode = _saved_mode if isinstance(_saved_mode, str) else OCCUPANCY_HOME
        self._occupancy_mode_restored = "occupancy_mode" in state  # Issue #1739: seeds unavailable toggles at startup
        self.automation_engine.set_occupancy_mode(self._occupancy_mode)
        away_since = state.get("occupancy_away_since")
        if away_since:
            try:
                self._occupancy_away_since = datetime.fromisoformat(away_since)
            except ValueError, TypeError:
                self._occupancy_away_since = None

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

        record_dict = None
        if self._today_record:
            from dataclasses import asdict

            record_dict = asdict(self._today_record)

        # getattr: partially built coordinators (tests) lack these.
        fetched_at = getattr(self, "_classification_fetched_at", None)
        nat_vent_cutoff = getattr(self, "_briefing_nat_vent_cutoff", None)
        evening_open_time = getattr(self, "_briefing_evening_open_time", None)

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
            "today_record": record_dict,
            "briefing_state": {
                "sent_today": self._briefing_sent_today,
                "last_text": str(self._last_briefing),
                "last_text_short": str(self._last_briefing_short),
                # Issue #1341: the message wire (None for a plain string), the language-neutral original.
                "last_msg": _briefing_msg_wire(self._last_briefing),
                "last_msg_short": _briefing_msg_wire(self._last_briefing_short),
                "briefing_day_type": self._briefing_day_type,
                "briefing_today_high": getattr(self, "_briefing_today_high", None),
                "briefing_windows_recommended": getattr(self, "_briefing_windows_recommended", None),
                "briefing_humid_blocking": getattr(self, "_briefing_humid_blocking", None),
                "briefing_outdoor_air_blocking": getattr(self, "_briefing_outdoor_air_blocking", None),  # #1867
                "briefing_nat_vent_cutoff": (nat_vent_cutoff.isoformat() if nat_vent_cutoff else None),
                "briefing_nat_vent_cutoff_reason": getattr(self, "_briefing_nat_vent_cutoff_reason", None),
                "briefing_evening_open_time": (evening_open_time.isoformat() if evening_open_time else None),
            },
            "automation_enabled": self._automation_enabled,
            THERMAL_LEARNING_STATE_KEY: self._thermal_learning.to_state(),  # Issue #1545 (additive key)
            RECAL_NOTICE_STATE_KEY: self._recal_notice_state().to_state(),  # Issue #1880 (additive key)
            BLOWER_BALANCE_STATE_KEY: self._blower_balance_state_for_save(),  # Issue #1587 step 4 (additive key)
            "occupancy_mode": self._occupancy_mode,
            "occupancy_away_since": (self._occupancy_away_since.isoformat() if self._occupancy_away_since else None),
            "ai_stats": self.claude_client.get_persistent_stats() if self.claude_client else {},
            "pred_archive": {str(k): v for k, v in self._pred_archive.items()},
            "hvac_action_report": {
                k: v for k, v in (getattr(self, "_hvac_report_watch", None) or {}).items() if k != "last_ts"
            },
            "thermostat_profiles": (  # Issues #1566-#1568
                self._thermostat_profiles.to_dict()
                if isinstance(getattr(self, "_thermostat_profiles", None), ThermostatProfileStore)
                else None
            ),
            "companion_proven": self._companion_proven_to_dict(),  # Issue #1775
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
            "sensor_last_real_reading": dict(self._sensor_last_readings()),
        }

    def _companion_proven_to_dict(self) -> dict[str, str]:
        """The proven finer companions as ``{companion entity: thermostat entity it was proven against}`` (#1775).

        A companion the device discovery no longer lists (removed or disabled) is dropped, also when the discovery
        found nothing at all, but only once a discovery has really run (``companion.discovered``: not an empty answer
        while HA is still starting), so a start-up race cannot erase the latch.
        """
        companion = getattr(self, "_companion", None)
        climate = (getattr(self, "config", None) or {}).get("climate_entity")  # getattr: bare-object test coordinators
        if companion is None or not isinstance(climate, str):
            return {}
        known = set(companion.entities)
        proven = list(companion.proven)  # a copy: this runs in the executor thread's save path too
        return {e: climate for e in sorted(proven) if not companion.discovered or e in known}

    def _restore_companion_proven(self, raw: Any) -> None:
        """Restore the proven set from the state file before the first resolution (#1775); a missing key is empty."""
        companion = getattr(self, "_companion", None)
        climate = (getattr(self, "config", None) or {}).get("climate_entity")
        if companion is None or not isinstance(raw, dict):
            return
        # No candidate filter here: discovery may not be ready yet; a removed companion is pruned on the next save.
        restored = {e for e, against in raw.items() if isinstance(e, str) and against == climate}
        if restored:
            companion.proven |= restored
            _LOGGER.info("Restored %d proven finer companion sensor(s) from the state file", len(restored))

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

    def _start_runtime_timer(self, mode: str) -> None:
        """Start (or restart) the on-since timer for a tracked session mode.

        Issue #912: single entry point for the four call sites (turn-on, glide,
        restart reconciliation) that need to arm the correct timer for
        ``mode`` — see ``_RUNTIME_TRACKING``.
        """
        on_since_attr, _field = self._RUNTIME_TRACKING[mode]
        setattr(self, on_since_attr, dt_util.now())

    def _flush_runtime_for_mode(self, mode: str | None) -> None:
        """Flush accumulated runtime for ``mode`` into today's record.

        Issue #912: generic replacement for a mode-blind flush — looks up the
        correct on-since attribute and ``DailyRecord`` field via
        ``_RUNTIME_TRACKING`` rather than always writing ``hvac_runtime_minutes``.
        No-ops silently if ``mode`` is ``None`` or not a tracked mode (e.g. a
        session that never resolved a mode).
        """
        if mode not in self._RUNTIME_TRACKING:
            return
        on_since_attr, field = self._RUNTIME_TRACKING[mode]
        on_since = getattr(self, on_since_attr)
        if on_since and self._today_record:
            now = dt_util.now()
            elapsed = seconds_since(on_since, now=now) / 60.0
            setattr(self._today_record, field, getattr(self._today_record, field) + elapsed)
            split_field = self._RUNTIME_MODE_FIELD.get(mode)
            if split_field:
                setattr(self._today_record, split_field, getattr(self._today_record, split_field) + elapsed)
            if mode == "cool" and self._overcool_humid_now(now):
                # Issue #1695: reported cooling while the house was humid by the verdict humid overcool engages on (the
                # 5-minute dew-point tick flushes a running cool session before taking its sample, so each slice gets
                # the verdict it ran under).
                self._today_record.hvac_cool_humid_runtime_minutes += elapsed
            setattr(self, on_since_attr, now)  # Reset to now for continued tracking

    def _overcool_humid_now(self, now: datetime) -> bool:
        """Whether humid overcool would call the house humid at ``now`` (Issue #1695): the one reader the decision
        uses (``humidity_facts.overcool_humid_from_facts`` on this coordinator's ``engine_facts``: the overcool humid
        latch, on at a 60 °F indoor dew point, off at or below 58 °F). Unknown or unreadable = not humid."""
        try:
            return overcool_humid_from_facts(self.engine_facts(now))[0]
        except Exception:  # noqa: BLE001 - runtime accounting must never break on a humidity read
            _LOGGER.debug("humid overcool verdict for runtime split failed", exc_info=True)
            return False

    def _runtime_today_for_mode(self, mode: str) -> float:
        """Return today's accumulated runtime (minutes) for a tracked session mode.

        Issue #912: adds the accumulated base runtime from today's record to the
        elapsed time of any session of ``mode`` currently in progress — the same
        "live, not just last-flushed" guarantee ``get_hvac_runtime_today()``
        (Issue #464) already provided for heat/cool, generalized so
        ``get_thermostat_fan_only_runtime_today()`` gets it for free.
        """
        on_since_attr, field = self._RUNTIME_TRACKING[mode]
        base = getattr(self._today_record, field) if self._today_record is not None else 0.0
        on_since = getattr(self, on_since_attr)
        if on_since is not None:
            base += seconds_since(on_since, now=dt_util.now()) / 60.0
        return round(base, 1)

    def _flush_hvac_runtime(self) -> None:
        """Flush accumulated heat/cool HVAC runtime to today's record.

        Issue #912: thin named wrapper kept so existing call sites/tests that
        reference ``_flush_hvac_runtime()`` by name don't need to change — real
        work now lives in the generic ``_flush_runtime_for_mode()``. Only
        flushes when the active session is heat or cool; a fan_only session's
        runtime is flushed separately (see the fan_only-specific call sites).
        """
        if self._hvac_session_mode in ("heat", "cool"):
            self._flush_runtime_for_mode(self._hvac_session_mode)

    def _glide_hvac_session_mode(self, new_mode: str) -> None:
        """Handle an in-place session-mode change with no intervening off-edge.

        Issue #912: a thermostat can move directly between heat/cool/fan_only
        (e.g. a post-heat-cycle fan_only purge) without ``hvac_action``/state
        ever passing through an "off" edge that the turn-on/turn-off branches
        would catch. Without this, the old mode's on-since timer keeps
        accumulating indefinitely under the wrong ``DailyRecord`` field — the
        most likely literal source of Issue #912's reported false runtime.
        No-ops if the mode didn't actually change.

        Observation continuity (Issue #912 follow-up): when the mode being left
        is ``"heat"`` or ``"cool"``, end its in-progress thermal observation the
        exact same way the real turn-off path does — by calling
        ``observations.end_hvac()`` for both HVAC observation types (mirrors
        the ``was_running and not is_running`` branch in
        ``_async_thermostat_changed``). That call commits (or rejects with a code) the run
        at this edge, using the indoor reading now — the glide is the off edge for
        the mode being left (Issue #1512). It is a no-op if the observation
        was already ended/abandoned elsewhere (e.g. the heat<->cool mid-session
        switch branch, which abandons explicitly before calling this). Gliding
        back INTO heat/cool later does not resume anything here — a fresh
        observation starts normally through the real turn-on path, exactly as
        if it were a new session; this method deliberately never calls
        ``observations.start_hvac()``.
        """
        old_mode = self._hvac_session_mode
        if old_mode == new_mode:
            return
        _LOGGER.info(
            "HVAC session mode glide %s -> %s (no off-edge) — splitting runtime tracking",
            old_mode,
            new_mode,
        )
        self._flush_runtime_for_mode(old_mode)
        if old_mode in self._RUNTIME_TRACKING:
            # Issue #912 follow-up (Toolsmith regression find): _flush_runtime_for_mode()
            # resets on_since to `now` rather than `None` — correct for its other call
            # site (a same-mode periodic flush that keeps a session running), wrong here
            # since the OLD mode's session has actually ended. Left uncleared, the old
            # mode's live getter (e.g. get_hvac_runtime_today()) keeps adding elapsed
            # time on top of the already-flushed total for the rest of the new mode's
            # session — a milder recurrence of the exact false-runtime bug this issue
            # exists to fix, in the live getter instead of the persisted field. Mirrors
            # the explicit `self._hvac_on_since = None` the real turn-off path already
            # does after its own flush.
            old_on_since_attr, _ = self._RUNTIME_TRACKING[old_mode]
            setattr(self, old_on_since_attr, None)
        if old_mode in ("heat", "cool"):
            for _hvac_ot in (OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL):
                self.observations.end_hvac(_hvac_ot)
        self._hvac_session_mode = new_mode
        self._start_runtime_timer(new_mode)

    def _resolve_monitored_sensors(self) -> list[str]:
        """Resolve all monitored sensor entity IDs.

        Returns the configured door_window_sensors list directly. Binary sensor
        groups in HA are themselves binary_sensor entities, so they can be
        monitored without expansion — their state reflects member states.
        """
        return list(self.config.get("door_window_sensors", []))

    def _subscribe_door_window_listeners(self) -> None:
        """Subscribe to state changes for all resolved door/window sensors."""
        for sensor_id in self._resolved_sensors:
            self._unsub_dw_listeners.append(
                async_track_state_change_event(
                    self.hass,
                    sensor_id,
                    self._zone_scoped(self._async_door_window_changed),
                )
            )

    def _unsubscribe_door_window_listeners(self) -> None:
        """Unsubscribe all door/window sensor listeners."""
        for unsub in self._unsub_dw_listeners:
            unsub()
        self._unsub_dw_listeners.clear()

    # ── Occupancy toggle methods ─────────────────────────────────────

    def _is_toggle_on(self, entity_id: str, invert: bool) -> bool:
        """Check if a toggle entity is effectively ON, respecting invert.

        Issue #1739: toggles shared with HomeKit drop to ``unavailable``/``unknown`` (or the entity is briefly
        missing) for reasons that have nothing to do with anyone coming or going. Such a state is not a reading:
        the toggle keeps its last real on/off value. Only a toggle that never reported one (and was not seeded from
        the restored mode, see ``_seed_unresolved_toggles_from_restored_mode``) counts as OFF.
        """
        state = self.hass.states.get(entity_id)
        if not state or is_unavailable_state(state.state):
            known = self._occupancy_toggle_last_known.get(entity_id)
            if state:
                _LOGGER.warning(
                    "Occupancy toggle %s is %s — keeping last known value: %s",
                    entity_id,
                    state.state,
                    "none, treating as OFF" if known is None else ("on" if known else "off"),
                )
            return bool(known)
        raw_on = state.state == "on"
        effective = not raw_on if invert else raw_on
        self._occupancy_toggle_last_known[entity_id] = effective
        return effective

    def _seed_unresolved_toggles_from_restored_mode(self) -> None:
        """Issue #1739: at startup, a toggle with no real reading takes the value the restored mode implies.

        Without it an unavailable vacation toggle at startup computes OFF and a same-day restored vacation mode would
        flip to home (and send a welcome). Only a same-day restored mode counts (``_occupancy_mode_restored``); with
        nothing restored the toggle keeps the old behaviour (OFF). The seed lives in the same last-known store, so a
        toggle that stays unavailable keeps it until it reports. That store is not persisted itself: the same-day
        restored mode is what the seed is derived from, and a restore from another day carries no mode at all.
        """
        if not self._occupancy_mode_restored:
            return
        mode = self._occupancy_mode
        implied = {
            CONF_GUEST_TOGGLE: mode == OCCUPANCY_GUEST,
            CONF_VACATION_TOGGLE: mode == OCCUPANCY_VACATION,
            CONF_HOME_TOGGLE: mode in (OCCUPANCY_HOME, OCCUPANCY_GUEST),
        }
        for conf_key, effective_on in implied.items():
            entity_id = self.config.get(conf_key)
            if not entity_id or entity_id in self._occupancy_toggle_last_known:
                continue
            state = self.hass.states.get(entity_id)
            if state is not None and not is_unavailable_state(state.state):
                continue  # it reports a real value: that is read as usual
            self._occupancy_toggle_last_known[entity_id] = effective_on
            _LOGGER.info(
                "Occupancy toggle %s has no reading at startup — assuming %s from the restored %s mode",
                entity_id,
                "on" if effective_on else "off",
                mode,
            )

    def _compute_occupancy_mode(self) -> str:
        """Compute effective occupancy mode from toggle entities (priority order).

        Issue #744 (strangler-fig completion Phase 4): resolves each toggle's
        effective boolean via ``self._is_toggle_on()`` (still the only HA-state
        touchpoint — reads ``hass.states`` and applies the invert flag), then
        delegates the guest > vacation > home/away priority decision itself to
        ``occupancy_priority.decide_occupancy_priority()``, a pure leaf. Not flag-
        gated — see that module's own docstring for why this extraction needed no
        A/B shadow proof (it was already effectively pure).
        """
        cfg = self.config
        guest_entity: str | None = cfg.get(CONF_GUEST_TOGGLE)
        vacation_entity: str | None = cfg.get(CONF_VACATION_TOGGLE)
        home_entity: str | None = cfg.get(CONF_HOME_TOGGLE)
        inputs = OccupancyPriorityInputs(
            guest_configured=bool(guest_entity),
            guest_on=bool(guest_entity and self._is_toggle_on(guest_entity, cfg.get(CONF_GUEST_TOGGLE_INVERT, False))),
            vacation_configured=bool(vacation_entity),
            vacation_on=bool(
                vacation_entity and self._is_toggle_on(vacation_entity, cfg.get(CONF_VACATION_TOGGLE_INVERT, False))
            ),
            home_configured=bool(home_entity),
            home_on=bool(home_entity and self._is_toggle_on(home_entity, cfg.get(CONF_HOME_TOGGLE_INVERT, False))),
        )
        return decide_occupancy_priority(inputs)

    def _subscribe_occupancy_listeners(self) -> None:
        """Subscribe to state changes for all configured occupancy toggles."""
        for conf_key in OCCUPANCY_TOGGLE_KEYS:
            entity_id = self.config.get(conf_key)
            if entity_id:
                self._unsub_occupancy_listeners.append(
                    async_track_state_change_event(
                        self.hass,
                        entity_id,
                        self._zone_scoped(self._async_occupancy_toggle_changed),
                    )
                )

    def comfort_period_windows(self, now: datetime, ahead: timedelta) -> tuple[tuple[datetime, datetime, str], ...]:
        """The comfort periods drawn in a schedule helper from ``now`` on, as (start, end, name) (Issue #2004)."""
        live = live_periods(self.config)
        if live is None:
            return ()
        return tuple((a, b, p.name or p.entity) for a, b, p in live.windows(now, now + ahead))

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
        self._cancel_occupancy_toggle_confirm()
        self._unsubscribe_occupancy_listeners()
        self._subscribe_occupancy_listeners()
        self.tou.watch_conditions()
        self._spawn(self._async_main_zone_settings_changed())
        return True

    async def _async_main_zone_settings_changed(self) -> None:
        await self.tou.async_start_hours()  # Issue #891
        await self._apply_confirmed_occupancy_change("main_zone")
        await self.async_request_refresh()

    async def _reapply_classification_after_tou_change(self) -> None:
        """The regular cycle's classification pass, run now because the time-of-use bank/widening ended early.

        The same write the next 30-minute cycle would make (Issue #1405 bank end; Issue #1565 enable entity off).
        """
        await decide(
            self,
            self.automation_engine.apply_classification,
            self._current_classification,
            predicted_indoor=self.control_predicted_indoor(),
            indoor_temp=self._get_indoor_temp(),
            tou_bank_owns_setpoint=self.tou.bank_owns_setpoint(),
            nat_vent_cutoff=self.window_advice.cutoff,
            nat_vent_cutoff_already_reached=self.window_advice.cutoff_already_reached,
        )

    def _unsubscribe_occupancy_listeners(self) -> None:
        """Unsubscribe all occupancy toggle listeners."""
        for unsub in self._unsub_occupancy_listeners:
            unsub()
        self._unsub_occupancy_listeners.clear()

    def _cancel_occupancy_away_timer(self) -> None:
        """Cancel any pending occupancy away setback timer."""
        if self._occupancy_away_timer_cancel:
            self._occupancy_away_timer_cancel()
            self._occupancy_away_timer_cancel = None
            _LOGGER.debug("Occupancy away timer cancelled")
        _engine = getattr(self, "automation_engine", None)
        if _engine is not None:
            _engine.set_away_setback_pending(False)  # Issue #1433: no timer, nothing waits for it

    def _cancel_occupancy_toggle_confirm(self) -> None:
        """Cancel a pending occupancy toggle confirmation (Issue #1739; getattr: partially built coordinators)."""
        cancel = getattr(self, "_occupancy_toggle_confirm_cancel", None)
        if cancel:
            cancel()
            _LOGGER.debug("Occupancy toggle confirmation cancelled")
        self._occupancy_toggle_confirm_cancel = None
        self._occupancy_toggle_confirm_entity = None
        self._occupancy_toggle_confirm_mode = None

    async def _async_occupancy_toggle_changed(self, event: Event) -> None:
        """Handle an occupancy toggle state change (Issue #1739: a change must hold for 60 s before it acts).

        The mode is recomputed now only to decide whether to arm (or re-arm) the confirmation; the move itself, with
        all of its side effects, happens in ``_apply_confirmed_occupancy_change`` once the toggles still say so.
        """
        entity_id = event.data.get("entity_id", "unknown")
        new_mode = self._compute_occupancy_mode()
        pending = getattr(self, "_occupancy_toggle_confirm_cancel", None) is not None

        if new_mode == self._occupancy_mode:
            if pending:
                armed_by = self._occupancy_toggle_confirm_entity
                self._cancel_occupancy_toggle_confirm()
                _LOGGER.info(
                    "Occupancy toggle change reverted within %ds — mode stays %s (trigger: %s, first change: %s)",
                    OCCUPANCY_TOGGLE_CONFIRM_SECONDS,
                    new_mode,
                    entity_id,
                    armed_by,
                )
            return  # No effective change

        if pending and getattr(self, "_occupancy_toggle_confirm_mode", None) == new_mode:
            # An event that leaves the pending target unchanged (an attribute update, a toggle dropping to
            # unavailable and keeping its last value, a toggle the priority ignores) is no new reading: the window
            # keeps running, so a chatty entity cannot hold off a real change for ever.
            _LOGGER.debug(
                "Occupancy toggle event: confirmation of %s -> %s already pending (trigger: %s)",
                self._occupancy_mode,
                new_mode,
                entity_id,
            )
            return

        self._cancel_occupancy_toggle_confirm()  # a change to another mode restarts the window
        _LOGGER.info(
            "Occupancy toggle change %s -> %s waiting %ds for confirmation (trigger: %s)",
            self._occupancy_mode,
            new_mode,
            OCCUPANCY_TOGGLE_CONFIRM_SECONDS,
            entity_id,
        )

        @callback
        def _occupancy_toggle_confirm_expired(_now: Any) -> None:
            self._occupancy_toggle_confirm_cancel = None
            trigger = self._occupancy_toggle_confirm_entity or "unknown"
            self._occupancy_toggle_confirm_entity = None
            self._occupancy_toggle_confirm_mode = None
            self._spawn(self._apply_confirmed_occupancy_change(trigger))

        self._occupancy_toggle_confirm_entity = entity_id
        self._occupancy_toggle_confirm_mode = new_mode
        self._occupancy_toggle_confirm_cancel = _call_later(
            self,
            OCCUPANCY_TOGGLE_CONFIRM_SECONDS,
            self._zone_scoped_sync(_occupancy_toggle_confirm_expired),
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

    def _occupancy_toggle_snapshot(self) -> dict[str, str]:
        """``{toggle entity id: its state now}`` for the configured home / vacation / guest toggles (never raises)."""
        snapshot: dict[str, str] = {}
        for conf_key in OCCUPANCY_TOGGLE_KEYS:
            entity_id = self.config.get(conf_key)
            if not entity_id:
                continue
            state = self.hass.states.get(entity_id)
            snapshot[str(entity_id)] = str(state.state) if state is not None else "missing"
        return snapshot

    def _emit_occupancy_mode_changed(self, old_mode: str, new_mode: str, trigger_entity: str) -> None:
        """One ``occupancy_mode_changed`` Activity row per confirmed occupancy change, in BOTH directions (Issue #1826).

        Why: a "Welcome home" that arrives while the occupant is away left only a chart row and INFO logs, so nobody
        could tell which toggle moved the mode. Carries the entity whose change was confirmed and the state of every
        configured toggle at that moment. Observational: nothing reads it back, and it never raises into the change.
        """
        try:
            self._emit_event(
                "occupancy_mode_changed",
                {
                    "zone": self._indoor_zone_title(),
                    "old_occupancy": old_mode,
                    "new_occupancy": new_mode,
                    "trigger_entity": trigger_entity,
                    "toggle_states": self._occupancy_toggle_snapshot(),
                },
            )
        except Exception:  # noqa: BLE001 - an observability row must never abort the occupancy change
            _LOGGER.debug("occupancy_mode_changed event failed", exc_info=True)

    async def _apply_confirmed_occupancy_change(self, trigger_entity: str) -> None:
        """Move the occupancy mode if the toggles still differ from it after the confirmation window (Issue #1739)."""
        new_mode = self._compute_occupancy_mode()

        if new_mode == self._occupancy_mode:
            _LOGGER.debug("Occupancy toggle confirmation: mode already %s — nothing to do", new_mode)
            return

        old_mode = self._occupancy_mode
        _LOGGER.info(
            "Occupancy mode changed: %s -> %s (trigger: %s)",
            old_mode,
            new_mode,
            trigger_entity,
        )

        # Track away minutes
        now = dt_util.now()
        present_modes = {OCCUPANCY_HOME, OCCUPANCY_GUEST}
        was_present = old_mode in present_modes
        is_present = new_mode in present_modes

        if was_present and not is_present:
            # Leaving home
            self._occupancy_away_since = now
            # Issue #1984: until the away timer sets the house back, an arrival's usual temperatures stay
            self.tou.left(now + timedelta(minutes=away_delay_minutes(self.config)))
        elif not was_present and is_present:
            # Cancel pending away setback timer
            self._cancel_occupancy_away_timer()
            self.tou.arrived(now)  # Issue #1984: before any band is resolved for the new occupancy
            # Returning home
            if self._occupancy_away_since and self._today_record:
                elapsed = seconds_since(self._occupancy_away_since, now=now) / 60.0
                self._today_record.occupancy_away_minutes += elapsed
                _LOGGER.debug(
                    "Away duration: %.1f minutes added to daily record",
                    elapsed,
                )
            self._occupancy_away_since = None

        self._occupancy_mode = new_mode
        # Issue #85: sync occupancy mode to engine immediately so guards
        # take effect even before the delayed away timer fires
        self.automation_engine.set_occupancy_mode(new_mode)
        self.arrival.occupancy_changed(old_mode, new_mode)  # Issue #1981
        self._emit_occupancy_mode_changed(old_mode, new_mode, trigger_entity)  # Issue #1826 (observability)
        if was_present and not is_present:
            await self.fireplace.everyone_left()  # Issue #1545: everyone left with the fireplace on
        # Issue #1826: the bedroom sensor stops (or starts) counting with the occupancy: switch the room's reading
        # and announce it now, so the next decision (the remote loop's step on a return home) reads the right sensor.
        try:
            self._refresh_indoor_sensor_health()
        except Exception:  # noqa: BLE001 - must never skip the occupancy handler, chart row or save
            _LOGGER.debug("indoor sensor health refresh after occupancy change failed", exc_info=True)
        # Issue #1230 R3a: an occupancy change regenerates the timeline (shadow; never raises).
        self.timeline.run("occupancy")

        # Issue #1405: a Home/Guest bank's end timer never fires into another occupancy.
        self.tou.cancel_home_end()

        # Issue #1826: the welcome-home log line names the toggle whose confirmed change this is
        self.automation_engine.occupancy_trigger_entity = trigger_entity
        try:
            # Call appropriate automation handler
            if new_mode == OCCUPANCY_VACATION:
                self._cancel_occupancy_away_timer()
                await self._run_occupancy_handler(OCCUPANCY_VACATION)
            elif new_mode == OCCUPANCY_AWAY:
                delay_minutes = away_delay_minutes(self.config)
                delay_seconds = delay_minutes * 60
                _LOGGER.info(
                    "Starting %d-minute occupancy away timer before applying setback",
                    delay_minutes,
                )
                self._cancel_occupancy_away_timer()

                async def _apply_away_setback() -> None:
                    await self._run_occupancy_handler(OCCUPANCY_AWAY)
                    self.chart.add_occupancy_row("occupancy_setback")  # Issue #1425: the band changes here
                    self._push_occupancy_card_status()

                @callback
                def _occupancy_away_timer_expired(_now: Any) -> None:
                    self._occupancy_away_timer_cancel = None
                    self.automation_engine.set_away_setback_pending(False)  # Issue #1433: the setback is due now
                    _LOGGER.info("Occupancy away timer expired — applying setback")
                    self.hass.async_create_task(_apply_away_setback())

                self._occupancy_away_timer_cancel = _call_later(
                    self,
                    delay_seconds,
                    self._zone_scoped_sync(_occupancy_away_timer_expired),
                )
                # Issue #1433: until the timer expires no other path (the 30-minute cycle, bedtime, pre-cool, a
                # time-of-use start) sends the setback; the thermostat stays on the home band the chart draws (#1425).
                self.automation_engine.set_away_setback_pending(True)
            elif new_mode in present_modes:
                self._cancel_occupancy_away_timer()
                # Issue #899: occupancy left away/vacation — cancel any pending TOU T_start
                # guard timer rather than leaving it to fire later against a mode it no longer
                # applies to.
                self.tou.cancel_away_start()
                await self._run_occupancy_handler(new_mode)
        finally:
            self.automation_engine.occupancy_trigger_entity = None

        # Issue #1425: a chart row at the change itself, so the Away strip and the band start and end when you left
        # and came home, not at the next 30-minute poll.
        self.chart.add_occupancy_row("occupancy_change")
        self._push_occupancy_card_status()
        await self._async_save_state()

    # ── End occupancy methods ──────────────────────────────────────

    def _cancel_all_debounce_timers(self) -> None:
        """Cancel all pending door/window debounce timers.

        Called when a manual HVAC override is detected so that orphaned
        debounce timers for still-open sensors cannot interfere with the
        manual grace period.
        """
        if self._door_open_timers:
            _LOGGER.info(
                "Cancelling %d pending debounce timer(s) due to manual override",
                len(self._door_open_timers),
            )
            for cancel in self._door_open_timers.values():
                cancel()
            self._door_open_timers.clear()
            self._door_open_timer_expiry.clear()

    def _state_is_open(self, state: Any) -> bool:
        """Return True when an HA contact-sensor State (or None) reads 'open', respecting polarity.

        Shared by ``_is_sensor_open`` (the live read) and ``_async_door_window_changed``
        (the event's ``old_state``) so both agree on what "open" means (Issue #1048
        change 19) — an unavailable/unknown/missing state is never open.
        """
        if not state:
            return False
        if self.config.get(CONF_SENSOR_POLARITY_INVERTED, False):
            return bool(state.state == "off")
        return bool(state.state == "on")

    def _sensor_real_reading(self, state: Any) -> str | None:
        """The one definition of a door/window sensor's REAL reading: ``"open"``, ``"closed"``, or ``None``.

        Issue #1181. ``None`` means the sensor is dark (unavailable, unknown or missing): it says nothing
        about the door or window. ``_state_is_open`` stays the one definition of what "open" means (polarity);
        this adds only the dark case on top of it.
        """
        if not state or state.state not in ("on", "off"):
            return None
        return "open" if self._state_is_open(state) else "closed"

    def _sensor_last_readings(self) -> dict[str, str]:
        """Last REAL reading (``"open"``/``"closed"``) per door/window sensor; persisted (Issue #1181).

        Created lazily so the partially-built coordinators several tests use keep working.
        """
        readings: dict[str, str] = self.__dict__.setdefault("_sensor_last_real_reading", {})
        return readings

    def _record_sensor_reading(self, entity_id: str, state: Any) -> bool:
        """Remember a sensor's last real reading. Dark states are ignored. True when the record changed."""
        reading = self._sensor_real_reading(state)
        last = self._sensor_last_readings()
        if reading is None or last.get(entity_id) == reading:
            return False
        _LOGGER.debug(
            "Contact sensor last real reading recorded: %s — %s (was %s)", entity_id, reading, last.get(entity_id)
        )
        last[entity_id] = reading
        return True

    def _sync_sensor_last_readings(self) -> bool:
        """Record every configured sensor's live real reading and drop records of removed sensors.

        A dark sensor keeps its old record. True when anything changed (the caller persists).
        """
        last = self._sensor_last_readings()
        changed = False
        for sensor_id in list(last):
            if sensor_id not in self._resolved_sensors:
                del last[sensor_id]
                changed = True
        for sensor_id in self._resolved_sensors:
            changed = self._record_sensor_reading(sensor_id, self.hass.states.get(sensor_id)) or changed
        return changed

    def _sensor_holds_open(self, entity_id: str) -> bool:
        """True when this sensor must keep a door/window pause alive (Issue #1181, owner decision D1).

        The ONE authoritative question for every pause-ending / HVAC-restoring decision: a sensor holds the
        pause when it reads open, or when it is dark and its last real reading was open. A dark sensor whose
        last real reading was closed, or that never reported, does not hold anything -- and no dark sensor
        ever STARTS a pause (starting asks ``_is_sensor_open``, which keeps counting a dark sensor closed).
        """
        if self._is_sensor_open(entity_id):
            return True
        if self._sensor_real_reading(self.hass.states.get(entity_id)) is not None:
            return False  # readable and not open: closed
        return self._sensor_last_readings().get(entity_id) == "open"

    def _any_sensor_holding_open(self) -> bool:
        """True when any monitored sensor holds a door/window pause (see ``_sensor_holds_open``)."""
        return any(self._sensor_holds_open(s) for s in self._resolved_sensors)

    def _is_sensor_open(self, entity_id: str) -> bool:
        """Check if a door/window sensor is in the 'open' state, respecting polarity."""
        return self._state_is_open(self.hass.states.get(entity_id))

    def _is_recent_hvac_command(self, threshold_seconds: float = 3.0) -> bool:
        """Check if an HVAC command was issued very recently (race guard)."""
        cmd_time = self.automation_engine._hvac_command_time
        if cmd_time is None:
            return False
        return seconds_since(cmd_time, now=dt_util.now()) < threshold_seconds

    def _is_recent_temp_command(self, threshold_seconds: float = 30.0) -> bool:
        """Check if a temperature setpoint command was issued recently (race guard)."""
        cmd_time = self.automation_engine._temp_command_time
        if cmd_time is None:
            return False
        return seconds_since(cmd_time, now=dt_util.now()) < threshold_seconds

    def _is_recent_fan_command(self, threshold_seconds: float = 30.0) -> bool:
        """Check if a fan command was issued recently (race guard).

        Adding a new fan-state listener (physical entity, RF remote, or otherwise)?
        This is the shared echo-suppression primitive — call it before treating any
        transition/event as external. Current call sites: coordinator.py ~3627/3785/3862
        (see the Issue #417 sibling list at ~3621), coordinator.py ~4029
        (_async_fan_entity_changed), and coordinator.py ~4106 (_async_fan_remote_changed,
        Issue #567). Missing this guard on a new listener has shipped as a production bug
        twice (#417, #567) — don't add a third.
        """
        cmd_time = self.automation_engine._fan_command_time
        if cmd_time is None:
            return False
        return seconds_since(cmd_time, now=dt_util.now()) < threshold_seconds

    def _any_sensor_open(self) -> bool:
        """Return True if any monitored contact sensor is currently open."""
        return any(self._is_sensor_open(s) for s in self._resolved_sensors)

    def _sensor_in_debounce(self, entity_id: str) -> bool:
        """True while THIS sensor is open and still inside its own open delay (Issue #1227).

        Same signals as ``_sensor_debounce_pending`` (the timer registry, plus last_changed for the
        #623 registration race and the #645 reconnect-blip exclusion), asked for one sensor.
        """
        if entity_id in self._door_open_timers:
            return True
        if not self._is_sensor_open(entity_id):
            return False
        state = self.hass.states.get(entity_id)
        last_changed = getattr(state, "last_changed", None) if state else None
        if last_changed is None or self._sensor_reconnect_blip_last_changed.get(entity_id) == last_changed:
            return False
        debounce_sec = self.config.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS)
        return bool((dt_util.now() - last_changed).total_seconds() < debounce_sec)

    def _any_sensor_settled_open(self) -> bool:
        """True when any monitored sensor holds open AND is past its OWN delay (Issue #1227).

        Per sensor, never house-wide: a window open for hours stays open while a second door is still
        inside its delay, and a door opened moments ago is not open yet even if another window is settled.
        """
        return any(self._sensor_holds_open(s) and not self._sensor_in_debounce(s) for s in self._resolved_sensors)

    def _any_sensor_open_and_settled(self) -> bool:
        """True when any monitored sensor READS open (not dark) AND is past its OWN delay (Issue #1289).

        The START-side read for nat-vent reactivation: one sensor open past its delay is enough to say
        "the house is open", whatever any other sensor is doing (a second door inside its delay does
        not hide it). Unlike ``_any_sensor_settled_open`` (holding-based, for keeping a pause), a dark
        sensor never counts here -- a dark sensor never STARTS anything (Issue #1181).
        """
        return any(self._is_sensor_open(s) and not self._sensor_in_debounce(s) for s in self._resolved_sensors)

    def _sensor_debounce_pending(self) -> bool:
        """True if any monitored sensor is open and still within its debounce window.

        Checks both the internal timer registry (_door_open_timers, populated once
        _async_door_window_changed() has processed the state-changed event) and each
        open sensor's own HA-authoritative last_changed timestamp — so a sensor that
        has JUST opened, but whose debounce-timer registration hasn't run yet (a race
        between this coordinator's periodic refresh cycle and the event bus dispatching
        the state-changed callback — Issue #623), is still correctly treated as
        pending rather than settled. This is the single shared signal consumed by both
        automation.py's _sync_paused_by_door_with_live_sensors() (Issue #620) and
        _idle_open (Issue #504) — fixing it here fixes both callers.

        Issue #645: a sensor re-reporting "on" after an unavailable/unknown blip (e.g. a
        group/helper entity re-registering during an HA restart) stamps a fresh
        last_changed exactly like a genuine open would, even though the window has
        physically been open for hours — _async_door_window_changed() records that
        specific last_changed value in _sensor_reconnect_blip_last_changed so it's excluded
        here rather than read as "just opened." A later GENUINE off->on transition moves
        last_changed again, which no longer matches the recorded blip value, so this
        exclusion never masks a real open.
        """
        if self._door_open_timers:
            return True
        debounce_sec = self.config.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS)
        now = dt_util.now()
        for sensor_id in self._resolved_sensors:
            if not self._is_sensor_open(sensor_id):
                continue
            state = self.hass.states.get(sensor_id)
            last_changed = getattr(state, "last_changed", None) if state else None
            if last_changed is None:
                continue
            if self._sensor_reconnect_blip_last_changed.get(sensor_id) == last_changed:
                continue
            if (now - last_changed).total_seconds() < debounce_sec:
                return True
        return False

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

    def _schedule_planned_window_exit_check(self) -> None:
        """Pause for a window left open when the planned window period ends (Issue #1211, owner decision O4).

        The period ends silently (clock past ``window_close_time``/the ODE cutoff, or the flag cleared by the
        live gate or a reclassification); the engine detects that edge and runs its pause-only reconcile.
        Scheduled as a task because the callers are synchronous (the 5-minute tick, ``_apply_outdoor_temp``).
        """
        engine = getattr(self, "automation_engine", None)
        if engine is None or engine.consume_planned_window_exit_edge() is not True:
            return
        self._spawn(self._async_planned_window_exit_sync())

    async def _async_planned_window_exit_sync(self) -> None:
        try:
            await decide(self, self.automation_engine.async_sync_after_planned_window_exit)
        except Exception:
            _LOGGER.warning("Planned-window exit reconcile failed; the next cycle retries", exc_info=True)

    def _humid_air_verdict(self, now: datetime | None = None) -> HumidAirVerdict | None:
        """The humid-air guard's verdict on this zone's facts now (Issues #1691/#1692), or None when it cannot be read.

        One call for every advice surface (the windows gate, the Next Action card, the plan's window step, the night
        strategy, the close-the-windows notice, the Status line, the briefing), on the same facts and latches the fan
        starts read, so the fan and the advice never disagree. Never raises: a failure reads as "not blocking"
        (today's behaviour).
        """
        try:
            at = now or dt_util.now()
            ae: Any = getattr(self, "automation_engine", None)
            if not callable(getattr(ae, "humid_air_verdict", None)):
                return None
            # The one rule: Issue #1691's engine read, with this coordinator's facts passed in (the engine method is
            # ``humid_air_verdict_from_facts`` + ``humid_air_ceiling_from_config``; no second copy here). A test
            # stand-in engine that answers something else reads as "not blocking".
            verdict = decide_sync(self, ae.humid_air_verdict, at, facts_at=at)
            return verdict if isinstance(verdict, HumidAirVerdict) else None
        except Exception:  # noqa: BLE001 - advice never fails on the humidity read; unknown = today's behaviour
            _LOGGER.debug("humid-air verdict unavailable", exc_info=True)
            return None

    def _humid_blocks(self, now: datetime | None = None) -> HumidAirVerdict | None:
        """The verdict while the humid-air guard withholds outdoor air (Issue #1692), None when it does not.

        The ONE "is it blocking?" read for the advice surfaces. A blocking verdict always carries the outdoor dew point
        (both clauses need it). Read it once per decision pass and hand it on (``_outdoor_direction_ok(humid=...)``)."""
        humid = self._humid_air_verdict(now)
        if humid is None or not humid.blocks or humid.outdoor_dp_f is None:
            return None
        return humid

    # ------------------------------------------------------------------
    # Issue #1867: the zone's "Outdoor air not suitable" entity
    # ------------------------------------------------------------------

    def _outdoor_air_blocked(self) -> bool:
        """Whether the zone's "Outdoor air not suitable" entity reads on (Issue #1867). The engine's one read
        (``AutomationEngine.outdoor_air_blocked``), so the fan starts and every advice surface agree. Never raises:
        no engine, no setting, or an unreadable entity = not blocking."""
        getter = getattr(getattr(self, "automation_engine", None), "outdoor_air_blocked", None)
        if not callable(getter):
            return False
        try:
            return getter() is True
        except Exception:  # noqa: BLE001 - advice never fails on this read; unreadable = not blocking
            return False

    def _subscribe_outdoor_air_listener(self) -> None:
        """Listen to the "Outdoor air not suitable" entity (Issue #1867). Not configured: nothing subscribed."""
        entity = self.config.get(CONF_OUTDOOR_AIR_BLOCK_ENTITY)
        if not isinstance(entity, str) or not entity:
            return
        self._unsub_listeners.append(
            async_track_state_change_event(self.hass, entity, self._zone_scoped(self._async_outdoor_air_changed))
        )

    async def _async_outdoor_air_changed(self, _event: Event) -> None:
        await self._async_outdoor_air_update("signal")

    async def _async_outdoor_air_update(self, trigger: str) -> None:
        """One "Outdoor air not suitable" step (Issue #1867), on the entity's change and on the 5-minute tick. Never
        raises.

        While it is on: Climate Advisor's own fan / window-cooling session is ended
        (``AutomationEngine.stop_fan_for_outdoor_air``; an occupant's fan is never touched) and the window advice is
        withdrawn (``window_advice.apply_outdoor_gate``). The tick repeats the stop, so a session restored at startup or
        whose stop was deferred by the fan-toggle floor is ended too. Turning on or off, or a stop, refreshes the plan
        so every advice surface (Next Action, the Windows recommended sensor, the briefing) says so at once; turning
        off lets the next classification give the window advice back.
        """
        try:
            blocked = self._outdoor_air_blocked()
            was = self._outdoor_air_was_blocked
            self._outdoor_air_was_blocked = blocked
            flipped = blocked != bool(was)
            if flipped:
                _LOGGER.info(
                    "Outdoor air %s (zone=%s, trigger=%s)",
                    "not suitable: no window advice, no fan or window cooling started" if blocked else "suitable again",
                    self._zone_log_id(),
                    trigger,
                )
            ae = self.automation_engine
            stopped = False
            if not blocked:
                if flipped and ae is not None:
                    ae.note_outdoor_air_clear()
            elif ae is not None and getattr(self, "_startup_coalesce_active", False):
                _LOGGER.debug("Outdoor air not suitable: the stop waits for the end of startup coalescing")
            elif ae is not None:
                stopped = bool(await decide(self, ae.stop_fan_for_outdoor_air))
            if blocked:
                self.window_advice.apply_outdoor_gate()
            if flipped or stopped:
                await self.async_request_refresh()
        except Exception:  # noqa: BLE001 - this step must never break a listener or the tick
            _LOGGER.warning("Outdoor-air step failed (trigger=%s)", trigger, exc_info=True)

    def humidity_display(self, now: datetime | None = None) -> dict[str, Any]:
        """The house's and the outside air's moisture as the decisions see it (Issue #1696), for the briefing, the AI
        context and the Status line. Pure read; never raises.

        ``{"indoor": {...}, "outdoor": {...}, "guard": {...}}``: per signal the decision dew point (internal °F, the
        smoothed fact ``engine_facts`` carries: same-device pairing, glitch / freshness checks, 15-minute median), the
        relative humidity of the same reading and its source (None when unknown); ``guard`` is the humid-air verdict
        (``blocks``, ``reason``, ``ceiling_f``; ``ceiling_f`` None = the guard is off). Display only: no decision reads
        this dict (they read ``EngineFacts``), so a display can never disagree with what was decided.
        """
        at = now or dt_util.now()
        out: dict[str, Any] = {}
        for signal in (SIGNAL_INDOOR, SIGNAL_OUTDOOR):
            try:
                dp = self._dew_point_fact(signal, at)
            except Exception:  # noqa: BLE001 - a display never fails on a humidity read
                dp = None
            known = dp is not None and dp.known
            out[signal] = {
                "dp_f": dp.dp_f if known and dp is not None else None,
                "rh": dp.rh if known and dp is not None else None,
                "source": dp.humidity_source if known and dp is not None else None,
            }
        humid = self._humid_air_verdict(at)
        blocks = humid is not None and humid.blocks and humid.outdoor_dp_f is not None
        c = getattr(self, "_current_classification", None)
        out["guard"] = {
            "blocks": blocks,
            # the day had a planned window period and the guard withdrew it (the classifier's answer vs the gated flag)
            "window_plan_withdrawn": bool(
                blocks and c is not None and c.forecast_windows_recommended and not c.windows_recommended
            ),
            "reason": humid.reason if humid is not None else None,
            "ceiling_f": humid.ceiling_f if humid is not None else None,
        }
        return out

    def humid_decisions_today(self, now: datetime | None = None) -> dict[str, int]:
        """Today's decisions the humid-air guard changed, counted from the event log (Issue #1696): fan / nat-vent
        starts it held (``nat_vent_humid_skip``, emitted by the #1691 fan-start guard), close-the-windows notices, and
        (Issue #1694) the AC runs humid overcool lengthened (``overcool_started``)."""
        at = now or dt_util.now()
        midnight = at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        counts = {"fan_starts_held": 0, "close_notices": 0, "overcool_runs": 0}
        for e in getattr(self, "_event_log", None) or ():
            if not isinstance(e, dict) or str(e.get("time", "")) < midnight:
                continue
            kind = e.get("type")
            if kind == "nat_vent_humid_skip":
                counts["fan_starts_held"] += 1
            elif kind == "humid_windows_close_notice":
                counts["close_notices"] += 1
            elif kind == "overcool_started":  # Issue #1694: AC runs humid overcool lengthened
                counts["overcool_runs"] += 1
        return counts

    def _briefing_humidity(self) -> BriefingHumidity | None:
        """The briefing's humidity facts (Issue #1696), or None when nothing can be read. Never raises."""
        try:
            shown = self.humidity_display()
            counts = self.humid_decisions_today()
            guard = shown["guard"]
            return BriefingHumidity(
                indoor_dp_f=shown[SIGNAL_INDOOR]["dp_f"],
                indoor_rh=shown[SIGNAL_INDOOR]["rh"],
                outdoor_dp_f=shown[SIGNAL_OUTDOOR]["dp_f"],
                outdoor_rh=shown[SIGNAL_OUTDOOR]["rh"],
                blocking=guard["reason"] if guard["blocks"] else None,
                ceiling_f=guard["ceiling_f"],
                fan_starts_held_today=counts["fan_starts_held"],
                close_notices_today=counts["close_notices"],
                overcool_runs_today=counts.get("overcool_runs", 0),
            )
        except Exception:  # noqa: BLE001 - the briefing goes out without its humidity section rather than fail
            _LOGGER.debug("briefing humidity facts unavailable", exc_info=True)
            return None

    def _humid_blocking_dp(self, now: datetime | None = None) -> float | None:
        """The outdoor dew point (internal °F) while the humid-air guard blocks, else None (Issue #1692)."""
        humid = self._humid_blocks(now)
        return float(humid.outdoor_dp_f) if humid is not None and humid.outdoor_dp_f is not None else None

    def _push_override_card_status(self) -> None:
        """Re-render the override/grace card fields in ``self.data`` and notify the entities (Issue #1264).

        Display only: no automation cycle runs (the ``_apply_outdoor_temp`` pattern). The engine calls it once an
        override or grace ending made off the listener path is complete (a WHF safety stop from its settle timer,
        leaving home, bedtime), so the Status and Fan cards drop the ended grace at once instead of at the next
        unrelated refresh.
        """
        if not getattr(self, "data", None) or not self.automation_engine:
            return
        self.data[ATTR_AUTOMATION_STATUS] = self._compute_automation_status()
        self.data[ATTR_FAN_STATUS] = self._compute_fan_status()
        self.data[ATTR_WHF_STATUS] = self._append_indoor_blind_suffix(self._compute_whf_status(), card="whf")
        self.data[ATTR_HVAC_FAN_STATUS] = self._append_indoor_blind_suffix(self._compute_hvac_fan_status(), card="hvac")
        self.data[ATTR_FAN_OVERRIDE_SINCE] = self.automation_engine._fan_override_time
        self.async_update_listeners()

    def _push_tou_bank_card_status(self) -> None:
        """Re-render the Status, Next Action and Next Automation fields after a time-of-use bank opens or ends between
        cycles (the 5-minute bank check, the Away/Vacation period-start timer), Issue #1404.

        Display only (the ``_push_override_card_status`` pattern): the thermostat was just told the bank target (or
        the band), so the cached cards say so now instead of at the next 30-minute cycle. The shown briefing follows at
        that cycle (its bank drift trigger, ``_maybe_regenerate_briefing_for_drift``). Never raises.
        """
        if not getattr(self, "data", None) or not self.automation_engine:
            return
        try:
            c = self._current_classification
            self.data[ATTR_AUTOMATION_STATUS] = self._compute_automation_status()
            self.data[ATTR_NEXT_ACTION] = self._compute_next_action(
                c,
                indoor_temp=self._get_indoor_temp(),
                outdoor_temp=self.data.get(ATTR_OUTDOOR_TEMP),
                windows_physically_open=self._any_sensor_open(),
                ae=self.automation_engine,
            )
            _action, _at = self._compute_next_automation_action(c)
            self.data[ATTR_NEXT_AUTOMATION_ACTION] = _action
            self.data[ATTR_NEXT_AUTOMATION_TIME] = _at
        except Exception:  # noqa: BLE001 - a card refresh must never break the bank check
            _LOGGER.debug("time-of-use bank card refresh failed", exc_info=True)
            return
        self.async_update_listeners()

    def _push_occupancy_card_status(self) -> None:
        """Re-render what depends on who is home after the occupancy (or its "When away" choice) changed, Issue #1985.

        Display only (the ``_push_tou_bank_card_status`` pattern): the thermostat was already told, and the day is not
        planned again. Without it Status, "For you" and the assistant kept the old line until the next 30-minute
        cycle ("completely off while nobody is home" after coming home). Never raises.
        """
        if not getattr(self, "data", None) or not self.automation_engine:
            return
        try:
            ae = self.automation_engine
            fan = self._compute_fan_status()
            state = self.hass.states.get(self._control_climate_entity())
            target, _ = self._compute_effective_target_now(
                hvac_mode=state.state if state is not None else None,
                target_temp=read_state_temp_f(state, "temperature", self.config.get("temp_unit", "fahrenheit")),
                fan_status=fan,
            )
            self.data.update(
                {
                    ATTR_OCCUPANCY_MODE: self._occupancy_mode,
                    ATTR_LAST_ACTION_TIME: ae._last_action_time,
                    ATTR_LAST_ACTION_REASON: ae._last_action_reason,
                    ATTR_FAN_STATUS: fan,
                    ATTR_WHF_STATUS: self._append_indoor_blind_suffix(self._compute_whf_status(), card="whf"),
                    ATTR_HVAC_FAN_STATUS: self._append_indoor_blind_suffix(
                        self._compute_hvac_fan_status(), card="hvac"
                    ),
                    ATTR_EFFECTIVE_TARGET_TEMP: target,
                }
            )
        except Exception:  # noqa: BLE001 - a card refresh must never break an occupancy change
            _LOGGER.debug("occupancy card refresh failed", exc_info=True)
        self._push_tou_bank_card_status()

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
        indoor = self._get_indoor_temp()
        if engine is not None and indoor is not None:
            await decide(
                self,
                engine.comfort_family_temperature_check,
                indoor,
                predicted_indoor=self.control_predicted_indoor(),
            )
        await self.async_request_refresh()

    def _zone_lockout_status(self) -> CodedText | None:
        """Issue #1699: the engine's zone lockout Status line (None when no policy lock is active, or no engine)."""
        engine = getattr(self, "automation_engine", None)
        fn = getattr(engine, "zone_lockout_status", None)
        if fn is None:
            return None
        try:
            value = fn()
        except Exception:  # noqa: BLE001 - a status line must never break the update cycle
            _LOGGER.debug("Zone lockout status unavailable", exc_info=True)
            return None
        return value if isinstance(value, CodedText) else None

    def zone_capability_snapshot(self) -> dict[str, Any] | None:
        """Issue #1699: the effective heat / cool availability and reasons (diagnostics), or None without an engine."""
        engine = getattr(self, "automation_engine", None)
        fn = getattr(engine, "zone_capability_snapshot", None)
        if fn is None:
            return None
        try:
            value = fn()
        except Exception:  # noqa: BLE001 - diagnostics must never raise
            _LOGGER.debug("Zone capability snapshot unavailable", exc_info=True)
            return None
        return value if isinstance(value, dict) else None

    def _shown_pre_cool_status(self) -> Any:
        """Issue #1544: the pre-cool Status line, without a "scheduled" / "rescheduled" promise while the zone cannot
        cool now (a lockout or the season engaged after the trigger was scheduled; the trigger then skips)."""
        status = getattr(self, "_pre_cool_status", None)
        if code_of(status, "") in ("scheduled", "rescheduled") and not _zone_service_of(self).cool:
            return None
        return status

    def _band_advisory(self) -> dict[str, str] | None:
        """Issue #1544: ``{"family", "reason"}`` of the edge the zone does not serve now (cool first), or None."""
        unserved = _zone_service_of(self).unserved_reason()
        if unserved is None:
            return None
        return {"family": unserved[0], "reason": unserved[1]}

    def day_zone_service(self, now: datetime | None = None) -> zc.ZoneService:
        """Issue #1544 (review): the zone service for DAY-LEVEL surfaces (the briefing, the day mode it shows, the
        daily record's ``hvac_mode_recommended``).

        Occupant view: in a desert summer with a 60 °F cool lockout, the 06:30 briefing (dawn 57 °F, high 98 °F) must
        not say "no cooling today" while the AC runs all afternoon once the lockout releases. An OUTDOOR lockout is
        projected over the rest of today's hourly forecast with the same hysteresis the engine steps
        (``step_cool_lockout`` / ``step_heat_lockout``); if the forecast releases it today the family counts as served
        for the day. Missing equipment and the season setting are not time-varying and stay as they are; with no
        forecast the momentary answer stands.
        """
        service = _zone_service_of(self)
        if service.full:
            return service
        engine = getattr(self, "automation_engine", None)
        thresholds_fn = getattr(engine, "_zone_lockout_thresholds_f", None)
        if thresholds_fn is None:
            return service
        try:
            cool_thr, heat_thr = thresholds_fn()
        except Exception:  # noqa: BLE001 - a display read: keep the momentary answer
            return service
        now = now if now is not None else dt_util.now()
        today = dt_util.as_local(now).date()
        hours = [
            float(t)
            for d, t in self.weather.points()
            if isinstance(t, (int, float)) and _aware_le(now, d) and dt_util.as_local(d).date() == today
        ]
        served = {"heat": service.heat, "cool": service.cool}
        for family, threshold, step in (
            ("cool", cool_thr, zc.step_cool_lockout),
            ("heat", heat_thr, zc.step_heat_lockout),
        ):
            if served[family] or service.reason(family) != zc.REASON_OUTDOOR_LOCKOUT or threshold is None:
                continue
            engaged = True
            for temp in hours:
                engaged = step(engaged, temp, threshold)
                if not engaged:
                    served[family] = True
                    break
        if served["heat"] == service.heat and served["cool"] == service.cool:
            return service
        return dataclasses.replace(
            service,
            heat=served["heat"],
            cool=served["cool"],
            heat_reason=None if served["heat"] else service.heat_reason,
            cool_reason=None if served["cool"] else service.cool_reason,
        )

    def zone_service(self) -> zc.ZoneService:
        """Issue #1544: the families the plan, briefing, promises and judges may count on (the engine's
        ``zone_service()``). Both when there is no engine or it cannot answer: every surface then behaves as before."""
        engine = getattr(self, "automation_engine", None)
        fn = getattr(engine, "zone_service", None)
        if fn is None:
            return zc.FULL_SERVICE
        try:
            value = fn()
        except Exception:  # noqa: BLE001 - a display read must never break the update cycle
            _LOGGER.debug("Zone service unavailable", exc_info=True)
            return zc.FULL_SERVICE
        return value if isinstance(value, zc.ZoneService) else zc.FULL_SERVICE

    def _track_indoor_comfort(self, indoor: float | None) -> None:
        """Record the indoor sample and the Comfort Score minutes for this cycle (indoor only, no weather; #1337)."""
        now_str = dt_util.now().isoformat()
        if indoor is not None:
            self._indoor_temp_history.append((now_str, indoor))

            # Track comfort violations (elapsed minutes since last check, capped at 30).
            # Issue #1107: judged against the target range in effect (sleep/away
            # setbacks included), not the static awake comfort range.
            if self._today_record:
                now = dt_util.now()
                # Issue #1407 (C22): in a bank, outside BOTH the hold and the schedule band; else the band in effect.
                bands = self._comfort_score_bank_bands(now) or (self._comfort_score_band_now(),)
                if self._last_violation_check is not None:
                    elapsed_minutes = min(seconds_since(self._last_violation_check, now=now) / 60, 30.0)
                else:
                    elapsed_minutes = 30.0
                self._last_violation_check = now
                if all(
                    (indoor < low or indoor > high) and not self._is_tolerated_comfort_deviation(indoor, low, high)
                    for low, high in bands
                ):
                    self._today_record.comfort_violations_minutes += elapsed_minutes

    def _check_stuck_grace(self) -> None:
        """Force-clear an override whose grace ended with no timer left (Issue #321; no weather needed, #1337)."""
        # Bug 2 (Issue #321): Detect stuck grace — override active but timer callback
        # never fired. Force-clear so automation resumes on this cycle.
        _ae = self.automation_engine
        if _ae._manual_override_active and not _ae._grace_active and _ae._grace_end_time is not None:
            _stuck_end = dt_util.parse_datetime(_ae._grace_end_time)
            if _stuck_end is not None and dt_util.now() > _stuck_end:
                _LOGGER.error(
                    "Stuck grace detected: manual_override_active=True but grace_end_time"
                    " %s is in the past and no grace timer is active. Force-clearing"
                    " override (Issue #321).",
                    _ae._grace_end_time,
                )
                _stale_mode = _ae._manual_override_mode
                _stale_since = _ae._manual_override_time
                decide_sync(self, _ae.clear_manual_override, reason="stuck_grace_recovery")
                self._emit_event(
                    "stuck_grace_recovered",
                    {
                        "grace_end_time": _ae._grace_end_time,
                        "stale_mode": _stale_mode,
                        "stale_since": _stale_since,
                    },
                )

    def _refresh_thermal_model_cache(self) -> None:
        """Refresh the engine's thermal model from the last outdoor reading (30-min cycle; no weather fetch, #1337)."""
        # Refresh the thermal model on every 30-min cycle, not just at the daily
        # briefing. get_thermal_model() is a pure computation (no I/O), so calling it
        # 48×/day is negligible. Refreshing here:
        #   1. Restores the model after HA restart (daily briefing is the only other
        #      writer, so _thermal_model is {} for the rest of the day after a restart)
        #   2. Keeps thermal_equilibrium_f current as outdoor_temp and solar_factor
        #      change through the day (6 AM conditions are wrong by afternoon)
        #   3. Applies mid-day observation commits to same-day automation decisions
        if self.config.get("learning_enabled", True) and self.automation_engine:
            self._thermal_model = self.learning.get_thermal_model(
                outdoor_temp_f=self._last_outdoor_temp,
                solar_factor=_solar_factor(dt_util.now().hour),
            )
            self._solar_phase_offset = (
                self._thermal_model.get("solar_phase_offset_h") or THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT
            )
            _LOGGER.debug(
                "thermal model refreshed (30-min cycle): confidence=%s k_passive=%s solar_phase_offset=%.1f",
                self._thermal_model.get("confidence", "none"),
                self._thermal_model.get("k_passive"),
                self._solar_phase_offset,
            )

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
        self._check_climate_unit()
        self._check_unit_sources()
        if c is not None:
            self._ensure_today_record(c)
        # getattr: several tests build the coordinator via object.__new__ (bypassing __init__).
        if getattr(self, "_startup_timer_fired", False) is True and getattr(self, "_startup_coalesce_active", False):
            await self._do_startup_coalesce()
        self._refresh_thermal_model_cache()
        if c is not None:
            self.tou.resolve()
            self._resolve_target_band_schedule()
            await self.tou.async_apply_bank()
        self._check_stuck_grace()
        self._check_orphaned_grace()
        indoor = self._get_indoor_temp()
        self._track_indoor_comfort(indoor)
        outdoor = self._outage_outdoor_temp()
        if c is not None and outdoor is not None:
            if self._should_run_regular_cycle_window_cooling_check():
                # The gate above requires a record (``bool(self._today_record)``).
                windows_open = self._economizer_windows_open()
                await decide(
                    self,
                    self.automation_engine.check_window_cooling_opportunity,
                    outdoor,
                    indoor,
                    windows_open,
                    current_hour=dt_util.now().hour,
                )
            if self._should_run_regular_cycle_nat_vent_check():
                await decide(self, self.automation_engine.check_natural_vent_conditions)
        await self._async_save_state()

        # Flag is set inside the method after completion

    async def _do_startup_coalesce(self) -> bool:
        """Proactively coalesce HVAC and nat-vent state 5 minutes after restart (Issue #321).

        Returns whether this call already invoked ``apply_classification()`` — Issue #591:
        the caller uses this to skip the redundant same-cycle regular-cycle
        ``apply_classification()`` call that otherwise always follows immediately after.
        """
        open_sensors = [s for s in self._resolved_sensors if self._is_sensor_open(s)]
        indoor = self._get_indoor_temp()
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
            # nat-vent start decision (_nat_vent_start_decision(): fan-mode archetype, aggressive_savings,
            # forecast/floor guards, missing-temp safety) and falls through to the pause
            # branch itself when nat-vent isn't viable — single source of truth.
            first_sensor = open_sensors[0]
            _LOGGER.debug("[coalesce-diag] before handle_door_window_open(%s)", first_sensor)
            await decide(self, self.automation_engine.handle_door_window_open, first_sensor)
            _LOGGER.debug("[coalesce-diag] after handle_door_window_open(%s)", first_sensor)
            nat_vent_activated = self.automation_engine._natural_vent_active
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
            indoor_temp = self._get_indoor_temp()
            _LOGGER.debug("[coalesce-diag] before apply_classification() [coalesce path]")
            await decide(
                self,
                self.automation_engine.apply_classification,
                c,
                predicted_indoor=self.control_predicted_indoor(),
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
        _thermostat_fan_running = self._derive_thermostat_fan_running_for_reconcile(
            fan_mode_attr=_fan_mode_reconcile,
            hvac_action_attr=_hvac_action_reconcile,
        )
        # Issue #677: live read (not persisted state) of whatever timer token the RF remote
        # entity is still re-announcing at restart — lets reconcile re-arm the remaining
        # grace instead of misreading the eventual natural hardware shutoff as a fresh
        # manual action hours later. See _read_live_remote_timer_provenance()'s docstring.
        _remote_timer_provenance = self._read_live_remote_timer_provenance()
        _LOGGER.debug("[coalesce-diag] before reconcile_fan_on_startup()")
        await decide(
            self,
            self.automation_engine.reconcile_fan_on_startup,
            indoor=indoor,
            outdoor=outdoor,
            thermostat_fan_running=_thermostat_fan_running,
            any_sensor_open=self._any_sensor_open(),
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

    def _check_orphaned_grace(self) -> None:
        """Self-heal a grace period left active with no override to protect (Issue #508).

        Mirror of the Issue #321 stuck-grace check (grace_end_time in the past while
        grace_active=False) but the opposite shape: here grace_end_time is typically still in
        the future — the timer would fire correctly on its own — but no override (thermostat or
        fan) is currently active to justify keeping it. Defense-in-depth for anything that clears
        an override without going through AutomationEngine.cancel_override() (e.g. an exception
        mid-cancel, or a future third endpoint that bypasses it). Runs once per coordinator update
        (the 30-min interval plus on-demand refreshes: the 5-min revisit, sensor and fan events), so a
        residual inconsistency self-heals at the next update instead of persisting for hours.

        Scoped via ``ae._grace_protects_override`` (Issue #530): only grace periods started for
        a real override (``_start_grace_period(trigger=...)`` with a trigger in
        ``automation._GRACE_TRIGGERS_PROTECTING_OVERRIDE``) can be "orphaned" in the sense this
        check means. Fan-off cooldown, physical-drift-correction, window-close-resume, and
        nat-vent-exit-resume grace never set an override flag in the first place — checking only
        flag-absence (pre-#530) misread every one of those as orphaned and killed them within
        about one event-loop tick of starting, defeating Issue #359's fan-off protection almost
        universally. This does not weaken the original Issue #508 protection: every trigger that
        genuinely represents an override-confirmation grace is still covered.
        """
        from .override_orphaned_grace import decide_orphaned_grace

        ae = self.automation_engine
        # Issue #1216: the one predicate (it also exempts a change still awaiting confirmation -- see its docstring).
        if not decide_orphaned_grace(
            grace_active=bool(ae._grace_active),
            grace_protects_override=bool(getattr(ae, "_grace_protects_override", False)),
            manual_override_active=bool(ae._manual_override_active),
            fan_override_active=bool(ae._fan_override_active),
            override_confirm_pending=bool(ae._override_confirm_pending),
        ):
            return
        _LOGGER.error(
            "Stuck grace detected: grace_active=True but no override is active — force-cancelling grace (Issue #508)."
        )
        _grace_end = ae._grace_end_time
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        # Issue #664: this clears `_grace_active` directly, not via `clear_manual_override()`/
        # `_on_grace_expired()` — confirm was never involved here (Issue #647's own comment:
        # "not via clear_manual_override()"), so only the grace half is dispatched. Closest
        # semantic match is GRACE_TIMER_EXPIRED (grace ending with nothing left to protect).
        # Resolve BEFORE the cancel, so the FSM sees the grace being ended (same order as
        # AutomationEngine._on_grace_expired()'s keep branch).
        decide_sync(self, ae._resolve_override_grace_fsm_state, kind=_OGFEventKind.GRACE_TIMER_EXPIRED)
        ae._cancel_grace_timers_action()
        # Issue #679: derive_door_window_lifecycle_state() also takes grace_active as an
        # input; this method used to also re-notify the door/window shadow FSM here
        # (Issue #679's own comment) — that call and the door/window shadow-comparison
        # axis it fed were both removed in Issue #757 Phase 6 Step 4 once door/window's
        # dispatcher became unconditionally FSM-authoritative in production (no shadow
        # replica left to resync).
        self._emit_event(
            "stuck_grace_recovered",
            {"grace_end_time": _grace_end, "reason": "grace_without_override"},
        )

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

    def _self_heal_fan_ownership(self) -> None:
        """Quiet ownership invariant (Issues #1103/#1104).

        CA claims a fan it commanded, but the blower is physically off and nothing explains it.
        """
        ae = self.automation_engine
        if not ae._fan_active:
            return
        if (
            ae._natural_vent_active
            or ae._fan_min_runtime_active
            or ae._fan_override_active
            or ae._fan_command_pending
            or self._is_recent_fan_command(threshold_seconds=30.0)
        ):
            return
        fan_mode = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode == FAN_MODE_WHOLE_HOUSE:
            return  # separate physical device; the drift check owns it
        cs = self.hass.states.get(self._control_climate_entity())
        if cs is None:
            return
        if is_thermostat_fan_physically_active(
            str(cs.attributes.get("fan_mode", "")),
            str(cs.attributes.get("hvac_action", "")).lower(),
            profile=self._fan_profile(),
        ):
            return
        if fan_mode == FAN_MODE_BOTH and self._get_fan_physical_state() is not False:
            return
        _LOGGER.info("Self-heal: cleared stale fan ownership (fan_mode=%s, blower physically off)", fan_mode)
        self._emit_event(
            "fan_ownership_self_healed",
            {
                "was_on_since": ae._fan_on_since,
                "reason": i18n.Msg("activity.reason_fan_ownership_self_healed"),
                "fan_mode_config": fan_mode,
            },
        )
        ae.clear_stale_fan_ownership()

    async def _async_update_data_impl(self) -> dict[str, Any]:
        """Fetch forecast and update classification (runs every 30 min)."""
        # Re-resolve group membership in case it changed
        _LOGGER.debug("[coalesce-diag] _async_update_data: enter")
        new_resolved = self._resolve_monitored_sensors()
        if set(new_resolved) != set(self._resolved_sensors):
            _LOGGER.info("Door/window sensor membership changed; updating listeners")
            self._unsubscribe_door_window_listeners()
            self._resolved_sensors = new_resolved
            self._subscribe_door_window_listeners()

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
            prev_type = self._current_classification.day_type if self._current_classification else None
            self._current_classification = classify_day(
                forecast, previous_day_type=prev_type, **self._classify_kwargs()
            )
            if forecast.from_kept_forecast is not True:
                self._classification_fetched_at = dt_util.now()
            # record_history=True here; the 5-min tick (Issue #511) always passes False
            # so _outdoor_temp_history keeps its existing 30-min cadence.
            # Issue #1337: during an outage only a real sensor reading is recorded; a value read off the kept forecast
            # is not an observation and must not feed the observed high/low or the weather-bias learning.
            self._apply_outdoor_temp(
                forecast.current_outdoor_temp,
                record_history=forecast.from_kept_forecast is not True or self._outage_outdoor_reading()[1] == "sensor",
            )
            # Issue #602: ensure today's DailyRecord exists on this already-resilient,
            # every-30-min classification path — not only the once-daily briefing_time
            # trigger, which has no retry and previously left setpoint-override detection
            # (and every other _today_record-gated bookkeeping counter) silently dark for
            # the rest of the day whenever weather was unavailable at that one moment.
            # Issue #1211 (O5): AFTER the outdoor update, because that is where the live gate runs. The record's
            # "windows recommended today" flag (the compliance denominator) must read the same gated flag the
            # credit in the door-open handler uses, not the raw forecast answer: a day the gate vetoes all day
            # is not a windows day.
            self._ensure_today_record(self._current_classification)

            # Chart log: emit classification_change event when day type changes
            if prev_type is not None and prev_type != self._current_classification.day_type:
                self.chart.add_day_type_row(forecast.current_indoor_temp, forecast.current_outdoor_temp)

            # Issue #968/#1018: validate the thermostat's reported unit (latched, once checkable).
            self._check_climate_unit()
            # Issues #1020/#1021: validate HA system unit and temperature sensor units (latched).
            self._check_unit_sources()

            self.history_fits.first_cycle()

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
            _coalesce_already_classified = False
            if self._startup_timer_fired and self._startup_coalesce_active and self._current_classification:
                _LOGGER.debug("[coalesce-diag] before _do_startup_coalesce()")
                _coalesce_already_classified = await self._do_startup_coalesce()
                _LOGGER.debug("[coalesce-diag] after _do_startup_coalesce()")

            # Periodic daily solar phase re-fit (Issue #310): run once per calendar day
            # using only the last 2 days of chart_log (backfill=False). Stamping
            # the date in the one-shot block above prevents a double-fit
            # on the same cycle when a fresh install runs both blocks back-to-back.
            self.history_fits.daily_solar_fit()

            self._refresh_thermal_model_cache()

            # Issue #786: resolve TOU schedule state before the ODE prediction executor
            # call below, which computes its own internal band (see
            # tou.resolve()'s docstring on why the ordering matters).
            self.tou.resolve()
            # Issue #514: resolve and cache this cycle's target-band schedule (same
            # timing reason as above) so the executor call below reuses the canonical
            # band instead of falling through to its own divergent internal recompute.
            self._resolve_target_band_schedule()

            # Compute and cache ODE prediction for ceiling guard + chart reuse.
            # Offloaded to executor — ODE integration + OLS math blocks the event loop otherwise.
            # Issue #1230 R6 (X5): v3's modelled curve (and its archive below) exist only while v3 is the primary or
            # the shadow; with v4 primary and no v3 comparison nothing reads it and nothing may act on it.
            if self._v3_curve_wanted():
                self._last_predicted_indoor = await self._executor_job(
                    functools.partial(
                        _build_predicted_indoor_future,
                        self.weather.hourly,
                        self.config,
                        dt_util.now(),
                        current_indoor_temp=self._get_indoor_temp(),
                        thermal_model=self._thermal_model if self.automation_engine else {},
                        occupancy_mode=self._occupancy_mode,
                        classification=self._current_classification,
                        band_schedule=self._target_band_schedule,
                        tou_precondition_window=self.tou.bank_window(),
                        zone_service=_zone_service_of(self),
                        ventilation=self._ventilation_forecast(),  # Issue #1914
                    )
                )
            else:
                self._last_predicted_indoor = []
            _LOGGER.debug(
                "Caching predicted indoor curve: %d points, [0]=%s",
                len(self._last_predicted_indoor),
                f"{self._last_predicted_indoor[0]['temp']:.1f}°F" if self._last_predicted_indoor else "none",
            )
            # Issue #1230 R6b: the primary engine's own prediction, computed now (before any decision this cycle).
            await self._refresh_control_prediction()
            self.window_advice.compute_plan()

            # Populate first-write-wins prediction archive (PRED_ARCHIVE_HORIZON_HOURS lookahead).
            # setdefault ensures the earliest (most advance) prediction is kept per 30-min slot.
            _archive_cutoff = instant_after(PRED_ARCHIVE_HORIZON_HOURS * 3600)
            for _ae in self._last_predicted_indoor:
                try:
                    _ae_dt = datetime.fromisoformat(_ae["ts"])
                except ValueError, KeyError:
                    continue
                if _ae_dt > _archive_cutoff:
                    break
                self._pred_archive.setdefault(self._pred_archive_key(_ae_dt), _ae["temp"])
            await self._record_v3_archive(dt_util.now())

            self._check_stuck_grace()

            self._check_orphaned_grace()

            if _coalesce_already_classified:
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
                    predicted_indoor=self.control_predicted_indoor(),
                    indoor_temp=self._get_indoor_temp(),
                    tou_bank_owns_setpoint=self.tou.bank_owns_setpoint(),
                    nat_vent_cutoff=self.window_advice.cutoff,
                    nat_vent_cutoff_already_reached=self.window_advice.cutoff_already_reached,
                )
                _LOGGER.debug("[coalesce-diag] after apply_classification() [regular cycle path]")

            # Issue #786: TOU scheduler — resolve cost-period schedule state and, if a
            # pre-conditioning window is active, drive the banking setpoint. Runs after
            # apply_classification() regardless of which branch above ran it, so
            # self._current_classification is always fresh.
            await self.tou.async_apply_bank()

            # Reset startup retry state on success (Issue #1337: a real fetch, not the kept forecast)
            if forecast.from_kept_forecast is not True and self._startup_retries_remaining < 5:
                _LOGGER.info(
                    "Weather entity now available; classified as %s day",
                    self._current_classification.day_type,
                )
                self._startup_retries_remaining = 5
                self._startup_retry_delay = 30
                self._weather_retry_pending = False

            # Outdoor temp history + automation-engine mirror now handled by
            # _apply_outdoor_temp() above (Issue #511 consolidation).
            self._track_indoor_comfort(forecast.current_indoor_temp)

            # Check economizer opportunity (window cooling on hot days)
            if self._should_run_regular_cycle_window_cooling_check():
                # The gate above requires a record (``bool(self._today_record)``).
                windows_open = self._economizer_windows_open()
                await decide(
                    self,
                    self.automation_engine.check_window_cooling_opportunity,
                    forecast.current_outdoor_temp,
                    forecast.current_indoor_temp,
                    windows_open,
                    current_hour=dt_util.now().hour,
                )

            # Re-evaluate natural vent conditions while any sensor is open
            if self._should_run_regular_cycle_nat_vent_check():
                _LOGGER.debug("[coalesce-diag] before check_natural_vent_conditions()")
                await decide(self, self.automation_engine.check_natural_vent_conditions)
                _LOGGER.debug("[coalesce-diag] after check_natural_vent_conditions()")

            # Save state after classification update
            _LOGGER.debug("[coalesce-diag] before _async_save_state()")
            await self._async_save_state()
            _LOGGER.debug("[coalesce-diag] after _async_save_state() — _async_update_data exiting normally")
        elif not forecast:
            # Issue #1337: no forecast data at all (nothing kept covers today, or no real outdoor reading). Everything
            # that does not need a forecast still runs, on the saved day type and the live readings.
            await self._run_weather_independent_cycle()
        if not forecast or forecast.from_kept_forecast is True:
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

        # Build the data dict that sensors will read
        c = self._current_classification
        suggestions = self.learning.generate_suggestions()
        suggestion_msgs = self.learning.get_last_suggestion_msgs()  # Issue #1341: parallel to ``suggestions``
        compliance = self.learning.get_compliance_summary()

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
        # Issue #968: CA never commands heat_cool (no write call site does), so this is
        # visibility only, not an error — CA's comfort-band/classification logic doesn't
        # actively drive a dual-setpoint band, and this is useful diagnostic context when
        # the entity's live mode is externally set to heat_cool (e.g. by the user or
        # another automation). Rate-limited like other state-observation logs in this file.
        if (
            hvac_mode == "heat_cool"
            and self.automation_engine
            and not self.automation_engine._recent_duplicate(
                "heat_cool_mode_observed", (hvac_mode,), window_seconds=3600
            )
        ):
            _LOGGER.info(
                "Thermostat is in heat_cool mode — CA does not actively drive a dual-setpoint "
                "band and will not participate until the mode changes"
            )
        # Issue #835: track last-heating/last-cooling timestamps for the
        # hvac_fan_restrict_mode guard in _activate_fan() — the only per-cycle
        # ground-truth read of hvac_action, so this piggybacks on it rather than
        # polling separately.
        # Issue #843: same piggyback pattern, extended to fan/nat-vent activity
        # for the comfort-family FSM's recency-gated deadband. Issue #1443: the engine owns and
        # persists these stamps; this cycle only reports what it read.
        if self.automation_engine:
            self.automation_engine.note_cycle_activity(hvac_action, dt_util.now())
            if self.sources.router is not None:  # Issue #1546: each source's heating / cooling is stamped
                for _src in self.sources.states():
                    _act = str(_src.attributes.get("hvac_action", "") or "")
                    if _act and _act.lower() != str(hvac_action).lower():
                        self.automation_engine.note_cycle_activity(_act, dt_util.now())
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

        # Issue #96 Root Cause D: Late-start thermal session for HVAC running at HA startup.
        # _hvac_on_since is only set via state transitions in _async_thermostat_changed.
        # If HA restarts mid-HVAC-session, no transition fires and thermal obs are skipped.
        if (
            _cs_run is not None
            and is_hvac_compressor_active(hvac_action)
            and self._hvac_on_since is None
            and not self._startup_hvac_initialized
        ):
            self._startup_hvac_initialized = True
            await self._initialize_hvac_session_from_current_state(_cs_run, entity=_run_entity)

        # Issue #510 0.4: compute once, reuse below (including at the untracked-fan check
        # further down) — avoids repeated duplicate _compute_fan_status() calls (and duplicate
        # WARNING logs) for the same instant within a single update cycle. Independent of
        # hvac_mode/hvac_action, so safe to compute unconditionally here.
        _fan_status_uc = self._compute_fan_status()

        # Issue #749: hard-invariant watchdog. Deliberately reads ground truth directly
        # (hvac_action above, _get_fan_physical_state() below) rather than _fan_status_uc —
        # that computed status blends in CA's own session/override bookkeeping, which is
        # exactly what stayed self-consistent while reality diverged during the 2026-08-22
        # incident (#739/#748) this module exists to catch.
        _invariant_violations = self.watch.check_invariants(hvac_action=hvac_action)
        # Issue #1049 (change 7): the thermostat not following commands, surfaced on the Status card.
        # First let the engine close an episode that reality has overtaken (occupant took manual
        # control, or the thermostat is now in the requested mode), so Status never lingers.
        if self.automation_engine is not None:
            self.automation_engine.reconcile_mode_episode()
        _hvac_control_issues = self._compute_hvac_control_issues()

        # Issue #805: generic entity-availability sweep. Detects a removed/unavailable
        # configured entity (thermostat, weather source, sensors, fan, toggles, notify
        # service) that would otherwise degrade silently at every one of its own read
        # sites. Returns transition-debounced issues and fires at most one notification
        # per outage-start (plus a daily reminder) — see _run_entity_health_check().
        # Issue #1181: refresh each door/window sensor's last real reading first (a dark sensor keeps its
        # record), so the sweep's rule-aware text and the pause-holding read use the same record.
        if self._sync_sensor_last_readings():
            await self._async_save_state()
        _entity_health_issues = self._run_entity_health_check()

        # Emit a structured warning event when the HVAC entity reports an active action
        # (heating/cooling/fan) while hvac_mode is "off".  This surfaces the contradiction
        # in the investigator event log so it is not invisible outside the AI narrative.
        # Suppress when Climate Advisor itself activated fan-only mode (natural ventilation).
        # Issue #1546: the zone action comes from whichever source runs, so it is judged against that source's mode
        # (the most active source), not the lead's: a source run by hand while the lead is off is no contradiction.
        _contradiction_mode = hvac_mode
        if self.sources.router is not None:
            _contradiction_mode = str(getattr(self.automation_engine.zone_guard_state(), "state", hvac_mode) or "")
        if _contradiction_mode == "off" and is_hvac_action_active(hvac_action):
            # Suppress when CA's own fan activity explains the reading (Issue #458 —
            # is_ca_fan_running() is the single source of truth for this, consolidating
            # what was a separate ad hoc flag check here). _natural_vent_active is kept
            # as an explicit extra condition — it covers the nat-vent-armed-but-idle
            # moment between cycles, a distinct state _compute_fan_status() reports as
            # "nat-vent (session active, fan idle)" (not one of the four active values,
            # since the physical fan genuinely isn't running then).
            #
            # Consolidating onto is_ca_fan_running() also fixes a second latent gap this
            # issue found: previously a manual fan override confirmed running via physical
            # state (ae._fan_override_active=True, ae._fan_active=False) was NOT suppressed
            # here, even though ai_skills_activity.py's independent check already treated
            # "running (manual override)" as expected — the two sites had silently
            # disagreed on this case.
            _ca_fan_running = self.automation_engine._natural_vent_active or is_ca_fan_running(_fan_status_uc)
            _is_expected_fan = str(hvac_action).lower() == "fan" and (
                _ca_fan_running or bool(getattr(self, "_overrun_fan_linked", False))  # #1512: Off mid-run, overrun
            )
            # Issue #591: migrated onto the shared AutomationEngine._recent_duplicate() helper,
            # keeping the original 30-minute window (event-only, no side-effecting action here —
            # Issue #591/#590 Finding C). Short-circuits before _recent_duplicate() when
            # _is_expected_fan is True so the expected-fan case never records a signature —
            # otherwise a real contradiction right after an expected-fan window ends could be
            # wrongly suppressed as "already recorded."
            _contradiction_sig = (_contradiction_mode, str(hvac_action).lower())
            if not _is_expected_fan and not self.automation_engine._recent_duplicate(
                "state_contradiction_warning", _contradiction_sig, window_seconds=1800
            ):
                self._emit_event(
                    "state_contradiction_warning",
                    {"hvac_mode": _contradiction_mode, "hvac_action": hvac_action},
                )

        self._self_heal_fan_ownership()

        # Issue #331 follow-up: surface an UNTRACKED fan (the thermostat running its own
        # blower/fan that CA did not command) in the event log so it is not invisible.
        # Deduped entry/exit: emit once when the fan enters the untracked-running state and
        # once when it clears — never per cooling-cycle. Classify the inferred source.
        _is_untracked = _fan_status_uc == "running (untracked)"
        _untracked_logged = getattr(self, "_untracked_fan_active", False)
        if _is_untracked and not _untracked_logged:
            _cs2 = self.hass.states.get(self._control_climate_entity())
            _t_mode = _cs2.state if _cs2 else "unknown"
            _t_action = str(_cs2.attributes.get("hvac_action", "")) if _cs2 else ""
            _t_fan = str(_cs2.attributes.get("fan_mode", "")) if _cs2 else ""
            # Issue #1664: ``source_code`` (``blower_during_cycle`` / ``fan_schedule``) is what the Activity Log renders
            # in the viewer's language; ``source`` keeps the English record (older rows carry only that).
            _source_code = "blower_during_cycle" if _t_mode in ("cool", "heat", "heat_cool") else "fan_schedule"
            _source = (
                f"thermostat blower during {_t_mode} cycle"
                if _source_code == "blower_during_cycle"
                else "thermostat fan schedule/circulation"
            )
            _fan_mode_val = self.automation_engine.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
            _fan_device = (
                "whf"
                if _fan_mode_val == FAN_MODE_WHOLE_HOUSE
                else "hvac_fan"
                if _fan_mode_val == FAN_MODE_HVAC
                else "both"
                if _fan_mode_val == FAN_MODE_BOTH
                else "none"
            )
            self._emit_event(
                "fan_running_untracked",
                {
                    "hvac_action": _t_action,
                    "fan_mode": _t_fan,
                    "thermostat_mode": _t_mode,
                    "source": _source,
                    "source_code": _source_code,
                    "fan_device": _fan_device,
                },
            )
            self._untracked_fan_active = True
        elif not _is_untracked and _untracked_logged and not is_ca_fan_running(_fan_status_uc):
            # Genuinely stopped (or disabled) — not just reclassified to a different active
            # status (e.g. an override/reconcile now owning the same still-running fan).
            _fan_mode_clr = self.automation_engine.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
            _fan_device_clr = (
                "whf"
                if _fan_mode_clr == FAN_MODE_WHOLE_HOUSE
                else "hvac_fan"
                if _fan_mode_clr == FAN_MODE_HVAC
                else "both"
                if _fan_mode_clr == FAN_MODE_BOTH
                else "none"
            )
            self._emit_event("fan_untracked_cleared", {"fan_device": _fan_device_clr})
            self._untracked_fan_active = False
        elif not _is_untracked and _untracked_logged:
            # Issue #774: the fan is still running — _compute_fan_status() just started
            # explaining it via a different active status (override, active, nat-vent) in
            # this same cycle. That is a reclassification, not a stop; don't emit a
            # misleading "Fan stopped" event for it, but do clear our own tracking flag
            # since it is no longer "untracked" by any definition.
            self._untracked_fan_active = False

        # Issue #359 Fix D: periodic backstop — reconcile an untracked fan at each 30-min cycle.
        # The one-shot trigger in _async_thermostat_changed (~line 2826) is guarded by
        # not _fan_override_active, but that flag may already be True from Block 3 in the same
        # event, leaving the untracked fan permanently unresolved.  This backstop catches it.
        #
        # Issue #571: this backstop no longer fires in the few seconds right after CA's own
        # nat-vent exit commands the fan off — _is_untracked is derived from
        # _compute_fan_status(), and that function's ground-truth fallbacks now route through
        # resolve_untracked_fan_status(), which returns "inactive" (not "running (untracked)")
        # while a very recent CA-issued off-command's propagation to the physical entity is
        # still pending. Previously every legitimate exit briefly looked externally-owned to
        # this backstop, triggering a spurious reconcile_fan_on_startup() adopt/re-exit right
        # after the real exit already happened.
        #
        # Issue #510 0.2: this backstop now ALSO catches the mirror-direction drift bug
        # (a stale _natural_vent_active flag masking a physically-running WHF) with zero
        # additional code — _is_untracked is derived from _compute_fan_status(), and 0.1b's
        # fix in that function makes the nat-vent-stale case resolve to "running (untracked)"
        # too (previously it resolved to "nat-vent (session active, fan idle)", which this
        # backstop's `_is_untracked` check never matched). A separate 2-tick-confirm pure
        # decision function was drafted for this direction and then deliberately discarded
        # once this was discovered — reusing this already-shipped, already-tested mechanism
        # is strictly simpler and lower-risk than adding a parallel one that does the same
        # job. The ~30-min cadence here (vs. the primary direction's ~10-min 2-tick confirm)
        # is acceptable for this direction: it's an automation-ownership bookkeeping concern,
        # not a display concern (0.1a/0.1b already fix display immediately and independently).
        #
        # Issue #955: 0.1b's "resolve to running (untracked)" above was itself unconditional —
        # a mid-session nat-vent cycle-off (_natural_vent_active stays True) had no OFF-direction
        # recency guard the way the ground-truth fallback got under #571, so a very recent
        # CA-issued cycle-off could still misread as externally-owned here for a ~30s window.
        # Fixed by routing 0.1b's branch through the same resolve_untracked_fan_status() guard.
        # Issue #627: gate this backstop behind the startup-coalescing window, the same
        # idiom every sibling override-detection check in this file already uses (see the
        # "Startup coalescing active — suppressing X detection" log lines below). Without
        # this gate, this backstop fires on the very first _async_update_data() cycle after
        # restart — before restore_state()'s Issue #263/#327 clean-slate settle window has
        # had any chance to elapse — and its only gate (_fan_override_active) is exactly the
        # flag that clean-slate just wiped to False. That let it misread a whole-house fan
        # still legitimately running under a pre-restart RF-remote timer as "unwarranted,"
        # turn it off, and release _pre_fan_hvac_mode (the flag _whf_owns_hvac() depends on)
        # — which then let apply_classification() commit the thermostat to Cool mode moments
        # later with nothing left to stop it (a real AC/whole-house-fan mutex violation). The
        # premature correction also armed the 5-minute correction cooldown, silently
        # suppressing the properly-designed _do_startup_coalesce() -> reconcile_fan_on_startup
        # (trigger="ha_restart") call at the real 300s coalescing boundary from ever
        # re-evaluating. Delaying this backstop until the window closes costs nothing in
        # steady-state operation (_startup_coalesce_active is False the rest of the time) and
        # lets the intended ha_restart-triggered reconcile make the first real decision.
        if self._should_run_untracked_fan_backstop(_is_untracked):
            _LOGGER.info("Fan running untracked with no active override/grace — triggering periodic reconciliation")
            _cs_bst = self.hass.states.get(self._control_climate_entity())
            _bst_fan_mode = str(_cs_bst.attributes.get("fan_mode", "")) if _cs_bst else ""
            _bst_hvac_action = str(_cs_bst.attributes.get("hvac_action", "")).lower() if _cs_bst else ""
            if not is_hvac_compressor_active(_bst_hvac_action):
                await decide(
                    self,
                    self.automation_engine.reconcile_fan_on_startup,
                    indoor=self._get_indoor_temp(),
                    outdoor=self._last_outdoor_temp,
                    # Issue #423: archetype-aware — WHF mode checks the real fan entity's
                    # physical state instead of always trusting the thermostat's attributes.
                    thermostat_fan_running=self._derive_thermostat_fan_running_for_reconcile(
                        fan_mode_attr=_bst_fan_mode,
                        hvac_action_attr=_bst_hvac_action,
                    ),
                    any_sensor_open=self._any_sensor_open(),
                    trigger="backstop_30min",
                )
            else:
                _LOGGER.warning(
                    "Periodic reconciliation skipped: HVAC actively %s — fan is thermostat blower",
                    _bst_hvac_action,
                )
        elif _is_untracked and self._startup_coalesce_active:
            _LOGGER.debug("Startup coalescing active — suppressing untracked-fan backstop reconciliation")

        # Issue #361: command-only fan reconciliation (fan_state_feedback=False).
        # When the fan entity only echoes the last command, we cannot detect physical overrides
        # via state changes.  Instead, assert the desired state idempotently each 30-min cycle.
        _ae_cmd = self.automation_engine
        if not self._fan_state_feedback_enabled() and _ae_cmd is not None:
            _fan_mode_cmd = self.config.get(CONF_FAN_MODE, "")
            if _fan_mode_cmd not in ("", "none", None, FAN_MODE_DISABLED):
                _desired_on = bool(_ae_cmd._fan_active)
                _grace_on = bool(_ae_cmd._grace_active)
                _override_on = bool(_ae_cmd._fan_override_active)
                _last_cmd = self._last_commanded_fan_state
                # Issue #1370 (P5): no on-command while the indoor reading is unreadable. This path bypasses
                # _activate_fan(), so it needs its own refusal; for a command-only fan the re-send is a real
                # start whenever someone switched the fan off at the wall. The off assert is never refused.
                _blind = self._get_indoor_temp() is None
                if _desired_on and _last_cmd is not True and not _grace_on and not _override_on and _blind:
                    _LOGGER.info(
                        "Fan command-only assert: desired=on skipped — indoor temperature unreadable (fan_entity=%s)",
                        self.config.get(CONF_FAN_ENTITY, ""),
                    )
                elif _desired_on and _last_cmd is not True and not _grace_on and not _override_on:
                    _LOGGER.info(
                        "Fan command-only assert: desired=on last_commanded=%s → issuing on command (fan_entity=%s)",
                        _last_cmd,
                        self.config.get(CONF_FAN_ENTITY, ""),
                    )
                    if await self._async_command_fan_entity(on=True):
                        self._last_commanded_fan_state = True
                elif not _desired_on and _last_cmd is not False and not _grace_on and not _override_on:
                    _LOGGER.info(
                        "Fan command-only assert: desired=off last_commanded=%s → issuing off command (fan_entity=%s)",
                        _last_cmd,
                        self.config.get(CONF_FAN_ENTITY, ""),
                    )
                    if await self._async_command_fan_entity(on=False):
                        self._last_commanded_fan_state = False
                else:
                    _LOGGER.debug(
                        "Fan command-only assert: desired=%s last_commanded=%s — no command needed",
                        "on" if _desired_on else "off",
                        _last_cmd,
                    )

        hvac_runtime_today = self.get_hvac_runtime_today()
        thermostat_fan_only_runtime_today = self.get_thermostat_fan_only_runtime_today()

        # --- Thermal observation pipeline sampling ---
        self.observations.sample()
        if self.observations.pending_count:
            _LOGGER.info(
                "Thermal pipeline: %d pending observations active",
                self.observations.pending_count,
            )

        # --- Temperatures for coordinator.data (sensor entities + AI context) ---
        # Issue #895: single resolver call yields both the comfort-facing value and
        # whether the sleep sensor is currently in use — never re-derive the latter
        # separately (see indoor_temp.py's IndoorTempReading docstring).
        _indoor_reading = self._get_indoor_temp_with_provenance()
        self._refresh_indoor_sensor_health()  # Issue #1033
        _indoor_temp = _indoor_reading.value
        _sleep_indoor_sensor_active = (
            _indoor_reading.source_entity is not None
            and _indoor_reading.source_entity == self.config.get("sleep_indoor_temp_entity")
            and _indoor_reading.recal_entity is None  # Issue #1676: the recalibration fallback is not the sleep window
        )
        # Issue #1329: with the weather service down there is no forecast, but a dedicated outdoor sensor still has
        # a live reading. Show it rather than "unknown". Issue #1337: a weather-service install shows the kept
        # forecast's value for now, the same interpolation it uses when the service is up; unknown once that runs out.
        _outdoor_temp = forecast.current_outdoor_temp if forecast else self._outage_outdoor_temp()

        # Schedule overnight pre-cool if a warming trend is active (idempotent — runs once per day)
        self._maybe_schedule_pre_cool()

        # Issue #1230 R3b: the operation timeline is generated ONCE per cycle, here, before any surface is computed:
        # Next Action, Next Automation, the briefing and the REST endpoint all read this one result.
        self.timeline.run("cycle")

        # Issue #1436 audit: the drift-regenerated briefing reads the plan, so it runs after the planning step above
        # (it used to run earlier in the cycle, where its read rebuilt the plan mid-cycle).
        if forecast and not _outage_retry_only and c is not None and self._maybe_regenerate_briefing_for_drift():
            await self._async_save_state()

        next_auto = self._compute_next_automation_action(c)
        fan_running = self.automation_engine._fan_active

        # Issue #998: always-populated "what is the house aiming for right now"
        # value — see _compute_effective_target_now()'s docstring for the 3-tier
        # priority (HVAC setpoint -> fan cycling target -> passive comfort-band
        # edge). _fan_status_uc is already computed above for the HVAC-off/
        # hvac_action contradiction check — reused here rather than recomputed.
        # The "source" tier ("hvac"/"whf"/"passive") is discarded here — it is
        # not exposed as a sensor (Issue #1001) and has no other consumer.
        _effective_target_temp, _ = self._compute_effective_target_now(
            hvac_mode=hvac_mode,
            target_temp=_target_temp_f,
            fan_status=_fan_status_uc,
        )

        result = {
            ATTR_DAY_TYPE: c.day_type if c else "unknown",
            ATTR_TREND: c.trend_direction if c else "unknown",
            ATTR_TREND_MAGNITUDE: c.trend_magnitude if c else 0,
            # Issue #1341: prose in the backend language (hass.config.language) + the message wire sibling.
            ATTR_BRIEFING: _briefing_display(self.hass, self._last_briefing),
            ATTR_BRIEFING_SHORT: _briefing_display(self.hass, self._last_briefing_short),
            "briefing_msg": _briefing_msg_wire(self._last_briefing),
            "briefing_short_msg": _briefing_msg_wire(self._last_briefing_short),
            ATTR_NEXT_ACTION: self._compute_next_action(
                c,
                indoor_temp=_indoor_temp,
                outdoor_temp=_outdoor_temp,
                windows_physically_open=self._any_sensor_open(),
                ae=self.automation_engine,
            ),
            ATTR_AUTOMATION_STATUS: self._compute_automation_status(),
            ATTR_LEARNING_SUGGESTIONS: suggestions,
            ATTR_LEARNING_SUGGESTION_MSGS: suggestion_msgs,
            ATTR_COMPLIANCE_SCORE: compliance.get("comfort_score", 1.0),
            ATTR_NEXT_AUTOMATION_ACTION: next_auto[0],
            ATTR_NEXT_AUTOMATION_TIME: next_auto[1],
            ATTR_OCCUPANCY_MODE: self._occupancy_mode,
            ATTR_LAST_ACTION_TIME: self.automation_engine._last_action_time,
            ATTR_LAST_ACTION_REASON: self.automation_engine._last_action_reason,
            ATTR_FAN_STATUS: self._compute_fan_status(),
            ATTR_WHF_STATUS: self._append_indoor_blind_suffix(self._compute_whf_status(), card="whf"),
            ATTR_HVAC_FAN_STATUS: self._append_indoor_blind_suffix(self._compute_hvac_fan_status(), card="hvac"),
            ATTR_FAN_RUNTIME: self.automation_engine._get_fan_runtime_minutes(),
            ATTR_FAN_OVERRIDE_SINCE: self.automation_engine._fan_override_time,
            "blower_balance": self._blower_balance_attribute(),  # Issue #1587 step 4: the Fan Status attribute
            ATTR_FAN_RUNNING: fan_running,
            ATTR_HVAC_ACTION: hvac_action,
            "invariant_violations": _invariant_rows(_invariant_violations),
            "promise_summary": self.watch.summary(),  # Issue #1128 I8: Debug tab, null when none missed
            "hvac_control_issues": _hvac_control_issues,
            "entity_health_issues": _entity_health_rows(_entity_health_issues),
            "hvac_mode": hvac_mode,
            "target_temp": _target_temp,
            "target_temp_low": _target_temp_low,
            "target_temp_high": _target_temp_high,
            ATTR_HVAC_RUNTIME_TODAY: hvac_runtime_today,
            ATTR_THERMOSTAT_FAN_ONLY_RUNTIME_TODAY: thermostat_fan_only_runtime_today,
            ATTR_CONTACT_STATUS: self._compute_contact_status(),
            ATTR_AI_STATUS: self.claude_client.get_status()["status"] if self.claude_client else "disabled",
            ATTR_INDOOR_TEMP: _indoor_temp,
            ATTR_EFFECTIVE_TARGET_TEMP: _effective_target_temp,
            "coast_adjusted": el.coast_adjusted_attr(el.coast_view_of(self)),  # Issue #1956: None unless acting
            "sleep_indoor_sensor_active": _sleep_indoor_sensor_active,
            "thermostat_recalibration": self._thermostat_recal_status(),
            "thermal_learning": self.thermal_learning_status(),  # Issue #1545
            ATTR_OUTDOOR_TEMP: _outdoor_temp,
            ATTR_FORECAST_HIGH: c.today_high if c else None,
            ATTR_FORECAST_LOW: c.today_low if c else None,
            ATTR_FORECAST_HIGH_TOMORROW: c.tomorrow_high if c else None,
            ATTR_FORECAST_LOW_TOMORROW: c.tomorrow_low if c else None,
            "pre_cool_status": self._shown_pre_cool_status(),
            # Issue #1699: the Status line while an outdoor lockout or the season setting takes a side away.
            "zone_lockout_status": self._zone_lockout_status(),
            # Issue #361: WHF command-only mode status fields
            "whf_mode": (
                "disabled"
                if self.config.get(CONF_FAN_MODE, "") in ("", "none", None, FAN_MODE_DISABLED)
                else ("state-feedback" if self._fan_state_feedback_enabled() else "command-only")
            ),
            "whf_last_commanded": (
                "on"
                if self._last_commanded_fan_state is True
                else "off"
                if self._last_commanded_fan_state is False
                else None
            ),
            "whf_desired": bool(self.automation_engine._fan_active) if self.automation_engine else None,
        }

        # Append chart log entry (every coordinator tick — 30-min cadence)
        # Issue #1329: the thermostat and a dedicated outdoor sensor do not depend on the weather service, so a
        # weather outage must not blank them in the chart log (the live readings used for the dashboard above).
        await self.chart.add_poll_row(
            forecast.current_indoor_temp if forecast else _indoor_temp,
            forecast.current_outdoor_temp if forecast else _outdoor_temp,
        )

        # Issue #1598: the cycle no longer recomputes ``_thermal_factors`` here. Nothing has read them since #132
        # removed their last consumer, and the recompute scanned the whole chart log on the event loop every cycle.

        # Purge archive entries older than 7 days (bounded at ≤336 entries at 30-min resolution).
        _archive_expire_cutoff = int((dt_util.now() - timedelta(days=7)).timestamp())
        self._pred_archive = {k: v for k, v in self._pred_archive.items() if k >= _archive_expire_cutoff}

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
        # Issue #1983: a held backup thermostat may have to start (never raises; no-op without holds)
        await self.sources.async_hold_check("update")

        # Detect and emit post-cycle incidents
        self.watch.detect_incidents()

        # Issue #524: fan_remote_speed/fan_remote_timer_hours/fan_remote_timer_ends previously
        # only existed inside get_debug_state() (debug endpoint + diagnostics download), never in
        # this method's result -- which is what becomes coordinator.data and what api.py's main
        # status view actually reads. The dashboard's WHF card was unconditionally dark as a
        # result. See _compute_fan_remote_status_fields()'s docstring.
        result.update(self._compute_fan_remote_status_fields())

        return result

    def _weather_attrs_and_down(self) -> tuple[dict, bool]:
        """The weather entity's attributes, and whether it is missing or unavailable (Issue #1337)."""
        weather_entity = self.config.get("weather_entity")
        state = self.hass.states.get(weather_entity) if weather_entity else None
        if state is None:
            return {}, True
        return state.attributes, is_unavailable_state(state.state)

    def _outage_outdoor_temp(self) -> float | None:
        """Outdoor °F while the weather service is down, or None (Issues #1329, #1337)."""
        return self._outage_outdoor_reading()[0]

    def _outage_outdoor_reading(self) -> tuple[float | None, str | None]:
        """Outdoor °F while the weather service is down and where it came from (Issues #1329, #1337).

        A dedicated sensor / input_number's live reading first (``"sensor"``). Otherwise, as when the service is up,
        the value interpolated from the hourly forecast, here the kept one (``"kept_forecast"``). ``(None, None)``
        once neither exists. Never ``_get_weather_outdoor_temp()``'s 65°F placeholder.
        """
        if self.config.get("outdoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            sensor_value = self._live_dedicated_outdoor_temp()
            if sensor_value is not None:
                return sensor_value, "sensor"
        value, _method = _interpolate_hourly_outdoor_temp(self.weather.hourly, dt_util.now())
        return (value, "kept_forecast") if value is not None else (None, None)

    def _live_dedicated_outdoor_temp(self) -> float | None:
        """The configured dedicated outdoor sensor's live reading in °F, or None (Issue #1329).

        Only for the sensor / input_number sources, and only a successful read: this never falls back to the
        weather service (it is the weather-outage path) and never to ``_get_weather_outdoor_temp()``'s placeholder.
        """
        if self.config.get("outdoor_temp_source") not in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            return None
        value, reason = self._read_outdoor_sensor()
        return value if reason is None else None

    def _read_outdoor_sensor(self) -> tuple[float | None, str | None]:
        """Read the configured dedicated outdoor sensor as °F (Issue #1032).

        Returns ``(value_f, None)`` or ``(None, reason)`` with ``reason`` one of
        ``not_configured``, ``entity_missing``, ``unavailable``, ``non_numeric``,
        ``non_finite``, ``implausible``, ``stale``. Pure read — the caller owns the fallback.
        """
        source = self.config.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE)
        entity_id = self.config.get("outdoor_temp_entity")
        if not entity_id:
            return None, "not_configured"
        unit = self.config.get("temp_unit", "fahrenheit")
        state = self.hass.states.get(entity_id)
        value_f, reason = read_sensor_state_f(state, unit)
        if reason is not None:
            return None, reason
        # read_sensor_state_f returns a value exactly when it returns no reason.
        value_f = cast(float, value_f)
        if not MIN_PLAUSIBLE_OUTDOOR_F <= value_f <= MAX_PLAUSIBLE_OUTDOOR_F:
            return None, "implausible"
        if self._outdoor_reading_glitched(entity_id, state, value_f):
            return None, "implausible"  # Issue #1689: the sensor's reconnect value (0 % / 32 F, or first after down)
        # Stale check: `sensor` only (an input_number helper legitimately stays unchanged for days).
        # last_reported updates on every report even when the value is unchanged; older HA lacks it.
        # Fails open (treated as fresh) when no real datetime is available (stubs, old HA).
        if stale_check_applies(entity_id, source) and is_sensor_stale(
            state, OUTDOOR_SENSOR_STALE_HOURS, dt_util.utcnow()
        ):
            return None, "stale"
        return value_f, None

    def _reconnect_watch_for(self) -> ReconnectWatch:
        """This zone's reconnect memory (created on first use for coordinators built without ``__init__``)."""
        watch = self.__dict__.get("_reconnect_watch")
        if not isinstance(watch, ReconnectWatch):
            watch = ReconnectWatch()
            self._reconnect_watch = watch
        return watch

    def _outdoor_reading_glitched(self, entity_id: str, state: Any, value_f: float) -> bool:
        """True for the outdoor sensor's reconnect glitch (Issue #1689; the shared ``paired_glitch`` rule).

        Occupant view: after an outage the outdoor sensor can report 0 % / 32.0 F for a few seconds; Climate Advisor
        keeps using the weather service for that moment instead of deciding on a false freezing night. The humidity
        paired with the reading is the humidity sensor on the SAME device (cache-only lookup, so this stays a pure
        read); without one only the "first reading after unavailable" rule applies. Never raises.
        """
        try:
            rh = None
            for cand in self._cached_companions(entity_id, "humidity", False):
                rh = read_humidity_state(self.hass, cand)
                if rh is not None:
                    break
            first_after = self._reconnect_watch_for().first_after_unavailable(entity_id, state, dt_util.utcnow())
            return paired_glitch(value_f, rh, first_after_unavailable=first_after)
        except Exception:  # noqa: BLE001 - a glitch check never blocks a real reading
            return False

    def _note_outdoor_sensor_state(
        self, reason: str | None, entity_id: str | None, source_in_use: str | None, value_f: float | None
    ) -> None:
        """Track sensor-fallback state and announce transitions only (Issue #1032).

        Called on every outdoor read (several times per tick), so the INFO log and the
        Activity Log event fire once per episode: None→reason (fallback), reason A→B, and
        reason→None (recovered). The current reason is always tracked (it drives the Settings
        text), but nothing is announced while the startup coalesce is active — the sensor
        entity may simply not be loaded yet at HA boot.
        """
        # getattr defaults: several tests build the coordinator via object.__new__ (bypassing __init__).
        self._outdoor_sensor_fallback_reason = reason
        if getattr(self, "_startup_coalesce_active", True):
            return
        announced = getattr(self, "_outdoor_sensor_fallback_announced", None)
        if reason == announced:
            return
        step = next_fallback_episode(
            reason, announced, getattr(self, "_outdoor_sensor_fallback_since", None), dt_util.now()
        )
        if step.kind == "none":
            return
        if step.kind in ("fallback", "changed"):
            _LOGGER.info(
                "Outdoor sensor fallback: reason=%s entity=%s using=%s value_f=%s",
                reason,
                entity_id,
                source_in_use,
                f"{value_f:.1f}" if value_f is not None else "unknown",
            )
            self._emit_event(
                "outdoor_sensor_fallback",
                {"reason": reason, "entity": entity_id, "source_in_use": source_in_use, "value_f": value_f},
            )
        else:
            minutes = step.minutes_down
            _LOGGER.info(
                "Outdoor sensor recovered: entity=%s previous_reason=%s minutes_in_fallback=%s value_f=%s",
                entity_id,
                announced,
                minutes,
                f"{value_f:.1f}" if value_f is not None else "unknown",
            )
            self._emit_event(
                "outdoor_sensor_recovered",
                {"entity": entity_id, "value_f": value_f, "previous_reason": announced, "minutes_in_fallback": minutes},
            )
        self._outdoor_sensor_fallback_since = step.since
        self._outdoor_sensor_fallback_announced = step.announced

    def _get_outdoor_temp(self, weather_attrs: dict, *, weather_down: bool = False) -> float | None:
        """Read outdoor temperature based on configured source type.

        Issue #1337: ``weather_down`` (the weather entity missing or unavailable) never falls back to the weather
        service, whose only answer would be the 65°F placeholder: a failed or absent sensor uses the kept forecast
        (``_outage_outdoor_temp()``), and the result is None once that is gone too. Always a float otherwise.
        """
        source = self.config.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE)

        if source not in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            if weather_down:
                return self._outage_outdoor_temp()
            return self._get_weather_outdoor_temp(weather_attrs)[0]

        sensor_value, reason = self._read_outdoor_sensor()
        entity_id = self.config.get("outdoor_temp_entity")
        if reason is None:
            self._note_outdoor_sensor_state(None, entity_id, None, sensor_value)
            return sensor_value
        if weather_down:
            kept_value = self._outage_outdoor_temp()
            self._note_outdoor_sensor_state(
                reason, entity_id, "kept_forecast" if kept_value is not None else None, kept_value
            )
            return kept_value
        value_f, weather_source = self._get_weather_outdoor_temp(weather_attrs)
        self._note_outdoor_sensor_state(reason, entity_id, weather_source, value_f)
        return value_f

    def _get_weather_outdoor_temp(self, weather_attrs: dict) -> tuple[float, str]:
        """Weather-service outdoor temperature and which weather path produced it.

        Returns ``(value_f, source_label)`` with ``source_label`` one of
        ``weather_interpolation`` / ``weather_attribute`` (Issue #1032: the label is recorded in
        the sensor-fallback event so the Activity Log says what was actually used).
        """
        unit = self.config.get("temp_unit", "fahrenheit")

        # weather_service source or fallback: interpolate between the two nearest
        # hourly-forecast points instead of trusting the weather integration's live
        # "temperature" attribute directly — that attribute is itself often just a
        # coarse point-sample of the same hourly model (e.g. Met.no refreshes ~hourly),
        # so it can lag or lead true current conditions by up to ~an hour during a
        # temperature ramp (Issue #511).
        interpolated, method = _interpolate_hourly_outdoor_temp(self.weather.hourly, dt_util.now())
        if interpolated is not None:
            # Hourly forecast entries are already normalised to internal °F at the
            # source by WeatherLive._fetch_hourly() (Issue #1015) — no conversion here
            # (converting again would double-convert on Celsius installs).
            interpolated_f = interpolated
            if method == "edge-nearest":
                _LOGGER.debug(
                    "Outdoor temp: edge-clamped interpolation (%.1f°F) — now is outside the hourly forecast range",
                    interpolated_f,
                )
            self._hourly_interp_unavailable_streak = 0
            return interpolated_f, "weather_interpolation"

        # Issue #874: retry-style escalation, two independent pieces working together:
        # 1. This branch (interpolation unusable this cycle — could be transient, e.g. a
        #    brief hourly-forecast gap) escalates INFO -> WARNING only once the failure
        #    persists past a short streak, instead of warning on every single occurrence.
        # 2. The DEBUG call site in WeatherLive._fetch_hourly() (a stronger, more
        #    definitive signal — the underlying service call itself failed/unsupported)
        #    fires a one-time ERROR the first time it's confirmed, then stays DEBUG-only.
        # Defensive default: several existing tests build the coordinator as a bare
        # MagicMock() or via object.__new__() (bypassing __init__), where an unset
        # attribute is either missing entirely or auto-vivifies as a truthy MagicMock
        # (never the real getattr default) — isinstance guards against both.
        _streak = getattr(self, "_hourly_interp_unavailable_streak", 0)
        if not isinstance(_streak, int):
            _streak = 0
        self._hourly_interp_unavailable_streak = _streak + 1
        _hourly_interp_log = _LOGGER.info if self._hourly_interp_unavailable_streak <= 3 else _LOGGER.warning
        _hourly_interp_log(
            "Hourly forecast interpolation unavailable for outdoor temp — "
            "falling back to weather nowcast attribute (integration may not support hourly forecasts)"
        )
        return to_fahrenheit(float(weather_attrs.get("temperature", 65)), unit), "weather_attribute"

    # ------------------------------------------------------------------
    # Thermostat recalibration after a heating shutdown (Issue #1676)
    # ------------------------------------------------------------------

    def _recal_for_resolver(self) -> ThermostatRecal | None:
        """The recalibration state for the indoor resolver and learning, or None when the occupant turned the guard off
        (``thermostat_recalibration_guard``) or the coordinator has none (tests)."""
        if self.config.get(CONF_THERMOSTAT_RECAL_GUARD, DEFAULT_THERMOSTAT_RECAL_GUARD) is False:
            return None
        recal = getattr(self, "_recal", None)
        return recal if isinstance(recal, ThermostatRecal) else None

    def _thermostat_recal_active(self) -> bool:
        """True while the thermostat is reading falsely high after a heating shutdown (Issue #1676)."""
        recal = self._recal_for_resolver()
        return recal is not None and recal.active

    def _learning_indoor_f(self) -> float | None:
        """The always-primary reading thermal learning samples (Issue #895), or None while the thermostat recalibrates.

        Issue #1676: every learning input (v3 observations, swing and coast, the cycle recorder) reads through here, so
        the false reading is treated like a missing one: the sample is skipped, never fitted.
        """
        if self.learning_exclusion():
            return None
        return self._get_indoor_temp_with_provenance().primary_value

    # ------------------------------------------------------------------
    # Issue #1545: the one thermal-learning exclusion resolver
    # ------------------------------------------------------------------

    def learning_exclusion(self, now: datetime | None = None) -> frozenset[str]:
        """The reasons thermal learning is excluded now (empty = it may learn): ``paused`` (the Thermal learning switch
        is off, or was turned back on less than ``PAUSE_TAIL_S`` ago), ``learning_off`` (the Enable Learning option is
        off) and ``recal`` (the thermostat recalibrates, Issue #1676). EVERY learning path asks here: the v3
        observations, swing and coast samples, the cycle recorder, the chart rows' ``learn_excl`` mask, and (through
        ``_learning_fits_blocked``) every model refit. Never raises."""
        try:
            return resolve_learning_exclusion(
                getattr(self, "_thermal_learning", None),
                now or dt_util.now(),
                learning_enabled=bool(self.config.get("learning_enabled", True)),
                recal_active=self._thermostat_recal_active(),
                second_source_running=self.source_learning.second_running(),
                fireplace=self.fireplace.masks_learning(now or dt_util.now()),
            )
        except Exception:  # noqa: BLE001 - a resolver failure must never break a listener; learning reads as allowed
            _LOGGER.debug("learning exclusion resolver failed", exc_info=True)
            return frozenset()

    def _learning_fits_blocked(self) -> bool:
        """True while a reason stops the model REFITS (``paused`` or ``learning_off``; not the short ``recal``)."""
        return blocks_fits(self.learning_exclusion())

    @property
    def thermal_learning_enabled(self) -> bool:
        """The Thermal learning switch (True = learning on; the after-heat tail may still hold it excluded)."""
        return bool(self._thermal_learning.enabled)

    def thermal_learning_status(self, now: datetime | None = None) -> dict[str, Any]:
        """The Status / diagnostics / AI view of the learning state (one source: the resolver)."""
        now = now or dt_util.now()
        pause = self._thermal_learning
        reasons = sorted(self.learning_exclusion(now))
        return {
            "switch_on": bool(pause.enabled),
            "excluded": bool(reasons),
            "reasons": reasons,
            "paused_since": pause.off_since.isoformat() if pause.off_since else None,
            "tail_until": pause.tail_until.isoformat() if pause.in_tail(now) and pause.tail_until else None,
        }

    async def async_set_thermal_learning(self, enabled: bool) -> None:
        """The Thermal learning switch (switch entity and dashboard). Off: learning stops at once (open learning windows
        are dropped, the pause start is announced); on: learning resumes after the ``PAUSE_TAIL_S`` after-heat tail.
        Saved at once. Never raises."""
        now = dt_util.now()
        changed = self._thermal_learning.turn_on(now) if enabled else self._thermal_learning.turn_off(now)
        if not changed:
            return
        _LOGGER.info(
            "Thermal learning %s (zone=%s)%s",
            "switched on" if enabled else "paused",
            self._zone_log_id(),
            f"; the after-heat tail holds it excluded until {self._thermal_learning.tail_until}" if enabled else "",
        )
        if enabled:
            self._clear_thermal_learning_reminder()
            self._emit_event(
                "thermal_learning_resumed",
                {
                    "zone": self._indoor_zone_title(),
                    "tail_s": PAUSE_TAIL_S,
                    "tail_until": self._thermal_learning.tail_until.isoformat()
                    if self._thermal_learning.tail_until
                    else None,
                },
            )
        else:
            self._learning_close_windows("thermal learning paused")
            # a marked row at the moment of the pause (no event label), so a pause starting between two 30-minute polls
            # does not leave the steps up to the next poll looking like clean learning data
            self.chart.add_occupancy_row(None)
            self._emit_event(
                "thermal_learning_paused",
                {"zone": self._indoor_zone_title(), "since": now.isoformat()},
            )
        self._spawn(self._async_save_state())

    def _tick_thermal_learning(self, now: datetime) -> None:
        """5-minute tick: announce the end of the after-heat tail once, raise the 7-day Repairs reminder while the
        switch has been off longer than ``PAUSE_REMINDER_AFTER_S`` (cleared when it is switched on). Never raises."""
        try:
            pause = self._thermal_learning
            if pause.tail_ended(now):
                tail_end = pause.tail_until
                pause.clear_tail()
                _LOGGER.info("Thermal learning pause ended: zone=%s (after-heat tail over)", self._zone_log_id())
                # Announced only when it is news: not when the tail ran out while Home Assistant was down (the Activity
                # row would carry the wrong time), and not while another reason (learning turned off) still excludes.
                late = tail_end is not None and seconds_since(tail_end, now=now) > THERMAL_TAIL_ANNOUNCE_WINDOW_S
                if not late and not (self.learning_exclusion(now) - {REASON_RECAL}):
                    self._emit_event(
                        "thermal_learning_pause_ended",
                        {"zone": self._indoor_zone_title()},
                    )
                self._spawn(self._async_save_state())
                self.async_update_listeners()  # the switch's attributes (excluded / tail_until) changed
            if pause.off_longer_than(now, PAUSE_REMINDER_AFTER_S):
                self._raise_thermal_learning_reminder(pause.off_since or now)
            elif pause.enabled:
                self._clear_thermal_learning_reminder()  # idempotent: also removes a stale notice from an earlier run
            elif self._thermal_learning_reminded:
                self._clear_thermal_learning_reminder()
        except Exception:  # noqa: BLE001 - a notice must never break the tick
            _LOGGER.debug("thermal learning tick failed", exc_info=True)

    def _thermal_learning_issue_id(self) -> str:
        return f"{ISSUE_THERMAL_LEARNING_PAUSED}_{getattr(self, '_entry_id', None) or 'default'}"

    def _raise_thermal_learning_reminder(self, since: datetime) -> None:
        """The zone's Repairs reminder that Thermal learning has been off for over a week (Issue #1545). One issue per
        zone, ignorable (never fixable: the switch is the fix), persistent; created once per pause."""
        if self._thermal_learning_reminded:
            return
        self._thermal_learning_reminded = True
        try:
            local = dt_util.as_local(since)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._thermal_learning_issue_id(),
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_THERMAL_LEARNING_PAUSED,
                translation_placeholders={
                    "zone": self._indoor_zone_title(),
                    "date": i18n.render(
                        i18n.Msg("common.date_time", date=i18n.Date(local), time=i18n.Time(local)),
                        i18n.hass_language(self.hass),
                    ),
                },
            )
        except Exception:  # noqa: BLE001 - a notice must never break the tick
            _LOGGER.debug("Thermal learning Repairs reminder failed", exc_info=True)

    def _clear_thermal_learning_reminder(self) -> None:
        """Remove the Repairs reminder (the switch is on again, or the zone is going away). Never raises."""
        self._thermal_learning_reminded = False
        try:
            ir.async_delete_issue(self.hass, DOMAIN, self._thermal_learning_issue_id())
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Thermal learning Repairs reminder removal failed", exc_info=True)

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
        rec = self._today_record
        return bool(rec is not None and rec.windows_physically_opened and rec.window_physical_close_time is None)

    def whole_house_fan_recommendation(self) -> WhfSignal | None:
        """The "Whole-house fan recommended" signal (Issue #1940); None when it does not apply (no engine, a fan mode
        other than the whole-house fan) or cannot be read (the entity is unavailable then). Asked with the
        coordinator's facts (``decide_sync``), like every engine decision."""
        ae = getattr(self, "automation_engine", None)
        if ae is None or self.config.get(CONF_FAN_MODE) != FAN_MODE_WHOLE_HOUSE:
            return None
        try:
            facts = decide_sync(
                self,
                ae.whole_house_fan_signal_facts,
                economizer_windows_open=self._economizer_windows_open(),
                current_hour=dt_util.now().hour,
            )
            return decide_whf_signal(facts) if facts is not None else None
        except Exception:  # noqa: BLE001 - a display signal never breaks the entity
            _LOGGER.debug("whole-house fan recommended signal unavailable", exc_info=True)
            return None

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
        ``_push_override_card_status`` pattern: display only, no automation cycle)."""
        data = getattr(self, "data", None)
        if isinstance(data, dict) and getattr(self, "automation_engine", None) is not None:
            data["blower_balance"] = self._blower_balance_attribute()
            data[ATTR_FAN_STATUS] = self._compute_fan_status()
            data[ATTR_HVAC_FAN_STATUS] = self._append_indoor_blind_suffix(self._compute_hvac_fan_status(), card="hvac")
        self.async_update_listeners()

    def blower_balance_trial_running(self) -> bool:
        """True while Climate Advisor's blower balancing test (Issue #1587 step 4) or balancing run (step 5) runs the
        blower."""
        live = getattr(self, "_blower_balance", None)
        return isinstance(live, BlowerBalanceLive) and live.run is not None

    def apply_away_delay(self, data: Mapping[str, Any]) -> None:
        """The saved delay after leaving (Issue #1985), used the next time everyone leaves; a wait already running keeps
        its time."""
        if isinstance(getattr(self, "config", None), dict):
            self.config[CONF_AWAY_DELAY_MINUTES] = away_delay_minutes(data)

    def apply_away_strategy(self, data: Mapping[str, Any]) -> bool:
        """Make a changed "When away" choice take effect at once (Issue #1985, no reload); False when unchanged.

        While nobody is home (the away timer expired, or Vacation) the occupancy handler re-plans the band (held at
        the safety limits or not) and the thermostats are re-routed, so a thermostat now set to Off is turned off once
        and one set back to Away temperatures takes its job back. Never raises."""
        config = getattr(self, "config", None)
        if not isinstance(config, dict):
            return False
        changed = False
        for key in (CONF_AWAY_STRATEGY_MAIN, CONF_AWAY_STRATEGY_SECOND):
            new = data.get(key)
            if new == config.get(key):
                continue
            changed = True
            if new is None:
                config.pop(key, None)
            else:
                config[key] = new
        if not changed:
            return False
        occ = getattr(self, "_occupancy_mode", OCCUPANCY_HOME)
        ae = self.automation_engine
        in_force = occ == OCCUPANCY_VACATION or (
            occ == OCCUPANCY_AWAY and not getattr(ae, "_away_setback_pending", False)
        )
        _LOGGER.info(
            "When away changed: main=%s extra=%s (zone=%s, occupancy=%s, re-planned now=%s)",
            config.get(CONF_AWAY_STRATEGY_MAIN, DEFAULT_AWAY_STRATEGY),
            config.get(CONF_AWAY_STRATEGY_SECOND, DEFAULT_AWAY_STRATEGY),
            self._zone_log_id(),
            occ,
            in_force,
        )
        if in_force:
            self._spawn(self._async_away_strategy_replan(occ))
        self.async_update_listeners()
        return True

    async def _async_away_strategy_replan(self, occupancy_mode: str) -> None:
        """Re-plan the band and the thermostats for a changed "When away" choice (Issue #1985). Never raises."""
        try:
            await self._run_occupancy_handler(occupancy_mode)
        except Exception:  # noqa: BLE001 - a setting change must never break the update listener
            _LOGGER.warning("When away: re-plan failed", exc_info=True)
        if self.sources.router is not None:
            await self.sources.async_reroute("when away changed")
        self.chart.add_occupancy_row(None)  # the chart's band starts or ends here
        self._push_occupancy_card_status()

    def _learning_close_windows(self, why: str) -> None:
        """Drop the learning windows open when learning becomes excluded, so nothing learned before the change is
        completed with data from after it (Issue #1545; the #1676 recalibration does the same): open coast windows
        and swing candidates are discarded unrecorded, open v3 observations are abandoned, and the cycle recorder sees
        a ``gap``. An open cycle keeps its clean part before the change."""
        dropped = self.swing.drop_open()
        self.observations.drop_all()
        self.cycles.gap(CUT_LEARNING_EXCLUDED)
        _LOGGER.info("Thermal learning windows closed (%s): coast_windows_dropped=%s", why, dropped or "none")

    def _observe_thermostat_recal(self, *, previous_action: str | None = None) -> None:
        """Feed the thermostat's own reading to the recalibration watch and announce what changed (Issue #1676).

        Event loop only (it announces). Called first by ``_async_thermostat_changed`` (``previous_action``: the old
        state's ``hvac_action``, so a run that ends in this very event still counts as recent heating) and by
        ``_refresh_indoor_sensor_health`` (the periodic ticks and updates). Only on the ``climate_fallback`` source: a
        dedicated sensor is not the thermostat's reading. Never raises.
        """
        recal = self._recal_for_resolver()
        if recal is None:
            return
        if self.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK) != TEMP_SOURCE_CLIMATE_FALLBACK:
            return
        try:
            now = dt_util.now()
            if str(previous_action).lower() == "heating":
                recal.note_heating(now)
            climate_entity: Any = self.config.get("climate_entity")
            state = self.hass.states.get(climate_entity)
            action = state.attributes.get("hvac_action") if state is not None else None
            step = recal.observe(now, self._get_indoor_temp_with_provenance().primary_value, action)
            if step is not None:
                self._announce_thermostat_recal(step)
        except Exception:  # noqa: BLE001 - the watch must never break the listener or the funnel
            _LOGGER.debug("Thermostat recalibration watch failed", exc_info=True)

    def _announce_thermostat_recal(self, step: RecalStep) -> None:
        """Log, record and notify one recalibration transition (Issue #1676).

        Start: one WARNING line, a ``thermostat_recalibration_started`` Activity event, the zone's Repairs notice, and
        the learning windows open right now are closed so the false reading never enters them. End: one line (INFO when
        it settled, WARNING when it ran out of time) and a ``thermostat_recalibration_ended`` event. The switch of the
        room's sensor itself is the ``indoor_source_changed`` row from ``_note_indoor_source``.
        """
        zone = self._indoor_zone_title()
        thermostat = str(self.config.get("climate_entity") or "")
        jump = round(step.reading_f - step.baseline_f, 2)
        if step.kind == RECAL_STARTED:
            alternate = self._get_indoor_temp_with_provenance().recal_entity
            alt_name = self._indoor_friendly_name(alternate) if alternate else None
            _LOGGER.warning(
                'Thermostat recalibration detected: zone="%s" thermostat=%s reading=%.2f°F before=%.2f°F jump=%.2f°F'
                " (heating stopped below the setpoint, a high-limit trip); %s",
                zone,
                thermostat,
                step.reading_f,
                step.baseline_f,
                jump,
                f"room temperature from {alternate} until it settles, thermal learning paused"
                if alternate
                else "no other temperature sensor configured: still using the thermostat's reading,"
                " thermal learning paused",
            )
            self._emit_event(
                "thermostat_recalibration_started",
                {
                    "zone": zone,
                    "thermostat": thermostat,
                    "thermostat_name": self._indoor_friendly_name(thermostat),
                    "reading_f": round(step.reading_f, 2),
                    "baseline_f": round(step.baseline_f, 2),
                    "jump_f": jump,
                    "alternate_entity": alternate,
                    "alternate_name": alt_name,
                },
            )
            self._raise_thermostat_recal_issue(alt_name, step.since)
            self._recal_close_learning_windows()
            return
        _LOGGER.log(
            logging.WARNING if step.kind == RECAL_TIMED_OUT else logging.INFO,
            'Thermostat recalibration ended: zone="%s" thermostat=%s how=%s minutes=%.1f peak=%.2f°F reading=%.2f°F'
            " before=%.2f°F",
            zone,
            thermostat,
            step.kind,
            step.minutes,
            step.peak_f,
            step.reading_f,
            step.baseline_f,
        )
        self._emit_event(
            "thermostat_recalibration_ended",
            {
                "zone": zone,
                "thermostat": thermostat,
                "thermostat_name": self._indoor_friendly_name(thermostat),
                "how": step.kind,
                "minutes": step.minutes,
                "peak_f": round(step.peak_f, 2),
                "reading_f": round(step.reading_f, 2),
                "baseline_f": round(step.baseline_f, 2),
            },
        )

    def _raise_thermostat_recal_issue(self, alt_name: str | None, since: datetime) -> None:
        """Create or refresh the zone's Repairs notice for a recalibration (Issues #1676, #1880).

        One issue per zone (``thermostat_recalibration_<entry_id>``), persistent so it survives a restart. Issue #1880
        (Home Assistant's Repairs pattern): while trips keep coming the notice is only refreshed (wording and time of
        the latest trip), so one the occupant ignored stays ignored; after ``RECAL_ISSUE_QUIET_DAYS`` without a trip
        ``_tick_recal_notice`` deletes it, so the next trip is a NEW notice that shows. Fixable: the Fix step offers
        "It's been fixed", "Ignore until it stops and comes back" and "Ignore forever" (``repairs.py``); ``data``
        carries the zone. The trip time is saved at once. Removed with the zone (``async_remove_entry``), never on a
        reload. Never raises.
        """
        entry_id = getattr(self, "_entry_id", None) or "default"
        try:
            notice = self._recal_notice_state()
            notice.note_trip(since)
            issue_id = self._recal_issue_id()
            existing = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
            if existing is None or getattr(existing, "issue_id", None) != issue_id:
                _LOGGER.info("Thermostat recalibration Repairs notice raised: zone=%s", self._zone_log_id())
            elif existing.dismissed_version is not None:
                _LOGGER.info(
                    "Thermostat recalibration Repairs notice refreshed, still ignored by the occupant: zone=%s%s",
                    self._zone_log_id(),
                    " (ignored forever)" if notice.ignore_forever else "",
                )
            local = dt_util.as_local(since)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                data={"entry_id": entry_id},
                is_fixable=True,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=(
                    ISSUE_THERMOSTAT_RECALIBRATION if alt_name else ISSUE_THERMOSTAT_RECALIBRATION_NO_ALTERNATE
                ),
                translation_placeholders={
                    "zone": self._indoor_zone_title(),
                    "thermostat": self._indoor_friendly_name(self.config.get("climate_entity")),
                    "sensor": alt_name or "",
                    "time": i18n.render(
                        i18n.Msg("common.date_time", date=i18n.Date(local), time=i18n.Time(local)),
                        i18n.hass_language(self.hass),
                    ),
                },
            )
            self._spawn(self._async_save_state())
        except Exception:  # noqa: BLE001 - a notice must never break the funnel
            _LOGGER.debug("Thermostat recalibration Repairs notice failed", exc_info=True)

    # ---- Issue #1880: the recalibration notice follows Home Assistant's Repairs pattern ---------------------------

    def _recal_issue_id(self) -> str:
        return f"{ISSUE_THERMOSTAT_RECALIBRATION}_{getattr(self, '_entry_id', None) or 'default'}"

    def _recal_notice_state(self) -> RecalNotice:
        """The zone's notice state (created on first use for a coordinator built without ``__init__``)."""
        notice = getattr(self, "_recal_notice", None)
        if not isinstance(notice, RecalNotice):
            notice = RecalNotice()
            self._recal_notice = notice
        return notice

    def _restore_recal_notice(self, raw: object) -> None:
        """Restore the last trip and the "Ignore forever" flag (a state file without the key reads as none)."""
        self._recal_notice = RecalNotice.from_state(raw)

    def _tick_recal_notice(self, now: datetime) -> None:
        """5-minute tick: delete the recalibration notice when its problem is gone (Issue #1880). Never raises.

        Gone = the guard is switched off (nothing is detected any more), or no trip for ``RECAL_ISSUE_QUIET_DAYS``
        unless the occupant chose "Ignore forever". A notice with no known trip time (raised by a version before
        #1880, or the state file was lost) starts its quiet spell now rather than being deleted at once.
        """
        try:
            issue_id = self._recal_issue_id()
            issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
            if issue is None or getattr(issue, "issue_id", None) != issue_id:  # none (or a registry stand-in)
                return
            notice = self._recal_notice_state()
            if self.config.get(CONF_THERMOSTAT_RECAL_GUARD, DEFAULT_THERMOSTAT_RECAL_GUARD) is False:
                _LOGGER.info(
                    "Thermostat recalibration Repairs notice removed: zone=%s (the recalibration guard is off)",
                    self._zone_log_id(),
                )
                notice.ignore_forever = False
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                self._spawn(self._async_save_state())
                return
            if notice.last_trip is None:
                notice.note_trip(now)
                _LOGGER.info(
                    "Thermostat recalibration Repairs notice has no known trip time: zone=%s; its quiet spell starts"
                    " now",
                    self._zone_log_id(),
                )
                self._spawn(self._async_save_state())
                return
            if notice.ignore_forever or not notice.quiet_spell_over(now):
                return
            _LOGGER.info(
                "Thermostat recalibration Repairs notice removed: zone=%s (no trip since %s, %d days); the next trip"
                " raises a new notice",
                self._zone_log_id(),
                notice.last_trip.isoformat(),
                RECAL_ISSUE_QUIET_DAYS,
            )
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        except Exception:  # noqa: BLE001 - a notice must never break the tick
            _LOGGER.debug("Thermostat recalibration notice tick failed", exc_info=True)

    def set_recal_notice_ignore_forever(self, forever: bool) -> None:
        """The Fix step's choice (Issue #1880): True = "Ignore forever" (never deleted after a quiet spell), False =
        "Ignore until it stops and comes back" / "It's been fixed". Saved at once."""
        notice = self._recal_notice_state()
        if notice.ignore_forever == forever:
            return
        notice.ignore_forever = forever
        _LOGGER.info("Thermostat recalibration Repairs notice: zone=%s ignore_forever=%s", self._zone_log_id(), forever)
        self._spawn(self._async_save_state())

    def _on_recal_issue_updated(self, data: Mapping[str, Any]) -> None:
        """Issue registry change (Issue #1880): the occupant's Unignore of this zone's recalibration notice, or its
        deletion, drops "Ignore forever". Never raises."""
        try:
            if data.get("domain") != DOMAIN or data.get("issue_id") != self._recal_issue_id():
                return
            if not self._recal_notice_state().ignore_forever:
                return
            if data.get("action") == "remove":
                self.set_recal_notice_ignore_forever(False)
                return
            issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self._recal_issue_id())
            if issue is not None and issue.dismissed_version is None:
                _LOGGER.info(
                    "Thermostat recalibration Repairs notice un-ignored by the occupant: zone=%s", self._zone_log_id()
                )
                self.set_recal_notice_ignore_forever(False)
        except Exception:  # noqa: BLE001 - a listener must never raise
            _LOGGER.debug("Thermostat recalibration notice update failed", exc_info=True)

    def _recal_close_learning_windows(self) -> None:
        """Close the learning windows open at the jump so the false reading never enters them (Issue #1676).

        The coast windows (post-run overshoot, ``swing.coast_*``) are dropped unrecorded: their extreme would be the
        false reading. The cycle recorder treats it as the thermostat going unavailable (``gap``): an open cycle keeps
        its clean part before the jump. Samples taken while it lasts are skipped by ``_learning_indoor_f``.
        """
        dropped = self.swing.drop_coasts()
        self.cycles.gap("unavailable")
        _LOGGER.info(
            "Thermal learning paused for the thermostat recalibration: coast_windows_dropped=%s", dropped or "none"
        )

    def _thermostat_recal_status(self) -> dict[str, Any] | None:
        """The Status card's recalibration line, or None when the thermostat is not recalibrating (Issue #1676)."""
        recal = self._recal_for_resolver()
        if recal is None or not recal.active:
            return None
        alternate = self._get_indoor_temp_with_provenance().recal_entity
        return {
            "since": recal.since.isoformat() if recal.since is not None else None,
            "entity": alternate,
            "name": self._indoor_friendly_name(alternate) if alternate else None,
        }

    def _refresh_indoor_sensor_health(self) -> None:
        """Single event-loop funnel that detects indoor sensor failure episodes (Issue #1033).

        The ONLY caller of ``_note_indoor_sensor_state`` and therefore the only place the
        indoor sensor unavailable/recovered events originate. Never call this from
        ``_get_indoor_temp*``, ``_emit_event`` (which reads indoor temp), the resolver, the
        engine or ``get_chart_data`` (runs in an executor thread). Event loop only.
        """
        self._observe_thermostat_recal()  # Issue #1676: first, so the reading below already reflects it
        reading = self._get_indoor_temp_with_provenance()
        primary_entity = self._primary_indoor_entity()
        self._note_indoor_sensor_state("primary", reading.reason, primary_entity, reading.primary_value)
        self._note_indoor_companion(reading)
        self._note_indoor_source(reading)
        sleep_entity = self.config.get("sleep_indoor_temp_entity")
        if sleep_entity and sleep_sensor_counts(
            _in_sleep_window(dt_util.now(), self.config), self._promise_occupancy()
        ):
            self._note_indoor_sensor_state("sleep", reading.sleep_reason, sleep_entity, reading.value)
        else:
            if getattr(self, "_indoor_sleep_fallback_announced", None) is not None:
                _LOGGER.debug("Indoor sensor episode cleared: role=sleep reason=window_ended_or_unconfigured")
            self._indoor_sleep_fallback_reason = None
            self._indoor_sleep_fallback_announced = None
            self._indoor_sleep_fallback_since = None

    def _note_indoor_companion(self, reading: IndoorTempReading) -> None:
        """Track and announce the thermostat's finer companion sensor entering/leaving use (Issue #1230 R1b).

        Called only by ``_refresh_indoor_sensor_health`` (event loop). The current state always drives the Settings
        label. It announces nothing about a switch: the one INFO line and Activity entry per real change of the room's
        sensor come from ``_note_indoor_source`` (Issue #1230 R1c). Ambiguity (two candidates both usable) is noted
        once at INFO.
        """
        using, reason = reading.companion_entity, reading.companion_reason
        self._companion_ensure_tracking_attrs()
        self._indoor_companion_in_use = using
        self._indoor_companion_reason = reason
        if reason == "ambiguous" and not self._indoor_companion_ambiguous_logged:
            self._indoor_companion_ambiguous_logged = True
            _LOGGER.info(
                "Thermostat companion sensor not used: several temperature sensors on the thermostat's device all"
                " match its reading (candidates=%s); keeping the thermostat's own reading",
                ", ".join(getattr(self._companion, "entities", ())),
            )

    def _indoor_source_ensure_attrs(self) -> None:
        """Default the source-switch attrs on coordinators built via ``object.__new__`` (tests)."""
        self._sources_announced_map()
        for name, default in (
            ("_indoor_source_announced_role", None),
            ("_indoor_source_left_sleep_failed", False),
            ("_indoor_source_announced_recal", False),
        ):
            if not hasattr(self, name):
                setattr(self, name, default)
        if not hasattr(self, "_indoor_source_companions_seen"):
            self._indoor_source_companions_seen = set()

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

    def _indoor_source_role(self, entity_id: str, reading: IndoorTempReading) -> str:
        """Code of the role of the sensor CA reads the room from (``sleep_sensor``, ``finer_sensor``, ``thermostat``,
        ``dedicated_sensor``); ``_SOURCE_ROLE_KEYS`` names each in words."""
        if reading.remote_context is not None or entity_id == self.config.get("sleep_indoor_temp_entity"):
            return "sleep_sensor"
        if entity_id in getattr(getattr(self, "_companion", None), "entities", ()):
            return "finer_sensor"
        if entity_id == self.config.get("climate_entity"):
            return "thermostat"
        return "dedicated_sensor"

    def _indoor_source_reason(self, reading: IndoorTempReading, using: str, was_role: str) -> i18n.Msg:
        """Why the room's sensor changed, as a message (Issue #1230 R1c); ``was_role`` is a role code."""
        if reading.recal_entity is not None and using == reading.recal_entity:
            return i18n.Msg("status.indoor_source.reason_recal_started")  # Issue #1676
        if getattr(self, "_indoor_source_announced_recal", False):
            return i18n.Msg("status.indoor_source.reason_recal_settled")
        if reading.remote_context is not None:
            if self._indoor_source_left_sleep_failed:
                return i18n.Msg("status.indoor_source.reason_sleep_reporting_again")
            return i18n.Msg("status.indoor_source.reason_sleep_started")
        if was_role == "sleep_sensor":
            if reading.sleep_reason:
                return i18n.Msg(
                    "status.indoor_source.reason_sleep_unusable", why=_sleep_reason_word(reading.sleep_reason)
                )
            if _in_sleep_window(dt_util.now(), self.config) and not sleep_sensor_counts(
                True, self._promise_occupancy()
            ):
                return i18n.Msg("status.indoor_source.reason_away_thermostat_only")  # Issue #1826
            return i18n.Msg("status.indoor_source.reason_sleep_ended")
        if using == reading.companion_entity:
            if using in self._indoor_source_companions_seen:
                return i18n.Msg("status.indoor_source.reason_finer_again")
            return i18n.Msg("status.indoor_source.reason_finer_proven")
        if was_role == "finer_sensor":
            if self._companion_for_resolver() is None:
                return i18n.Msg("status.indoor_source.reason_setting_off")
            if reading.companion_reason == "inconsistent":
                return i18n.Msg("status.indoor_source.reason_inconsistent", n=COMPANION_CONSISTENCY_F)
            key = _COMPANION_REASON_KEYS.get(
                reading.companion_reason or "", "status.indoor_source.reason_finer_dropped"
            )
            return i18n.Msg(key)
        return i18n.Msg("status.indoor_source.reason_setting_changed")

    def _note_indoor_source(self, reading: IndoorTempReading) -> None:
        """Announce each real change of the sensor CA reads the room from, once (Issue #1230 R1c).

        The single owner of that INFO line and of the ``indoor_source_changed`` Activity entry (the resolver's own
        lines are DEBUG). Called only by ``_refresh_indoor_sensor_health`` (event loop). Per zone, one line per change
        of sensor - thermostat attribute, thermostat's finer sensor, dedicated sensor, sleep sensor - never per call.
        Silent while the startup coalesce is active; the first announcement after it is a "using" line, not a switch.
        A moment with no usable reading (``source_entity`` None) changes nothing here: the outage is announced by
        ``_note_indoor_sensor_state`` and the same sensor coming back is not a switch.
        """
        self._indoor_source_ensure_attrs()
        using = reading.source_entity
        if (
            self._indoor_source_announced_recal
            and reading.recal_entity is None
            and using == self._sources_announced.get("indoor")
        ):
            # Issue #1676: the fallback sensor kept supplying the room for another reason (the sleep window started):
            # the next switch away from it is not the thermostat settling.
            self._indoor_source_announced_recal = False
        if using is None or not self._source_changed("indoor", using):
            return
        previous = self._sources_announced.get("indoor")
        role = self._indoor_source_role(using, reading)
        role_text = i18n.render_en(i18n.Msg(_SOURCE_ROLE_KEYS[role]))  # the log and the stored payload are English

        def _fmt(value: float | None) -> str:
            return "no reading" if value is None else f"{value:.2f}".rstrip("0").rstrip(".") + "°F"

        to_value = reading.value
        to_name = self._indoor_friendly_name(using)
        to_text = f'"{to_name}" ({using}, {role_text}, {_fmt(to_value)})'
        if previous is None:
            self._indoor_source_announced_recal = reading.recal_entity is not None and using == reading.recal_entity
            self._record_indoor_source(using, role)
            self._announce_source("indoor", using, subject="room temperature", to_text=to_text)
            return
        was_role = self._indoor_source_announced_role or "thermostat"
        was_role_text = i18n.render_en(i18n.Msg(_SOURCE_ROLE_KEYS[was_role]))
        reason = self._indoor_source_reason(reading, using, was_role)
        from_value = self._indoor_snapshot_f().get(previous)
        from_name = self._indoor_friendly_name(previous)
        self._indoor_source_left_sleep_failed = was_role == "sleep_sensor" and bool(reading.sleep_reason)
        self._indoor_source_announced_recal = reading.recal_entity is not None and using == reading.recal_entity
        self._record_indoor_source(using, role)
        self._announce_source(
            "indoor",
            using,
            subject="room temperature",
            to_text=to_text,
            from_text=f'"{from_name}" ({previous}, {was_role_text}, {_fmt(from_value)})',
            reason=reason,
            event_type="indoor_source_changed",
            payload={
                "from_entity": previous,
                "from_name": from_name,
                "from_role": was_role_text,
                "from_role_key": _SOURCE_ROLE_KEYS[was_role],
                "from_value_f": from_value,
                "to_entity": using,
                "to_name": to_name,
                "to_role": role_text,
                "to_role_key": _SOURCE_ROLE_KEYS[role],
                "to_value_f": to_value,
            },
        )

    def _sources_announced_map(self) -> dict[str, str | None]:
        """The announced-source map, defaulted on coordinators built via ``object.__new__`` (tests)."""
        announced = getattr(self, "_sources_announced", None)
        if not isinstance(announced, dict):
            announced = {}
            self._sources_announced = announced
        return announced

    def _source_changed(self, key: str, using: str | None) -> bool:
        """Whether ``using`` is a REAL change of the source announced for ``key`` (Issue #1230 R1c, #1455).

        False while the startup coalesce is active (nothing is announced or recorded) and for a repeat of the
        announced source; True for the first source after startup and for every real change. ``None`` is a source
        here (humidity: "no source"); the temperature caller never passes it.
        """
        if getattr(self, "_startup_coalesce_active", True):
            return False
        announced = self._sources_announced_map()
        return key not in announced or announced[key] != using

    def _announce_source(
        self,
        key: str,
        using: str | None,
        *,
        subject: str,
        to_text: str,
        from_text: str | None = None,
        reason: i18n.Msg | str | None = None,
        event_type: str | None = None,
        payload: dict[str, Any] | None = None,
        using_note: i18n.Msg | str | None = None,
    ) -> None:
        """The one writer of a source announcement: one INFO line and, on a real change, one Activity event.

        Shared by the room temperature (``_note_indoor_source``, Issue #1230 R1c) and the three humidity roles
        (``_note_humidity_source``, Issue #1455). Call only after ``_source_changed(key, using)`` is True, and only on
        the event loop (the map has no lock; every caller runs there). The first announcement for ``key`` is
        ``Zone "<title>": <subject> using <to_text>`` (plus ``: <using_note>`` when given) with no event; each later
        one is ``Zone "<title>": <subject> now from <to_text> instead of <from_text>: <reason>`` plus the event
        ``event_type`` with ``zone``, ``payload`` and ``reason``.
        """
        announced = self._sources_announced_map()
        first = key not in announced
        announced[key] = using
        zone = self._indoor_zone_title()
        # Issue #1341: the log and the stored ``reason`` are the English record; a ``Msg`` reason also travels as
        # ``reason_key`` / ``reason_params`` so the Activity row can show it in the viewer's language.
        note_text = i18n.render_en(using_note) if isinstance(using_note, i18n.Msg) else using_note
        reason_text = i18n.render_en(reason) if isinstance(reason, i18n.Msg) else reason
        if first:
            if note_text:
                _LOGGER.info('Zone "%s": %s using %s: %s', zone, subject, to_text, note_text)
            else:
                _LOGGER.info('Zone "%s": %s using %s', zone, subject, to_text)
            return
        _LOGGER.info('Zone "%s": %s now from %s instead of %s: %s', zone, subject, to_text, from_text, reason_text)
        if event_type:
            event: dict[str, Any] = {"zone": zone, **(payload or {}), "reason": reason_text}
            if isinstance(reason, i18n.Msg):
                wire = reason.to_wire()
                event["reason_key"] = wire["key"]
                event["reason_params"] = wire["params"]
            self._emit_event(event_type, event)

    def _indoor_snapshot_f(self) -> dict[str, float | None]:
        """Every known indoor sensor's reading now, for the "instead of" value of a switch line (never raises).

        Same reads as ``ChartLive.indoor_sensors`` but over the candidates already held by the resolver's
        ``CompanionSensors``, so it neither refreshes the registry cache nor mutates any state.
        """
        try:
            return read_indoor_sensors_f(
                hass=self.hass,
                unit=self.config.get("temp_unit", "fahrenheit"),
                climate_entity=self.config.get("climate_entity"),
                indoor_temp_entity=self.config.get("indoor_temp_entity"),
                sleep_indoor_temp_entity=self.config.get("sleep_indoor_temp_entity"),
                companion_entities=tuple(getattr(getattr(self, "_companion", None), "entities", ())),
            )
        except Exception:  # noqa: BLE001 - log text must never fail the funnel
            return {}

    def _record_indoor_source(self, using: str, role: str) -> None:
        """Remember the announced sensor's role (and that a finer sensor has been in use); ``_announce_source``
        records the sensor itself."""
        self._indoor_source_announced_role = role
        if role == "finer_sensor":
            self._indoor_source_companions_seen.add(using)

    def _companion_ensure_tracking_attrs(self) -> None:
        """Default the funnel's companion attrs on coordinators built via ``object.__new__`` (tests)."""
        for name, default in (
            ("_indoor_companion_in_use", None),
            ("_indoor_companion_reason", None),
            ("_indoor_companion_ambiguous_logged", False),
        ):
            if not hasattr(self, name):
                setattr(self, name, default)

    def _note_indoor_sensor_state(
        self, role: str, reason: str | None, entity_id: str | None, value_f: float | None
    ) -> None:
        """Track one indoor sensor role's failure episode; announce transitions only (Issue #1033).

        The current reason is always tracked (drives the Settings text); nothing is announced
        while the startup coalesce is active. Called only by ``_refresh_indoor_sensor_health``.
        """
        # getattr defaults: tests build the coordinator via object.__new__ (bypassing __init__).
        setattr(self, f"_indoor_{role}_fallback_reason", reason)
        if getattr(self, "_startup_coalesce_active", True):
            return
        announced = getattr(self, f"_indoor_{role}_fallback_announced", None)
        since = getattr(self, f"_indoor_{role}_fallback_since", None)
        step = next_fallback_episode(reason, announced, since, dt_util.now())
        if step.kind == "none":
            return
        if step.kind in ("fallback", "changed"):
            using = "none" if role == "primary" else "primary_sensor"
            _log = _LOGGER.warning if role == "primary" else _LOGGER.info
            _log("Indoor sensor unavailable: role=%s reason=%s entity=%s using=%s", role, reason, entity_id, using)
            self._emit_event(
                "indoor_sensor_unavailable",
                {"role": role, "reason": reason, "entity": entity_id, "using": using, "value_f": None},
            )
        else:
            _LOGGER.info(
                "Indoor sensor recovered: role=%s entity=%s previous_reason=%s minutes_down=%s value_f=%s",
                role,
                entity_id,
                announced,
                step.minutes_down,
                f"{value_f:.1f}" if value_f is not None else "unknown",
            )
            self._emit_event(
                "indoor_sensor_recovered",
                {
                    "role": role,
                    "entity": entity_id,
                    "value_f": value_f,
                    "previous_reason": announced,
                    "minutes_down": step.minutes_down,
                },
            )
        setattr(self, f"_indoor_{role}_fallback_announced", step.announced)
        setattr(self, f"_indoor_{role}_fallback_since", step.since)

    def _get_indoor_temp(self) -> float | None:
        """Read indoor temperature based on configured source type.

        Thin wrapper over ``_get_indoor_temp_with_provenance()`` — unaffected callers
        keep working unchanged.
        """
        return self._get_indoor_temp_with_provenance().value

    async def _save_learning_state(self) -> None:
        """Persist the learning state off the event loop (for sync callbacks that cannot await)."""
        await self._executor_job(self.learning.save_state)

    def _primary_indoor_entity(self) -> str | None:
        """Entity id behind the always-primary indoor reading (sensor/input_number, else the climate entity)."""
        source = self.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK)
        if source in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            return self.config.get("indoor_temp_entity")
        # Issue #1230 R1b: the thermostat's finer companion sensor when it is the primary reading right now.
        return self._get_indoor_temp_with_provenance().companion_entity or self.config.get("climate_entity")

    def _companion_temp_sensors(self) -> tuple[str, ...]:
        """Temperature sensors on this zone's climate-entity device, cached (Issue #1230 R1 chart_log, R1b control).

        The entity registry is in memory, so a lookup is cheap, but rows are written from event handlers and a
        thermostat can fire many state changes a minute, so the answer is cached for
        ``COMPANION_SENSOR_REFRESH_SECONDS`` (monotonic). Setup and reload build a fresh coordinator, so they always
        resolve anew; the refresh picks up an entity the occupant enables, disables or renames without a reload and
        without owning a registry-event listener that would need teardown. Event loop only (registry access).
        """
        now = _monotonic()
        cached = getattr(self, "_companion_temp_sensors_cache", None)  # getattr: bare-object test coordinators
        if cached is not None and now - cached[1] < COMPANION_SENSOR_REFRESH_SECONDS:
            cached_found: tuple[str, ...] = cached[0]
            return cached_found
        found = discover_companion_temp_sensors(self.hass, self.config.get("climate_entity"))
        self._companion_temp_sensors_cache = (found, now)
        companion = getattr(self, "_companion", None)
        if companion is not None:
            companion.entities = found
            # An empty answer while HA is still starting may only mean the registry is not ready (Issue #1775).
            companion.discovered = bool(found) or bool(getattr(self.hass, "is_running", True))
        return found

    def _companion_sensors(self, entity_id: str, device_class: str, exclude_non_room: bool = True) -> tuple[str, ...]:
        """Sensors of ``device_class`` on ``entity_id``'s device, cached per key (Issue #1414; the R1 cache pattern).

        Same refresh rule as ``_companion_temp_sensors``: re-read the in-memory entity registry at most every
        ``COMPANION_SENSOR_REFRESH_SECONDS`` (monotonic) per (entity, device class, exclusion). Event loop only.
        """
        key = (entity_id, device_class, bool(exclude_non_room))
        cache = getattr(self, "_companion_sensors_cache", None)  # getattr: bare-object test coordinators
        if not isinstance(cache, dict):
            cache = {}
            self._companion_sensors_cache = cache
        now = _monotonic()
        cached = cache.get(key)
        if cached is not None and now - cached[1] < COMPANION_SENSOR_REFRESH_SECONDS:
            cached_found: tuple[str, ...] = cached[0]
            return cached_found
        found = discover_companion_sensors(self.hass, entity_id, device_class, exclude_non_room=exclude_non_room)
        cache[key] = (found, now)
        return found

    def _humidity_role_inputs(
        self, role: str, source_entity: str | None = None
    ) -> tuple[str | None, tuple[str | None, ...], str | None]:
        """``(chosen, source_entities, fallback_entity)`` the Issue #1414 resolver uses for ``role`` in this zone.

        One definition for the chart rows (``ChartLive.humidity``) and the chart's capabilities block (Issue #1459).
        ``source_entity`` is the row's comfort reading (``IndoorTempReading.source_entity``), searched for the day room
        between the climate entity and the dedicated indoor sensor; None leaves it out. Pure config read.
        """
        cfg = self.config
        if role == ROLE_INDOOR_SLEEP:
            return cfg.get(CONF_SLEEP_INDOOR_HUMIDITY_ENTITY), (cfg.get("sleep_indoor_temp_entity"),), None
        if role == ROLE_OUTDOOR:
            outdoor_sensor = (
                cfg.get("outdoor_temp_entity")
                if cfg.get("outdoor_temp_source", TEMP_SOURCE_WEATHER_SERVICE) != TEMP_SOURCE_WEATHER_SERVICE
                else None
            )
            return cfg.get(CONF_OUTDOOR_HUMIDITY_ENTITY), (outdoor_sensor,), cfg.get("weather_entity")
        climate = cfg.get("climate_entity")
        dedicated = (
            cfg.get("indoor_temp_entity")
            if cfg.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK)
            in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)
            else None
        )
        return cfg.get(CONF_INDOOR_HUMIDITY_ENTITY), (climate, source_entity, dedicated), climate

    # ------------------------------------------------------------------
    # Issue #1690 (#1507 H0): the decision dew point. Same resolver and inputs as the chart rows above
    # (``_humidity_role_inputs``), so the chart line and the decisions always read the same sensor; the chart keeps
    # the raw value, decisions get ``humidity_facts``' filtered dew point through ``engine_facts``.
    # ------------------------------------------------------------------

    def _cached_companions(self, entity_id: str, device_class: str, exclude_non_room: bool = True) -> tuple[str, ...]:
        """Cache-only device lookup (Issue #1690): never reads the entity registry, so it is safe on any thread.

        Warmed on the event loop by ``_companion_sensors`` (chart rows, the 5-minute dew-point sample); a lookup not
        warmed yet finds nothing, which makes the dew point unknown (today's behaviour) until the next sample.
        """
        cache = getattr(self, "_companion_sensors_cache", None)
        hit = cache.get((entity_id, device_class, bool(exclude_non_room))) if isinstance(cache, dict) else None
        return tuple(hit[0]) if hit else ()

    def _read_dew_point(self, signal: str, now: datetime) -> DewPoint:
        """This zone's current dew point for ``signal`` (indoor / outdoor) from one reading. Pure read; never raises.

        Occupant view: the moisture of the room Climate Advisor is reading (the bedroom in the sleep window, falling
        back to the day room: dew point is house-wide), and of the air outside (outdoor sensor, else the weather
        service). While the thermostat recalibrates after a heating shutdown (Issue #1676) its own temperature is
        false, so a dew point paired with it is unknown. Indoor readings go stale after
        ``HUMIDITY_INDOOR_FRESHNESS_MINUTES``, outdoor ones after ``OUTDOOR_SENSOR_STALE_HOURS``.
        """
        try:
            cfg = self.config
            unit = cfg.get("temp_unit", "fahrenheit")
            watch = self._reconnect_watch_for()
            false_entities = tuple(self.chart.recal_false() or ())
            # The occupant's configured source per entity, for the one stale exemption (input_number helpers).
            configured_sources = {
                str(cfg.get(entity_key)): str(cfg.get(source_key))
                for entity_key, source_key in (
                    ("indoor_temp_entity", "indoor_temp_source"),
                    ("outdoor_temp_entity", "outdoor_temp_source"),
                )
                if cfg.get(entity_key) and cfg.get(source_key)
            }

            def _read(role: str, source_entity: str | None, stale_hours: float) -> DewPoint:
                chosen, sources, fallback = self._humidity_role_inputs(role, source_entity)
                exclude = role != ROLE_OUTDOOR
                return read_dew_point(
                    self.hass,
                    role,
                    chosen=chosen,
                    source_entities=sources,
                    fallback_entity=fallback,
                    discover=lambda eid, excl: self._cached_companions(eid, "humidity", excl),
                    discover_temp=lambda eid: self._cached_companions(eid, "temperature", exclude),
                    unit=unit,
                    stale_hours=stale_hours,
                    now=now,
                    false_entities=false_entities,
                    reconnect=watch,
                    configured_sources=configured_sources,
                )

            if signal == SIGNAL_OUTDOOR:
                return _read(ROLE_OUTDOOR, None, OUTDOOR_SENSOR_STALE_HOURS)
            indoor_hours = HUMIDITY_INDOOR_FRESHNESS_MINUTES / 60.0
            source = getattr(self._get_indoor_temp_with_provenance(), "source_entity", None)
            role = indoor_role_for(source, cfg.get("sleep_indoor_temp_entity"))
            reading = _read(role, source, indoor_hours)
            if role == ROLE_INDOOR_SLEEP and not reading.known:
                reading = _read(ROLE_INDOOR_DAY, None, indoor_hours)
            return reading
        except Exception:  # noqa: BLE001 - a decision input never raises; unknown = today's behaviour
            _LOGGER.debug("dew point: could not read %s", signal, exc_info=True)
            return DewPoint(None, reason="not_configured")

    def _dew_point_fact(self, signal: str, now: datetime) -> DewPoint:
        """The decision dew point for ``signal``: the 15-minute median of the same source with the current reading,
        and the humidity source it came from (Issue #1690). Pure read."""
        history = self.__dict__.get("_dew_point_history")
        return decision_dew_point(
            self._read_dew_point(signal, now), history if isinstance(history, DewPointHistory) else None, signal, now
        )

    def _sample_humidity_facts(self, now: datetime) -> None:
        """The 5-minute dew-point sample (Issue #1690): event loop only, the one writer of the dew-point state.

        Warms the device lookups the pure readers use, notes sensors coming back from unavailable (the
        ``paired_glitch`` "first reading after unavailable" rule for entities without a listener), stores one sample
        per signal (a lasting unknown forgets the old samples, a momentary glitch keeps them) and steps the humid
        latches (``humidity_facts.step_humid_latches``: ``LATCH_SPECS`` -- the H1 wetter latch and the H2 HVAC-fan
        restrict latch, Issue #1693 -- plus the H1 ceiling from the options, Issue #1691). Logs at DEBUG only:
        nothing is decided here.
        """
        watch = self._reconnect_watch_for()
        history = self.__dict__.get("_dew_point_history")
        if not isinstance(history, DewPointHistory):
            history = DewPointHistory(timedelta(minutes=HUMIDITY_MEDIAN_WINDOW_MINUTES))
            self._dew_point_history = history
        for role in (ROLE_INDOOR_DAY, ROLE_INDOOR_SLEEP, ROLE_OUTDOOR):
            chosen, sources, fallback = self._humidity_role_inputs(role)
            exclude = role != ROLE_OUTDOOR
            watched: list[str] = [e for e in (chosen, fallback) if isinstance(e, str) and e]
            for eid in sources:
                if isinstance(eid, str) and eid:
                    watched.append(eid)
                    watched.extend(self._companion_sensors(eid, "humidity", exclude))
            if isinstance(chosen, str) and chosen:
                watched.extend(self._companion_sensors(chosen, "temperature", exclude))
            for eid in dict.fromkeys(watched):
                watch.observe(eid, self.hass.states.get(eid))
        if getattr(self, "_hvac_session_mode", None) == "cool":
            # Issue #1695: credit the cooling minutes since the last flush under the humid-overcool verdict they ran
            # with, before this sample enters the window and the latch moves (the humid-cooling minutes the "Turn on
            # Humid Overcool" suggestion reads).
            self._flush_runtime_for_mode("cool")
        dew_points: dict[str, float | None] = {}
        for signal in (SIGNAL_INDOOR, SIGNAL_OUTDOOR):
            reading = self._read_dew_point(signal, now)
            if reading.known and reading.dp_f is not None:
                history.add(signal, now, reading.dp_f, reading.humidity_source)
            elif reading.reason != "glitch":
                history.clear(signal)
            dew_points[signal] = decision_dew_point(reading, history, signal, now).dp_f
            if signal == SIGNAL_OUTDOOR:
                self._note_outdoor_dew_point_source(reading)
            _LOGGER.debug(
                "Dew point sample: signal=%s dp_f=%s reason=%s humidity=%s temperature=%s",
                signal,
                fmt_dp_log(reading.dp_f),
                reading.reason,
                reading.humidity_source,
                reading.temp_source,
            )
        self._humid_latch_state = step_humid_latches(
            dew_points,
            self.__dict__.get("_humid_latch_state") or {},
            ceiling_f=humid_air_ceiling_from_config(getattr(self, "config", None)),
        )
        # Issue #1691 (review B1): the humid spell ends on this tick when no H1 latch is on, so the next refused fan
        # start writes its Activity row again (the one reset site; it runs whether or not any start decision ran).
        if not any(self._humid_latch_state.get(n) for n in (HUMID_AIR_CEILING_LATCH, HUMID_AIR_WETTER_LATCH)):
            engine = getattr(self, "automation_engine", None)
            note = getattr(engine, "note_humid_spell_over", None)
            if callable(note):
                note()

    def _note_outdoor_dew_point_source(self, reading: DewPoint) -> None:
        """Announce, once per change, that the outdoor dew point comes from the weather service because the outdoor
        humidity sensor has no usable temperature, and when it is back on the sensor (Issue #1709).

        Occupant view: with a humidity-only outdoor sensor the humid-night guard (fan starts, window advice) reads the
        weather service's dew point; the log says so instead of the guard quietly using another source. Same
        mechanism as the humidity sources (``_source_changed`` / ``_announce_source``): one INFO line per real
        change, nothing for a repeat or during the startup coalesce. Installs that never fall back log nothing. Values
        at native resolution. Event loop only (the 5-minute sample). Never raises.
        """
        try:
            if not reading.known:
                return
            key = "dew_point:outdoor"
            fell_back = reading.fallback_from is not None
            using = reading.temp_source if fell_back else reading.humidity_source
            if not fell_back and key not in self._sources_announced_map():
                return
            if not self._source_changed(key, using):
                return
            if fell_back:
                to_text = f"weather service {reading.temp_source} (dew_point_f={fmt_dp_log(reading.dp_f)})"
                why = (
                    f"outdoor humidity sensor {reading.fallback_from} has no usable temperature "
                    f"({reading.fallback_reason})"
                )
            else:
                to_text = (
                    f"{reading.humidity_source} with {reading.temp_source} (dew_point_f={fmt_dp_log(reading.dp_f)})"
                )
                why = "the outdoor humidity sensor's temperature is usable again"
            previous = self._sources_announced_map().get(key)
            self._announce_source(
                key,
                using,
                subject="outdoor dew point",
                to_text=to_text,
                from_text=str(previous),
                reason=why,
                using_note=why,
            )
        except Exception:  # noqa: BLE001 - log text must never fail the sample
            _LOGGER.debug("dew point: could not announce the outdoor dew-point source", exc_info=True)

    def _humidity_source_kind(self, role: str, source: str | None, chosen: str | None) -> str | None:
        """Code of the kind of a humidity source (Issue #1455): ``chosen``, ``weather_service``, ``thermostat`` or
        ``device_sensor``; None for "no source"."""
        if source is None:
            return None
        if chosen and source == chosen:
            return "chosen"
        if "#" in source:
            return "weather_service" if role == ROLE_OUTDOOR else "thermostat"
        return "device_sensor"

    def _humidity_source_reason(self, role: str, source: str | None, chosen: str | None) -> i18n.Msg:
        """Why this humidity source is the one in use, as a message (Issue #1455)."""
        if chosen and source == chosen:
            return i18n.Msg("status.humidity_source.reason_back_to_chosen")
        if chosen:
            return i18n.Msg("status.humidity_source.reason_chosen_unavailable")
        if source is None:
            if role == ROLE_OUTDOOR:
                return i18n.Msg("status.humidity_source.reason_no_outdoor")
            return i18n.Msg("status.humidity_source.reason_no_device_sensor")
        if "#" in source:
            if role == ROLE_OUTDOOR:
                return i18n.Msg("status.humidity_source.reason_weather_service")
            return i18n.Msg("status.humidity_source.reason_no_device_sensor")
        return i18n.Msg("status.humidity_source.reason_device_sensor")

    def _note_humidity_source(self, role: str, source: str | None, value: float | None, chosen: str | None) -> None:
        """Announce each real change of the humidity source a chart role reads, once (Issue #1455).

        Occupant view: when the bedroom's humidity sensor dies, or the outdoor line drops to the weather service's
        area-wide humidity, the log and the Activity log say so instead of the chart line quietly changing meaning.
        Same mechanism as the room temperature (``_source_changed`` / ``_announce_source``, Issue #1230 R1c): one
        INFO line and one ``humidity_source_changed`` event per real change per role per zone, nothing for a repeat,
        nothing while the startup coalesce is active, and the first source after it is a "using" line only. "No
        source" (``None``) is a source here, so a dead bedroom sensor with no fallback is announced too. Called from
        ``ChartLive.humidity``, whose every caller (the five chart-row sites) runs on the event loop. Chart only:
        no Repairs card. Never raises.
        """
        try:
            key = f"humidity:{role}"
            if not self._source_changed(key, source):
                return
            subject_msg = (
                i18n.Msg(_HUMIDITY_ROLE_SUBJECT[role])
                if role in _HUMIDITY_ROLE_SUBJECT
                else i18n.Msg("status.humidity_subject.other", role=role)
            )
            subject = i18n.render_en(subject_msg)
            reason = self._humidity_source_reason(role, source, chosen)
            to_name = self._humidity_source_name(source)
            to_kind_code = self._humidity_source_kind(role, source, chosen)
            to_kind = i18n.render_en(i18n.Msg(_HUMIDITY_KIND_KEYS[to_kind_code])) if to_kind_code else None
            to_text = self._humidity_source_text(source, to_name, to_kind, value)
            announced = self._sources_announced_map()
            if key not in announced:
                note = None if chosen and source == chosen else reason
                self._announce_source(key, source, subject=subject, to_text=to_text, using_note=note)
                return
            previous = announced[key]
            from_value = read_humidity_source(self.hass, previous)
            from_name = self._humidity_source_name(previous)
            from_kind_code = self._humidity_source_kind(role, previous, chosen)
            from_kind = i18n.render_en(i18n.Msg(_HUMIDITY_KIND_KEYS[from_kind_code])) if from_kind_code else None
            self._announce_source(
                key,
                source,
                subject=subject,
                to_text=to_text,
                from_text=self._humidity_source_text(previous, from_name, from_kind, from_value),
                reason=reason,
                event_type="humidity_source_changed",
                payload={
                    "role": role,
                    "subject": subject,
                    "subject_key": subject_msg.key,
                    "from_entity": previous,
                    "from_name": from_name,
                    "from_kind": from_kind,
                    "from_kind_key": _HUMIDITY_KIND_KEYS[from_kind_code] if from_kind_code else None,
                    "from_rh": from_value,
                    "to_entity": source,
                    "to_name": to_name,
                    "to_kind": to_kind,
                    "to_kind_key": _HUMIDITY_KIND_KEYS[to_kind_code] if to_kind_code else None,
                    "to_rh": value,
                },
            )
        except Exception:  # noqa: BLE001 - log text must never fail a chart row
            _LOGGER.debug("chart_log: could not announce the humidity source", exc_info=True)

    def _humidity_source_name(self, source: str | None) -> str | None:
        """Friendly name of a humidity source's entity (``climate.x#current_humidity`` names ``climate.x``)."""
        if source is None:
            return None
        return self._indoor_friendly_name(source.split("#", 1)[0])

    @staticmethod
    def _humidity_source_text(source: str | None, name: str | None, kind: str | None, value: float | None) -> str:
        """``"<name>" (<source>, <kind>, <value>%)``, or ``no humidity source``; the value at native resolution."""
        if source is None:
            return "no humidity source"
        shown = "no reading" if value is None else f"{value:g}%"
        return f'"{name}" ({source}, {kind}, {shown})'

    def _companion_for_resolver(self) -> CompanionSensors | None:
        """The companion holder for the indoor resolver, or None when the occupant set it Off (Issue #1230 R1b)."""
        if (
            self.config.get(CONF_THERMOSTAT_COMPANION_SENSOR, DEFAULT_THERMOSTAT_COMPANION_SENSOR)
            == COMPANION_SENSOR_OFF
        ):
            return None
        return getattr(self, "_companion", None)

    # ---- Issue #1914: mechanical ventilation (ERV / HRV) as an input; Climate Advisor never commands it ----

    def _ventilation_fractions(self, now: datetime | None = None) -> tuple[float, float]:
        """``(heat_recovery, outdoor_air)``, each 0..1, from the zone's ventilation entities as they read now.

        The one reading the chart columns, the learning, the forecast and the outdoor-air recommendation share
        (``ventilation.ventilation_fractions``: recovery = ventilator on and outdoor-air mode not on; outdoor air =
        outdoor-air entity on; both scaled by the level entity / 100 when readable; unknown or unavailable = 0).
        ``now`` is accepted so callers can pass the cycle's time; the entities' current states are read. Never raises.
        """
        del now
        hass = getattr(self, "hass", None)
        states = getattr(hass, "states", None)
        if states is None:
            return 0.0, 0.0
        return vent_input.ventilation_fractions(states.get, getattr(self, "config", None))

    def planned_ventilation_hours(self, now: datetime | None = None) -> list[tuple[datetime, datetime]]:
        """The periods the forecast expects outdoor-air (bypass) ventilation in: a sorted list of ``(start, end)``.

        The single injection point for the outdoor-air plan: the recommendation's own periods
        (``_recommended_ventilation_hours()``, when the zone has one), plus the hour now while outdoor-air mode is on
        (the live state carries on for the current hour). Climate Advisor never commands the ventilator, so nothing
        else is assumed.
        """
        local_now = dt_util.as_local(now or dt_util.now())
        spans: list[tuple[datetime, datetime]] = []
        recommended = getattr(self, "_recommended_ventilation_hours", None)
        if callable(recommended):
            try:
                spans.extend(
                    (a, b)
                    for a, b in (recommended() or [])
                    if isinstance(a, datetime) and isinstance(b, datetime) and b > a
                )
            except Exception:  # noqa: BLE001 - the forecast falls back to the live state
                _LOGGER.debug("ventilation: recommended periods read failed", exc_info=True)
        if self._ventilation_fractions(local_now)[1] > 0.0:
            start = vent_input.hour_start(local_now)
            spans.append((start, start + timedelta(hours=1)))
        return sorted(spans)

    def _usual_recovery_hours(self, now: datetime) -> frozenset[int]:
        """The heat-recovery usual daily pattern (``ventilation.usual_recovery_hours``), recomputed once an hour."""
        key = vent_input.hour_start(now)
        cached = getattr(self, "_vent_pattern_cache", None)
        if isinstance(cached, tuple) and cached[0] == key:
            return cast(frozenset, cached[1])
        rows = list(getattr(self.chart.log, "_entries", None) or [])
        try:
            hours = vent_input.usual_recovery_hours(rows, now)
        except Exception:  # noqa: BLE001 - a bad row never breaks the forecast
            _LOGGER.debug("ventilation: usual pattern read failed", exc_info=True)
            hours = frozenset()
        self._vent_pattern_cache = (key, hours)
        return hours

    def _ventilation_forecast(self, now: datetime | None = None) -> vent_input.VentilationForecast | None:
        """What the v3 forecast assumes about the ventilator (None when no ventilation entity is set).

        Heat recovery: the usual daily pattern of the last 14 days; the hour now follows the live state. Outdoor air:
        ``planned_ventilation_hours``. Built on the event loop (it reads states), read in the executor (immutable).
        """
        if not vent_input.ventilation_configured(getattr(self, "config", None)):
            return None
        local_now = dt_util.as_local(now or dt_util.now())
        try:
            recovery, outdoor_air = self._ventilation_fractions(local_now)
            return vent_input.VentilationForecast(
                recovery_hours=self._usual_recovery_hours(local_now),
                outdoor_air_hours=vent_input.span_hours(self.planned_ventilation_hours(local_now)),
                current_hour=vent_input.hour_start(local_now),
                live_recovery=recovery,
                live_outdoor_air=outdoor_air,
            )
        except Exception:  # noqa: BLE001 - the forecast falls back to the closed-house rate
            _LOGGER.debug("ventilation: forecast plan failed", exc_info=True)
            return None

    def _ventilation_forecast_shares(
        self, hours: Iterable[datetime], now: datetime | None = None
    ) -> list[tuple[datetime, float, float]]:
        """Expected ventilator shares per forecast hour (Issue #1914): ``[(local hour start, recovery, outdoor air)]``.

        One entry per given hour, each share 0..1, from the same plan the v3 forecast uses
        (``_ventilation_forecast``: the usual recovery pattern, ``planned_ventilation_hours`` and the live state for
        the hour now). All zeros when no ventilation entity is set. Hour starts are timezone-aware local times.
        """
        plan = self._ventilation_forecast(now)
        out: list[tuple[datetime, float, float]] = []
        for h in hours:
            start = vent_input.hour_start(dt_util.as_local(h))
            recovery, outdoor_air = plan.shares_at(start) if plan is not None else (0.0, 0.0)
            out.append((start, recovery, outdoor_air))
        return out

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
                reading_f=main._get_indoor_temp_with_provenance().primary_value,
                path=main.control_predicted_indoor(),
                rows=self.chart.history.raw_entries(),
                band=main._target_band_schedule,
                can=main.families_now(),
            )
        except Exception:  # noqa: BLE001 - the forecast then leaves the main zone out
            _LOGGER.debug("linked zone forecast failed", exc_info=True)
            return None

    def _zone_log_id(self) -> str:
        """Zone identifier for log lines: the config entry id, else the climate entity (Issue #1233)."""
        return self.zone_label or self.config.get("climate_entity") or "unknown"

    def _get_indoor_temp_with_provenance(self) -> IndoorTempReading:
        """Comfort-facing indoor temp + provenance + always-primary value (Issue #895).

        Delegates to the shared ``indoor_temp.resolve_indoor_temp_with_provenance()``
        helper (Issue #796, Step 10; extended Issue #895) so the coordinator and
        ``AutomationEngine`` cannot drift out of sync on source resolution or the
        plausibility guard again. Reads ``self.config``/``self.hass`` fresh on every
        call — no caching. This is the single call every provenance-needing consumer
        uses (status field, thermal-learning's always-primary sampling) — never
        re-derive "was the sleep sensor used" separately from this result.
        """
        # Issue #1826: ONE builder of the resolver's arguments, shared with the engine, so the two cannot disagree on
        # whether the bedroom sensor counts (it does not on away/vacation nights).
        return resolve_indoor_temp_with_provenance(
            **indoor_resolver_kwargs(
                hass=self.hass,
                config=self.config,
                climate_entity=self.config["climate_entity"],
                unit=self.config.get("temp_unit", "fahrenheit"),
                in_sleep_window=_in_sleep_window(dt_util.now(), self.config),
                occupancy_mode=self._promise_occupancy(),
                companion=getattr(self, "_companion", None),
                recal=self._recal_for_resolver(),
            )
        )

    def performance_debug(self) -> dict[str, Any]:
        """Issue #1730: the self-measurement for the Debug card. English labels; ``{}`` when unavailable."""
        try:
            perf = getattr(self, "_perf", None)
            out: dict[str, Any] = dict(perf.snapshot()) if perf is not None else {}
            out["timeline_build"] = self.timeline.cpu.as_dict()
            return out
        except Exception:  # noqa: BLE001 - a debug field must never break the debug payload
            _LOGGER.debug("performance_debug failed", exc_info=True)
            return {}

    def _observe_only_thermostat(self) -> tuple[str, float | None] | None:
        """Observe-only (automation off): the thermostat's live ``(mode, setpoint_f)`` for the display forecasts
        (Issue #1775), or None while automation is on (the plan applies). Setpoint is None unless heat or cool.
        A READ; display only."""
        if getattr(self, "_automation_enabled", True):
            return None
        entity = self._control_climate_entity()
        climate = self.hass.states.get(entity)
        if climate is None:
            return None
        return str(climate.state), self._setpoint_of(entity)  # mode and setpoint of one thermostat (the lead)

    def _card_live(self) -> CardLive | None:
        """The live readings the Next Action card applies on top of the plan (None when they cannot be read).

        One builder for the plan list's veto and the Windows recommended sensor, so they read the same moment."""
        c = self._current_classification
        if c is None:
            return None
        indoor = self._get_indoor_temp()
        outdoor = self._last_outdoor_temp
        ae = self.automation_engine
        armed = decide_sync(self, ae._resolved_comfort_band, c) if ae is not None else None
        if armed is None:
            armed = resolve_active_band(c, self.config, occupancy_mode=self._occupancy_mode, now=dt_util.now())
        humid = self._humid_blocks()
        return CardLive(
            unit=self.config.get("temp_unit", "fahrenheit"),
            indoor=indoor,
            outdoor=outdoor,
            windows_open=bool(self._any_sensor_open()),
            direction_ok=bool(self._outdoor_direction_ok(outdoor, indoor, armed.floor, armed.ceiling, humid=humid)),
            heat_side_veto=outdoor is not None and indoor is not None and outdoor < indoor,
            armed_heat=armed.floor,
            armed_cool=armed.ceiling,
            humid_dp_f=humid.outdoor_dp_f if humid is not None else None,
            outdoor_air_blocked=self._outdoor_air_blocked(),  # Issue #1867
        )

    def windows_recommendation(self) -> WindowsRecommendation | None:
        """The Windows recommended sensor's answer (Issue #1749), or None while there is no plan (unavailable).

        Read-only, from the one plan every surface reads (``TimelineLive.shown``, the latched timeline) and the live
        readings the Next Action card uses (``_card_live``): ``timeline_surfaces.windows_recommendation``. Never raises.
        """
        tl = self.timeline.shown(live=False)
        if tl is None:
            return None
        try:
            live = self._card_live()
            return None if live is None else plan_windows_recommendation(tl, dt_util.now(), live)
        except Exception:  # noqa: BLE001 - a sensor reads as unavailable rather than fail the state write
            _LOGGER.debug("windows recommendation unavailable", exc_info=True)
            return None

    def async_add_windows_recommendation_listener(self, refresh: Callable[[], None]) -> Callable[[], None]:
        """Register an entity's refresh for the Windows recommended answer (Issue #1749); returns its remover. The
        other between-cycle signals ride the same list (Outdoor-air ventilation, #1914; Whole-house fan, #1940).

        The entity decides whether the answer changed against what it last wrote, so the coordinator keeps no copy
        of it that a second writer (the entity's own timer) could leave stale."""
        listeners = self._windows_reco_listeners
        listeners.append(refresh)

        def _remove() -> None:
            if refresh in listeners:
                listeners.remove(refresh)

        return _remove

    def _push_windows_recommendation(self) -> None:
        """Ask the Windows recommended entities to re-read the answer between cycles (Issue #1749).

        The cycle's own listener update covers its result; this covers a plan that changed, a live reading that moved
        or a period that began or ended in between (the 5-minute tick, the occupancy and briefing planning steps).
        Each entity writes only when its answer changed. Never raises."""
        for refresh in list(getattr(self, "_windows_reco_listeners", ())):
            try:
                refresh()
            except Exception:  # noqa: BLE001 - a display refresh must never break the tick
                _LOGGER.debug("windows recommendation refresh failed", exc_info=True)

    # ------------------------------------------------------------------
    # Issue #1914 (part C): outdoor-air ventilation recommended
    # ------------------------------------------------------------------

    def _outdoor_air_ventilation_running(self) -> bool:
        """Whether the zone's outdoor-air ventilation entity (bypass / fresh-air mode) reads on now. Only ``on`` counts;
        unset, off, unavailable or a missing entity read as not running. Never raises."""
        entity = outdoor_air_ventilation_entity(self.config)
        if entity is None:
            return False
        try:
            state = self.hass.states.get(entity)
        except Exception:  # noqa: BLE001 - a state read never breaks the plan; unreadable = not running
            return False
        return getattr(state, "state", None) == "on"

    def _timeline_ventilation_plan(self, snap: TimelineSnapshot) -> None:
        """Re-plan outdoor-air ventilation from the timeline's snapshot (Issue #1914). Only in a zone with the
        outdoor-air ventilation setting; in memory only (nothing stored). A failure keeps the last plan.
        Never raises."""
        try:
            if outdoor_air_ventilation_entity(getattr(self, "config", None) or {}) is None:
                self._ventilation_plan = None
                return
            plan = evaluate_ventilation(snap, running=self._outdoor_air_ventilation_running())
        except Exception:  # noqa: BLE001 - the signal must never affect the plan or the cycle
            _LOGGER.debug("outdoor-air ventilation plan failed", exc_info=True)
            return
        prev: VentilationPlan | None = getattr(self, "_ventilation_plan", None)
        self._ventilation_plan = plan
        changed = prev is None or (prev.ready, prev.spans()) != (plan.ready, plan.spans())
        if changed:
            _LOGGER.info(
                "Outdoor-air ventilation plan %s: grade=%s running=%s periods=%s",
                "updated" if plan.ready else "learning (bypass rate not learned yet)",
                plan.grade,
                plan.running,
                ", ".join(
                    f"{p.start:%H:%M}-{p.end:%H:%M} heat_saved={p.heat_saved_min:.0f}min "
                    f"cool_saved={p.cool_saved_min:.0f}min"
                    for p in plan.periods
                )
                or "none",
            )

    def _current_ventilation_plan(self) -> VentilationPlan | None:
        """The last outdoor-air ventilation plan, or None (no setting, no plan yet, or older than 3 hours)."""
        plan: VentilationPlan | None = getattr(self, "_ventilation_plan", None)
        if plan is None or outdoor_air_ventilation_entity(self.config) is None:
            return None
        if seconds_since(plan.generated_at, now=dt_util.now()) > 3 * 3600:
            return None  # the planning steps stopped (no forecast, no classification): say nothing rather than guess
        return plan

    def ventilation_recommendation(self) -> VentilationRecommendation | None:
        """The Outdoor-air ventilation recommended sensor's answer (Issue #1914), or None while there is no plan
        (unavailable). The plan's periods with the live vetoes the Windows recommended sensor applies (``_card_live``).
        Never raises."""
        plan = self._current_ventilation_plan()
        if plan is None:
            return None
        try:
            return ventilation_recommendation(plan, dt_util.now(), self._card_live())
        except Exception:  # noqa: BLE001 - a sensor reads as unavailable rather than fail the state write
            _LOGGER.debug("ventilation recommendation unavailable", exc_info=True)
            return None

    def _recommended_ventilation_hours(self) -> list[tuple[datetime, datetime]]:
        """The (start, end) periods the plan recommends outdoor-air ventilation in (Issue #1914), sorted; empty without
        the setting, a plan or a learned bypass rate. The forecast's hook (``planned_ventilation_hours``) reads it."""
        plan = self._current_ventilation_plan()
        return plan.spans() if plan is not None and plan.ready else []

    def room_balance_inputs(self) -> dict[str, Any]:
        """Everything the Rooms panel's endpoint needs from this zone, read on the event loop (Issue #1353, PR 5).

        The endpoint builds its payload in the executor from these (``room_balance.build_room_balance`` keywords, the
        chart log's window readers and the clock), so no coordinator attribute is read off the loop. Read-only: nothing
        here changes zone state, and nothing here (or in the panel) moves a register or damper.
        """
        tracker = self.room_tracker
        zone_rooms = stored_rooms(self.config)
        fire = fire_room(zone_rooms, self.config.get(CONF_FIREPLACE_ROOM_SENSOR))
        live: dict[str, LiveRoom] = {}
        for room in zone_rooms:
            reading = tracker.reading(str(room["id"])) if tracker is not None else None
            if reading is not None:
                live[str(room["id"])] = LiveRoom(
                    state=reading.state,
                    temp_f=reading.temp_f,
                    target_low_f=reading.own_low_f,
                    target_high_f=reading.own_high_f,
                    in_use=reading.in_use,
                    minutes_outside_target=reading.minutes_outside,
                )
        return {
            "rooms": zone_rooms,
            "main_entity": main_indoor_entity(self.config),
            "live": live,
            "unit": self.config.get("temp_unit", "fahrenheit"),
            "zone_hvac_action": self.chart.hvac_action() or None,
            "now": dt_util.now(),
            # Issue #1920: the fireplace room (its samples while the fire burned are not counted in its advice)
            "fire_room_id": str(fire["id"]) if fire is not None else None,
            "window_fn": self.chart.history.rows_between,
            "raw_fn": self.chart.history.raw_entries,
        }

    def briefing_short_en(self) -> str:
        """Today's short daily briefing in English ("" before the first one): the assistant's ``describe_zone``
        (Issue #1943). Read-only; ``_last_briefing_short`` is the English string (``_briefing_display``)."""
        return str(getattr(self, "_last_briefing_short", "") or "")

    def outdoor_air_blocks(self) -> list[str]:
        """What keeps outdoor air (windows, the whole-house fan, outdoor-air ventilation) out now (Issue #1943):
        ``humid_air`` (the Humid-Air Guard, #1691/#1692) and ``outdoor_air`` (the "Outdoor air not suitable" entity,
        #1867), in that order; [] when nothing does. The same reads every advice surface uses. Never raises."""
        out: list[str] = []
        if self._humid_blocks() is not None:
            out.append("humid_air")
        if self._outdoor_air_blocked():
            out.append("outdoor_air")
        return out

    def _tomorrow_window_plan(self) -> tuple[bool, Any, Any] | None:
        """Tomorrow's planned window period ``(recommended, open, close)`` for the prediction engines' inputs (Issue
        #1391: ``plan_days[1]``'s source, ``_tomorrow_classification_plan``), or None when unknown (windows closed)."""
        try:
            tm = self._tomorrow_classification_plan()
            if tm is None:
                return None
            return (
                bool(tm["windows_recommended"]),
                _parse_time(tm["window_open_time"]) if tm["window_open_time"] else None,
                _parse_time(tm["window_close_time"]) if tm["window_close_time"] else None,
            )
        except Exception:  # noqa: BLE001 - optional context: tomorrow stays windows-closed
            return None

    def _later_day_plans(self, now: datetime) -> list[dict[str, Any] | None]:
        """The plan of each day after tomorrow, in order, up to today + ``PLAN_DAYS_AHEAD`` (Issue #1483).

        Occupant view: a warm spell on Thursday shows Thursday's own window period, in v4's week-long line and in the
        plan's outlook, not a week of closed windows. Each day is classified from its own daily forecast high and low
        exactly the way tomorrow's is (``_tomorrow_classification_plan``: that day's high/low in the "today" position,
        trend stable, no hysteresis seed). A day the daily forecast does not cover, or that has no high or no low, is
        ``None`` (no plan: windows closed). Each plan has the keys of a timeline ``plan_days`` entry. No decision reads
        it: v4's display line and the plan's outlook only.
        """
        out: list[dict[str, Any] | None] = []
        try:
            unit = self.config.get("temp_unit", "fahrenheit")
            by_date: dict[date, dict] = {}
            for given in self.weather.daily or []:
                d = _daily_entry_date(given)
                if d is not None:
                    by_date.setdefault(d, given)
            today = now.date()
            prev_low: float | None = None
            prev = by_date.get(today + timedelta(days=1))
            if prev is not None:
                raw = _first_non_none(prev.get("templow"), prev.get("tempLow"))
                prev_low = to_fahrenheit(raw, unit) if raw is not None else None
            for k in range(2, PLAN_DAYS_AHEAD + 1):
                day = today + timedelta(days=k)
                entry = by_date.get(day)
                hi_raw = _first_non_none(entry.get("temperature"), entry.get("tempHigh")) if entry else None
                lo_raw = _first_non_none(entry.get("templow"), entry.get("tempLow")) if entry else None
                if hi_raw is None or lo_raw is None:
                    out.append(None)
                    prev_low = None
                    continue
                hi, lo = to_fahrenheit(hi_raw, unit), to_fahrenheit(lo_raw, unit)
                day_class = classify_day(
                    ForecastSnapshot(
                        today_high=hi,
                        today_low=lo,
                        tomorrow_high=hi,
                        tomorrow_low=lo,
                        current_outdoor_temp=prev_low if prev_low is not None else lo,
                    ),
                    **self._classify_kwargs(seed_hysteresis=False),
                )
                out.append(
                    {
                        "date": day,
                        "day_type": day_class.day_type,
                        "hvac_mode": day_class.hvac_mode,
                        "trend_direction": day_class.trend_direction,
                        "windows_recommended": bool(day_class.windows_recommended),
                        "window_open_time": day_class.window_open_time,
                        "window_close_time": day_class.window_close_time,
                        "pre_condition": bool(day_class.pre_condition),
                        "expected_high": hi,
                        "expected_low": lo,
                    }
                )
                prev_low = lo
        except Exception:  # noqa: BLE001 - optional context: the later days have no plan (windows closed)
            _LOGGER.debug("later-day plans failed", exc_info=True)
            return []
        return out

    async def _record_v3_archive(self, now: datetime) -> None:
        """Archive v3's curve 1/4/12/24 h ahead (Issue #1492), first write wins; save at most hourly. Never raises.

        Occupant view: the scorecard on the Prediction accuracy page compares v4 against v3 at each look-ahead; before
        this only the 4 h value was kept, so v3's 1, 12 and 24 h cells could never fill in. Record-only: no decision
        reads this archive. Nothing is written while v3's curve is not built (v3 neither primary nor shadow).
        """
        archive = getattr(self, "_v3_archive", None)
        if archive is None or not self._last_predicted_indoor:
            return
        try:
            curve: list[tuple[datetime, float]] = []
            for entry in self._last_predicted_indoor:
                try:
                    curve.append((datetime.fromisoformat(entry["ts"]), float(entry["temp"])))
                except KeyError, TypeError, ValueError:
                    continue
            if curve:
                archive.record(now, {"_ca": curve}, "_ca")
            mono = _monotonic()
            last = self._v3_last_archive_save
            if archive.dirty and (last is None or mono - last >= V3_ARCHIVE_SAVE_MIN_INTERVAL_S):
                self._v3_last_archive_save = mono
                await self._executor_job(self._v3_archive.save)
        except Exception:  # noqa: BLE001 - record-only data must never break a coordinator cycle
            _LOGGER.warning("v3 archive: could not record this cycle's curve", exc_info=True)

    async def _flush_prediction_files(self) -> None:
        """Write the prediction archives and model files once more on unload if they changed. Never raises."""
        v3_archive = getattr(self, "_v3_archive", None)  # Issue #1492: v3's look-ahead archive, same once-more write
        try:
            if v3_archive is not None and v3_archive.dirty and not await self._executor_job(self._v3_archive.save):
                _LOGGER.warning("v3 archive: could not be written at shutdown; the last hour of v3 predictions is lost")
            await self.v4.flush()
        except Exception:  # noqa: BLE001 - shutdown must continue
            _LOGGER.warning("v4: could not flush on shutdown", exc_info=True)
        await self.emitter.flush()  # Issue #1775: own try/except; a no-op for a forced-air zone
        if isinstance(self.source_learning, SourceLearningLive):
            await self.source_learning.async_flush()  # Issue #1546 (part 2): own try/except; no-op with one thermostat

    # ------------------------------------------------------------------------------------------------------------
    # Issue #1230 R6b: the PRIMARY prediction engine drives the prediction-dependent decisions.
    #
    # Occupant view: pre-heat/setback timing, the time-of-use bank's lead time, the nat-vent plan's close time and
    # the ceiling guard's "turn the AC on ahead of the heat" all read the prediction engine chosen in Settings (v4 by
    # default). While that engine has not finished learning your home they behave exactly as they do on a fresh
    # install; they never borrow the other engine. The optional comparison (shadow) engine is never read here.
    # ------------------------------------------------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Issue #1443: the facts the engine's decisions read are passed IN at the decision call. The coordinator owns
    # them, computes one frozen snapshot at the call (engine_facts) and runs the engine call inside it
    # (engine_inputs.decide / decide_sync); the engine keeps nothing. Every coordinator call into an engine method
    # that reaches a decision goes through those (tests/test_engine_state_ownership_static.py enforces it).
    # ------------------------------------------------------------------

    def engine_facts(self, now: datetime) -> EngineFacts:
        """The frozen snapshot of this coordinator's facts for a decision at ``now`` (Issue #1443)."""
        latches = self.__dict__.get("_humid_latch_state")
        dew_point = getattr(self, "_dew_point_fact", None)  # getattr: test stubs that borrow only this builder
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

    def control_house_stepper(self) -> Any:
        """The primary engine's own house model for lead times (Issue #1517): an engine-neutral ``HouseStepper``, or
        None on a v3 zone or while the primary is still learning (the leak-aware formula then applies). Never raises."""
        if self.sources.router is None:
            main = self._neighbour_forecast(dt_util.now())  # Issue #1986: None for a zone without a link
            if main is None:
                return prediction_engines.control_stepper(self, self.config)
            return prediction_engines.control_stepper(self, self.config, near=main.at_hour)
        # Issue #1546 (part 2): the shared house with the planning sources' own gains and after-heat
        try:
            planned = self.source_learning.planning_gains(prediction_engines.control_state(self, self.config))
        except Exception:  # noqa: BLE001 - the formula then applies
            _LOGGER.debug("Heat sources: planning stepper failed", exc_info=True)
            planned = None
        if planned is None:
            return None
        gains, tau = planned
        return prediction_engines.control_stepper(self, self.config, gains=gains or None, heat_tau_e=tau)

    def control_thermal_model(self, base: dict | None) -> dict | None:
        """The thermal-model dict the RATE decisions read (``base`` = the v3 model the learning engine holds).

        v3 primary: ``base`` itself. A usable primary: ``base`` with that engine's rate/confidence scalars laid over it.
        No usable fit: ``base`` with them blanked (a home that has not finished learning). Live, per call, so a fit that
        lands between cycles takes effect at the next decision. Never raises: a failure reads as "not learned"."""
        try:
            model: dict | None = prediction_engines.control_model(self, self.config, base)
            # Issue #1546 (part 2): each mode's rates from the source it is planned from (one thermostat: unchanged)
            return self.source_learning.overlay_rates(model) if self.sources.router is not None else model
        except Exception:  # noqa: BLE001 - a decision never crashes on the engine layer; defaults apply
            _LOGGER.debug("control_thermal_model failed", exc_info=True)
            return {**dict(base or {}), **prediction_engines.CONTROL_BLANK_MODEL}

    def decision_rates_summary(self) -> list[dict[str, Any]]:
        """Debug tab: each rate the decisions read now, in the user's unit, and where it comes from.

        ``source`` is the primary engine's id for the scalars it lays over the v3 model (``control_model`` with an
        empty base returns exactly those), ``"v3"`` for a value the learning observations hold, ``"default"`` for a
        rate blanked while the primary is still learning, ``"none"`` when nothing is learned yet. Never raises."""
        try:
            unit = self.config.get("temp_unit", "fahrenheit")
            base = dict(self._thermal_model or {})
            model = dict(self.control_thermal_model(dict(base)) or {})
            engine = prediction_engines.primary_id(self.config)
            ready = prediction_engines.control_ready(self, self.config)
            v3 = engine == ENGINE_V3
            own = set() if v3 or not ready else set(prediction_engines.control_model(self, self.config, {}) or {})
            blank = set() if v3 or ready else set(prediction_engines.CONTROL_BLANK_MODEL)
            rows: list[dict[str, Any]] = []
            for key, kind in (
                ("confidence", "grade"),
                ("k_passive", "per_hour"),
                ("k_active_heat", "rate"),
                ("k_active_cool", "rate"),
                ("k_solar", "rate"),
                ("solar_phase_offset_h", "hours"),
                ("k_vent_window", "per_hour"),
                ("k_vent_fan", "per_hour"),
            ):
                raw = model.get(key)
                value = display_delta(raw, unit, 3) if kind == "rate" and isinstance(raw, (int, float)) else raw
                if key in own:
                    source = engine
                elif key in blank:
                    source = "default"
                elif raw is None or (key == "confidence" and raw == "none"):
                    source = "none"
                else:
                    source = ENGINE_V3
                rows.append({"key": key, "kind": kind, "value": value, "source": source})
            # the notices name the rates the decisions actually use (display only): another primary engine's own while
            # it is in control (ready); while it is still learning the blank default model (CONTROL_BLANK_MODEL), so
            # the defaults; on a v3 zone v3's rates, which hold the cycle fit
            in_control = engine if engine != ENGINE_V3 and ready else None
            learning_engine = engine if engine != ENGINE_V3 and not ready else None
            rows.extend(
                self.cycles.model_rows(
                    unit, decisions=in_control, fit_applied=engine == ENGINE_V3, engine_learning=learning_engine
                )
            )
            # owner decision 2026-11-13: a thermostat that never reports heating/cooling is told so (display only)
            _notice_fn = getattr(self, "thermostat_action_notice", None)
            no_report = _notice_fn(in_control, learning_engine) if callable(_notice_fn) else None
            if no_report:
                rows.append(
                    {"key": "thermostat_reports", "kind": "notice", "source": "notice", "value": None, **no_report}
                )
            return rows
        except Exception:  # noqa: BLE001 - a debug field must never break the debug payload
            _LOGGER.debug("decision_rates_summary failed", exc_info=True)
            return []

    def control_predicted_indoor(self) -> list[dict] | None:
        """The predicted indoor curve every decision reads (``predicted_indoor=``): the primary engine's, this cycle's.

        ``_control_path`` is ``None`` while v3 is the primary: v3's own curve, ``_last_predicted_indoor``, read live.
        Otherwise it is the primary's path (resampled to v3's hourly + 30-minute grid, in degrees F) or, while the
        primary has no usable fit, the engine-agnostic no-model schedule estimate. Before the first refresh with another
        engine primary there is no curve (``None``: the ceiling guard has nothing to judge) -- never v3's (Issue #1230
        R6, X2)."""
        path: list[dict] | None = getattr(self, "_control_path", None)
        if path is not None:
            return path
        try:
            primary_is_v3 = prediction_engines.primary_id(self.config) == ENGINE_V3
        except Exception:  # noqa: BLE001
            primary_is_v3 = True
        last_predicted: list[dict] | None = getattr(self, "_last_predicted_indoor", None)
        return last_predicted if primary_is_v3 else None

    def _control_grid(self) -> list[datetime]:
        """The timestamps a decision's curve is read on: the hourly forecast times plus each pair's midpoint (v3's)."""
        hourly: list[datetime] = []
        for entry in _build_future_forecast_outdoor(self.weather.hourly, None):
            try:
                hourly.append(datetime.fromisoformat(entry["ts"]))
            except KeyError, ValueError:
                continue
        grid: list[datetime] = []
        for i, t in enumerate(hourly):
            grid.append(t)
            if i + 1 < len(hourly):
                grid.append(t + (hourly[i + 1] - t) / 2)
        return grid

    async def _build_no_model_path(self) -> list[dict]:
        """The plain schedule estimate: ``_build_predicted_indoor_future`` with no model (v3's no-model path)."""
        no_model_path: list[dict] = await self._executor_job(
            functools.partial(
                _build_predicted_indoor_future,
                self.weather.hourly,
                self.config,
                dt_util.now(),
                current_indoor_temp=self._get_indoor_temp(),
                thermal_model={},
                occupancy_mode=self._occupancy_mode,
                classification=self._current_classification,
                band_schedule=self._target_band_schedule,
                tou_precondition_window=self.tou.bank_window(),
                zone_service=_zone_service_of(self),
            )
        )
        return no_model_path

    async def _refresh_control_prediction(self) -> None:
        """Before the decisions of a cycle: bring the primary engine's path up to date (never raises).

        Order matters (decisions read the result): v3's curve and the target band are already built; this runs the
        primary's own pre-decision prediction, resamples it to the grid the decisions expect and stores it as
        ``_control_path``. While the primary has no usable fit the path is the schedule estimate and the rate decisions
        read the blanked model (``control_thermal_model``): today's "learning not finished" behaviour, logged once per
        episode, never the other engine."""
        try:
            engine_id = prediction_engines.primary_id(self.config)
            now = dt_util.now()
            if engine_id == ENGINE_V3:
                self._control_path = None
                self._note_control_mode(engine_id, "")
                return
            ready = prediction_engines.control_ready(self, self.config)
            path: list[dict] | None = None
            if ready:
                cycler = self._control_cyclers.get(engine_id)
                if cycler is not None:
                    await cycler()
                pts = prediction_engines.control_path(self, self.config, now)
                grid = self._control_grid()
                if pts and grid:
                    reading = self._get_indoor_temp()
                    anchor = (now, float(reading)) if reading is not None else None
                    path = prediction_engines.resample_path(pts, grid, anchor)
                elif not grid:
                    path = []  # no forecast: no curve, exactly as the v3 curve is empty without one
            if path is None:
                # Not ready, or ready but nothing computed this cycle (reading missing, predict failed): the schedule
                # estimate. With a usable model the rate decisions still read the engine's scalars.
                path = await self._build_no_model_path()
            self._control_path = path
            self._note_control_mode(engine_id, "" if ready else "no usable fit")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - never crash the cycle
            _LOGGER.warning("Primary prediction for decisions failed; using the schedule estimate", exc_info=True)
            # Issue #1230 R6 (X2): the decisions never borrow the other engine. With v4 primary a failure in this
            # step leaves the schedule estimate as the cycle's curve (and no curve at all if even that fails), never
            # v3's modelled curve. ``None`` is v3's own curve and is only ever right while v3 is the primary.
            try:
                primary_is_v3 = prediction_engines.primary_id(self.config) == ENGINE_V3
            except Exception:  # noqa: BLE001
                primary_is_v3 = False
            if primary_is_v3:
                self._control_path = None
            else:
                try:
                    self._control_path = await self._build_no_model_path()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("schedule estimate for decisions failed; no curve this cycle", exc_info=True)
                    self._control_path = []

    def _note_control_mode(self, engine_id: str, reason: str) -> None:
        """One INFO line per episode: decisions run on the primary engine, or on the learning-not-finished defaults."""
        mode = engine_id if not reason else "defaults"
        if mode == self._control_mode:
            return
        previous = self._control_mode
        self._control_mode = mode
        if mode == "defaults":
            _LOGGER.info(
                "Prediction engine %s has no usable fit yet (%s): pre-heat, the ceiling guard and the time-of-use "
                "bank use their default behaviour until it has learned",
                engine_id,
                reason,
            )
        elif previous is None and engine_id == ENGINE_V3:
            _LOGGER.debug("Decisions use prediction engine %s", engine_id)
        else:
            _LOGGER.info("Decisions now use prediction engine %s (was: %s)", engine_id, previous or "startup")

    def primary_engine_id(self) -> str:
        """The engine whose line is the DISPLAY's main prediction (Settings -> Prediction engine; default v4).

        DISPLAY ONLY (Issue #1230): no decision path calls this; control uses v3 in 0.9.4
        (``tests/test_v4_shadow_structural.py`` guards it). Never raises."""
        try:
            return prediction_engines.primary_id(self.config)
        except Exception:  # noqa: BLE001 - display only
            return "v4"

    def shadow_engine_id(self) -> str:
        """The optional comparison engine ("none" when unset or equal to the primary). Display only. Never raises."""
        try:
            return prediction_engines.shadow_id(self.config)
        except Exception:  # noqa: BLE001 - display only
            return "none"

    def effective_engines(self) -> dict[str, str]:
        """The engines in force, keyed by their setting name, for the read-only Settings view (Issue #1775): the stored
        choice may be unavailable for this heating system or equal to the primary. Display only. Never raises."""
        return {"primary_engine": self.primary_engine_id(), "shadow_engine": self.shadow_engine_id()}

    def engine_running(self, engine_id: str) -> bool:
        """True when ``engine_id`` is the primary or the shadow (at most two engines run, Issue #1230 O3).

        An engine that is neither primary nor shadow is not fitted, predicted or archived (v3's learning observations
        are inputs and always collected: ``prediction_engines.observations_running()``). Orchestration only: the
        answer never reaches a decision. A broken config reads as "running" for v3 and the default for v4."""
        try:
            return prediction_engines.is_running(self.config, engine_id)
        except Exception:  # noqa: BLE001 - display/orchestration only
            return engine_id in ("v3", "v4")

    def _v3_curve_wanted(self) -> bool:
        """Whether v3's modelled curve and 4 h archive are built this cycle: only while v3 is the primary or the shadow
        (Issue #1230 R6, X5). v3's learning observations are collected regardless. Orchestration only."""
        return self.engine_running("v3")

    def prediction_engines_payload(self) -> dict[str, Any]:
        """The chart payload's engine block: primary/shadow, per-engine status, and the learning/fallback state.

        Logs once per episode when the primary has no usable fit (the display shows the schedule estimate)."""
        try:
            out = prediction_engines.engine_state(self, self.config)
        except Exception:  # noqa: BLE001 - display only
            _LOGGER.debug("prediction engines payload failed", exc_info=True)
            return {"primary": "v4", "shadow": "none", "engines": [], "primary_state": "ready", "fallback": False}
        if out["fallback"]:
            if not getattr(self, "_engine_fallback_logged", False):
                self._engine_fallback_logged = True
                _LOGGER.info(
                    "Prediction engine %s has no usable fit yet: the display shows the schedule estimate, and "
                    "pre-heat, the ceiling guard and the time-of-use bank use their default "
                    "behaviour until it has learned (Issue #1398)",
                    out["primary"],
                )
        else:
            self._engine_fallback_logged = False
        # Issue #1512: the pooled cycle model's fit beside the engines (source "cycle"); display only.
        try:
            cache = self.learning._state.thermal_model_cache
            out["cycle_model"] = {
                "source": "cycle",
                "heat": dict(cache["cycle_fit_heat"])
                if isinstance(cache, dict) and cache.get("cycle_fit_heat")
                else None,
                "cool": dict(cache["cycle_fit_cool"])
                if isinstance(cache, dict) and cache.get("cycle_fit_cool")
                else None,
            }
        except Exception:  # noqa: BLE001 - display only
            out["cycle_model"] = {"source": "cycle", "heat": None, "cool": None}
        return out

    def prediction_refit_note(self) -> str:
        """Issue #1529, for the AI investigator: the primary engine's last refit(s) came back unusable while its learned
        model stays in use ("" otherwise). Read-only diagnostics; the engine block computes it. Never raises."""
        try:
            return str(self.prediction_engines_payload().get("refit_note") or "")
        except Exception:  # noqa: BLE001 - diagnostics only
            return ""

    def _check_climate_unit(self) -> None:
        """Error once if the thermostat's reported unit differs from the configured unit.

        Compares an exposed ``temperature_unit`` attribute with the configured unit
        (Issues #968/#1018). CA writes setpoints via from_fahrenheit(config temp_unit)
        and HA converts climate temperatures to its own system unit, so a mismatch is a
        prompt to investigate, not proof the readings are wrong (the attribute may be
        the device's native unit). Error-only, no auto-conversion. HA core climate entities normally do not
        expose ``temperature_unit`` — an absent attribute is the normal case and is
        silent. Latched only once the entity exists and is available, so a
        not-yet-ready entity at startup is re-checked on later cycles.
        """
        if getattr(self, "_climate_unit_checked", False):
            return
        climate_id = self.config.get("climate_entity", "")
        state = self.hass.states.get(climate_id) if climate_id else None
        if state is None or is_unavailable_state(state.state):
            return
        self._climate_unit_checked = True
        raw = state.attributes.get("temperature_unit")
        if raw is None:
            return
        configured = self.config.get("temp_unit", "fahrenheit")
        if unit_key_from_attr(raw) != configured:
            _LOGGER.error(
                "Climate entity %s reports temperature_unit=%s but Climate Advisor is "
                "configured for %s — setpoints written by CA will be wrong until "
                "this is resolved",
                climate_id,
                raw,
                configured,
            )

    def _check_unit_sources(self) -> None:
        """Warn once per source when a unit disagrees with the configured ``temp_unit``.

        Issue #1021: Home Assistant's system unit (``hass.config.units.temperature_unit``)
        vs the configured unit. Issue #1020: the ``unit_of_measurement`` of the configured
        outdoor/indoor/sleep-indoor sensor entities. Log-only (plus debug-state fields),
        no auto-conversion, no I/O. A source is latched only once it can actually be
        checked, so a not-yet-ready entity is re-checked on later cycles. Entity ids are
        never logged — only the role label.
        """
        info = self.__dict__.setdefault("_unit_check_info", {})
        configured = self.config.get("temp_unit", "fahrenheit")

        if not getattr(self, "_ha_unit_checked", False):
            ha_unit = ha_system_unit(self.hass)
            if ha_unit is not None:
                self._ha_unit_checked = True
                info["ha_system_unit"] = ha_unit
                info["ha_unit_mismatch"] = ha_unit != configured
                if ha_unit != configured:
                    _LOGGER.warning(
                        "Temperature unit mismatch with Home Assistant: ha_unit=%s configured_unit=%s — "
                        "thermostat readings and setpoints will be misread until corrected",
                        ha_unit,
                        configured,
                    )

        checked = self.__dict__.setdefault("_sensor_unit_checked", set())
        for role, entity_key, source_key in _SENSOR_UNIT_ROLES:
            if role in checked:
                continue
            if source_key is not None:
                default_source = TEMP_SOURCE_WEATHER_SERVICE if role == "outdoor_temp" else TEMP_SOURCE_CLIMATE_FALLBACK
                if self.config.get(source_key, default_source) not in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
                    continue
            entity_id = self.config.get(entity_key)
            if not entity_id:
                continue
            state = self.hass.states.get(entity_id)
            if state is None or is_unavailable_state(state.state):
                continue
            checked.add(role)
            sensor_unit = unit_mismatch(state.attributes.get("unit_of_measurement"), configured)
            if sensor_unit is not None:
                info.setdefault("sensor_unit_mismatches", {})[role] = sensor_unit
                _LOGGER.warning(
                    "Temperature sensor unit mismatch: role=%s sensor_unit=%s configured_unit=%s — "
                    "readings from this sensor will be misread until corrected",
                    role,
                    sensor_unit,
                    configured,
                )

    def _briefing_tou_bank_key(self) -> tuple | None:
        """The time-of-use bank the briefing text quotes (Issue #1404): (schedule, end, target, mode) or None."""
        return _tou_bank_key(self.current_hold())

    def _maybe_regenerate_briefing_for_drift(self) -> bool:
        """Regenerate the briefing text in place if it's gone stale mid-day.

        Three independent triggers, any one is sufficient:
        - the classified day_type category changed (Issue #78's original check)
        - today_high has drifted >= BRIEFING_TODAY_HIGH_DRIFT_THRESHOLD_F from
          what's baked into the currently-displayed briefing text, even within
          the same category (added after a live report showed a stale
          today_high for hours — the category-only check never caught this,
          since day_type had stayed "warm" the whole time).
        - Issue #847: on a WARM/MILD day, the live self.window_advice.plan's
          nat_vent_cutoff has drifted >= BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES
          from what's baked into the briefing text, or nat_vent_cutoff_reason has
          flipped (e.g. comfort_floor -> outdoor_rise) — without this, a briefing
          generated early in the day can bake in a comfort_floor cutoff/reason that
          the live self.window_advice.plan (read every cycle by the "Next Automation"
          card) has long since moved past, producing the exact briefing-vs-card
          contradiction this issue reported (8 AM "hold the heat in" vs. 11 AM
          "outdoor will stop helping" for the same underlying event).

        Does not send notifications — only updates self._last_briefing/
        self._last_briefing_short/self._briefing_day_type/self._briefing_today_high/
        self._briefing_nat_vent_cutoff/self._briefing_nat_vent_cutoff_reason in place.
        Returns True if it regenerated (caller is then responsible for persisting
        state), False otherwise (including when no briefing has been sent yet today,
        since there is nothing to keep in sync with). Extracted as its own method
        (rather than inline in the update cycle) so this drift logic has exactly one
        real implementation callers can invoke directly — including tests — instead
        of a second copy that can silently drift from what production actually does.
        """
        if not self._briefing_sent_today:
            return False
        # Its one caller (the update cycle) only gets here with a classification (``c is not None``).
        classification = cast(DayClassification, self._current_classification)
        briefing_today_high = getattr(self, "_briefing_today_high", None)
        today_high_drift = (
            abs(classification.today_high - briefing_today_high) if briefing_today_high is not None else 0.0
        )
        day_type_changed = self._briefing_day_type is not None and classification.day_type != self._briefing_day_type
        high_drifted = today_high_drift >= BRIEFING_TODAY_HIGH_DRIFT_THRESHOLD_F
        # Issue #1211: whether windows are recommended is part of what the text says (header, windows row,
        # tips). Keyed on the CLASSIFIER's answer (with its hysteresis), not the live-gated flag, which
        # legitimately flaps within a day and would regenerate the text constantly.
        briefing_windows = getattr(self, "_briefing_windows_recommended", None)
        windows_flipped = (
            briefing_windows is not None
            and classification.day_type in (DAY_TYPE_WARM, DAY_TYPE_MILD)
            and briefing_windows != classification.forecast_windows_recommended
        )

        # nat_vent_cutoff/reason/evening_open_time drift — only meaningful on
        # HOT/WARM/MILD days, the only day types whose briefing text
        # (_hot_day_plan()/_warm_day_plan()/_mild_day_plan(), extended to HOT by Issue
        # #876) actually renders these fields. Gating avoids regeneration thrash on
        # other day types, where self.window_advice.plan's cutoff (computed regardless of
        # day type) is never shown in text anyway.
        briefing_cutoff = getattr(self, "_briefing_nat_vent_cutoff", None)
        briefing_cutoff_reason = getattr(self, "_briefing_nat_vent_cutoff_reason", None)
        briefing_evening_open = getattr(self, "_briefing_evening_open_time", None)
        live_plan = self.window_advice.plan or {}
        live_cutoff = live_plan.get("nat_vent_cutoff")
        live_cutoff_reason = live_plan.get("nat_vent_cutoff_reason")
        live_evening_open = live_plan.get("evening_open_time")
        cutoff_drift_minutes = 0.0
        cutoff_drifted = False
        reason_flipped = False
        evening_open_drifted = False
        if classification.day_type in (DAY_TYPE_HOT, DAY_TYPE_WARM, DAY_TYPE_MILD):
            if briefing_cutoff is not None and live_cutoff is not None:
                cutoff_drift_minutes = abs((live_cutoff - briefing_cutoff).total_seconds()) / 60.0
                cutoff_drifted = cutoff_drift_minutes >= BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES
            elif briefing_cutoff != live_cutoff:
                # One side has a cutoff and the other doesn't (e.g. the nat-vent
                # window has appeared or disappeared entirely since the briefing was
                # generated) — a meaningful change in what's shown, not just a small
                # time shift, so always regenerate.
                cutoff_drifted = True
            reason_flipped = briefing_cutoff_reason != live_cutoff_reason
            # Same "one side has it, the other doesn't, or drifted by the same
            # threshold" treatment as nat_vent_cutoff above — evening_open_time is
            # rendered by the same conversational-body functions.
            if briefing_evening_open is not None and live_evening_open is not None:
                evening_open_drift_minutes = abs((live_evening_open - briefing_evening_open).total_seconds()) / 60.0
                evening_open_drifted = evening_open_drift_minutes >= BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES
            elif briefing_evening_open != live_evening_open:
                evening_open_drifted = True

        # Issue #1404: a time-of-use bank opening or ending changes what the HVAC Mode row and Today's Steps say
        # (the bank target, then the schedule band), so the shown briefing follows it like every other surface.
        live_bank = _tou_bank_key(self.current_hold() if callable(getattr(self, "current_hold", None)) else None)
        _baked_bank = getattr(self, "_briefing_tou_bank", None)
        bank_changed = (_baked_bank if isinstance(_baked_bank, tuple) else None) != live_bank
        # Issue #1692: the humid-air guard engaging or releasing changes the day's window plan the text states (the
        # latch has 1 °F hysteresis and is read on this 30-minute cycle, so it does not flap).
        _baked_humid = getattr(self, "_briefing_humid_blocking", None)
        live_humid = self._humid_blocks() is not None
        humid_flipped = bool(_baked_humid) != live_humid  # missing (a state saved before 0.9.76) = not blocking
        # Issue #1867: the "Outdoor air not suitable" entity turning on or off changes the day's window plan too
        live_outdoor_air = self._outdoor_air_blocked() is True
        outdoor_air_flipped = (getattr(self, "_briefing_outdoor_air_blocking", None) is True) != live_outdoor_air

        if not (
            day_type_changed
            or high_drifted
            or windows_flipped
            or cutoff_drifted
            or reason_flipped
            or evening_open_drifted
            or bank_changed
            or humid_flipped
            or outdoor_air_flipped
        ):
            return False

        _LOGGER.info(
            "Regenerating briefing text — humid-air guard flipped=%s, time-of-use bank changed=%s,"
            " windows_recommended flipped=%s (%s → %s),"
            " day_type %s → %s, today_high drift %.1f°F (%s → %s),"
            " nat_vent_cutoff %s → %s (drift %.1fmin), nat_vent_cutoff_reason %s → %s,"
            " evening_open_time %s → %s",
            humid_flipped,
            bank_changed,
            windows_flipped,
            briefing_windows,
            classification.forecast_windows_recommended,
            self._briefing_day_type,
            classification.day_type,
            today_high_drift,
            briefing_today_high,
            classification.today_high,
            briefing_cutoff,
            live_cutoff,
            cutoff_drift_minutes,
            briefing_cutoff_reason,
            live_cutoff_reason,
            briefing_evening_open,
            live_evening_open,
        )
        self._last_briefing, self._last_briefing_short = self._build_briefing_text(classification)
        self._briefing_day_type = classification.day_type
        self._briefing_today_high = classification.today_high
        self._briefing_windows_recommended = classification.forecast_windows_recommended
        self._briefing_nat_vent_cutoff = live_cutoff
        self._briefing_nat_vent_cutoff_reason = live_cutoff_reason
        self._briefing_evening_open_time = live_evening_open
        self._briefing_tou_bank = live_bank
        self._briefing_humid_blocking = live_humid
        self._briefing_outdoor_air_blocking = live_outdoor_air
        return True

    def _build_briefing_text(
        self, classification: DayClassification, suggestions: list | None = None
    ) -> tuple[str, str]:
        """Generate briefing text for the given classification.

        Returns (briefing_full, briefing_short).  No notifications are sent.
        """
        if suggestions is None:
            # Issue #1341: the learner's messages, so the briefing renders them in the viewer's language.
            suggestions = self.learning.generate_suggestion_msgs()
        # Issue #890: the briefing quotes the time each event will actually use (a held change counts once released).
        wake_time = _parse_time(self._schedule_time_for_next_event(CONF_WAKE_TIME, "06:30"))
        sleep_time = _parse_time(self._schedule_time_for_next_event(CONF_SLEEP_TIME, "22:30"))

        thermal_model = {}
        if self.config.get("learning_enabled", True):
            thermal_model = self.learning.get_thermal_model(learning_health=self.observations.learning_health())
        # Issue #1230 R6b: whether the PRIMARY engine has learned the house (blanked while it is learning).
        thermal_model = self.control_thermal_model(thermal_model) or {}
        adaptive_thermal_active = thermal_model.get("confidence", "none") != "none"

        # Issue #1488: the briefing describes only what this zone serves (equipment, lockouts, season), its bedtime
        # temperature included (a heat-only zone on a hot day: the sleep floor).
        service = ClimateAdvisorCoordinator.day_zone_service(self)

        briefing_kwargs = dict(
            classification=classification,
            comfort_heat=self.config["comfort_heat"],
            comfort_cool=self.config["comfort_cool"],
            setback_heat=self.config["setback_heat"],
            setback_cool=self.config["setback_cool"],
            wake_time=wake_time,
            sleep_time=sleep_time,
            learning_suggestions=suggestions if suggestions else None,
            debounce_seconds=self.config.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS),
            away_delay=away_delay_minutes(self.config),
            manual_grace_seconds=self.config.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS),
            automation_grace_seconds=self.config.get(CONF_AUTOMATION_GRACE_PERIOD, DEFAULT_AUTOMATION_GRACE_SECONDS),
            grace_active=self.automation_engine._grace_active,
            grace_source=self.automation_engine._last_resume_source,
            temp_unit=self.config.get("temp_unit", "fahrenheit"),
            adaptive_thermal_active=adaptive_thermal_active,
            occupancy_mode=self._occupancy_mode,
            nat_vent_plan=self.window_advice.plan,
            runtime_config=saved_config(self.config),  # Issue #2004: the normal temperatures; the periods are listed
            # Issue #847/#430: live readings for the WARM/MILD-day comfort_floor
            # sanity check in _warm_day_plan()/_mild_day_plan().
            current_indoor_temp=self._get_indoor_temp(),
            current_outdoor_temp=self.data.get(ATTR_OUTDOOR_TEMP) if self.data else None,
            # Issue #948 (Root Cause 1): real runtime signal gating the MILD-day "I
            # warmed" / WARM-day "HVAC is off this morning" claims — neither should
            # be asserted unless heat actually ran overnight (get_hvac_runtime_today()
            # is already computed live from hvac_action transitions, see its docstring).
            overnight_heat_engaged=self.get_hvac_runtime_today() > 0,
            # Issue #948 (Root Cause 1, third site): same enabled/override/pause
            # signal _compute_automation_status() already reads — when automation is
            # disabled, manually overridden, or paused, _leaving_home_section()'s
            # away+cool/away+heat sentences must not claim the setback was actually
            # commanded.
            automation_overridden=(
                not self._automation_enabled
                or self.automation_engine is None
                or self.automation_engine._manual_override_active
                or self.automation_engine.is_paused_by_door
            ),
            # Issue #1230 R3b: the operation timeline is where the briefing reads the day's window times and its
            # list of steps from (None in a degraded coordinator: the briefing then keeps its own facts).
            timeline=self.timeline.shown(),
            # Issue #1404: a time-of-use bank holding the house right now (the shared display resolver).
            current_hold=self.current_hold(),
            # Issue #1696: indoor / outdoor dew point and the decisions the humid-air guard changed today.
            humidity=self._briefing_humidity(),
            zone_service=service,
            # Issue #1867: the zone's "Outdoor air not suitable" entity is on (no window plan; the Windows row says why)
            outdoor_air_blocked=self._outdoor_air_blocked(),
            # Issue #1876: the bedtime window advice, when it holds as the briefing is written
            bedtime_close_windows_f=self.window_advice.bedtime_close_windows_f(),
            bedtime_room=self.window_advice.bedtime_room(),
            # Issue #2055: names the awake schedule the bedtime comes from (nothing for the same times every day)
            sleep_source=self.awake.source()
            if self.awake is not None and self.config.get(CONF_AWAKE_SCHEDULE_ENTITY)
            else None,
            comfort_periods=live_periods(self.config),  # Issue #2004: today's periods, listed with their temperatures
        )
        return generate_briefing(**briefing_kwargs), generate_briefing(**briefing_kwargs, verbosity="tldr_only")

    def _ensure_today_record(self, classification: DayClassification) -> None:
        """Create or roll over today's ``DailyRecord`` if needed (Issue #602).

        Extracted verbatim from ``_async_send_briefing()`` so it can also be called
        from the regular (every-30-min, self-healing per Issue #588) classification
        cycle, not only from the once-daily ``briefing_time`` trigger. Previously
        ``_today_record`` was created ONLY inside ``_async_send_briefing()``, which
        bails out early whenever the weather entity has no forecast at that one
        fixed daily moment — silently blocking manual-override detection and every
        other ``_today_record``-gated bookkeeping counter for the rest of that day.
        Idempotent: no-ops when a record for today already exists.
        """
        _today_str = dt_util.now().strftime("%Y-%m-%d")
        if self._today_record is not None and self._today_record.date == _today_str:
            # Issue #1211 (O5): the record's flag means "windows were recommended at any point today". It used
            # to be frozen at the day's first classification, so a window opened on a day that only became a
            # windows day later was credited (windows_opened) against a record that said "not recommended".
            if classification.windows_recommended and not self._today_record.windows_recommended:
                self._today_record.windows_recommended = True
            return
        # A new day's record starts from zero (the early return above keeps an existing record for today, so nothing
        # is carried over; review FINAL-A A-8 removed the dead "carry the previous record" fields).
        self._today_record = DailyRecord(
            date=_today_str,
            day_type=classification.day_type,
            trend_direction=classification.trend_direction,
            windows_recommended=classification.windows_recommended,
            window_open_time=(classification.window_open_time.isoformat() if classification.window_open_time else None),
            window_close_time=(
                classification.window_close_time.isoformat() if classification.window_close_time else None
            ),
            # Issue #1544: the mode the zone runs today (the Analysis "HVAC mode" row): never cool on a heat-only zone.
            hvac_mode_recommended=(
                ClimateAdvisorCoordinator.day_zone_service(self).shown_mode(classification.hvac_mode)
                or classification.hvac_mode
            ),
        )
        # Capture raw forecast high/low for weather bias learning
        if self.config.get("learning_enabled", True):
            self._today_record.forecast_high_f = classification.today_high
            # Issue #1211: never train the weather bias from the (outdoor - 15) stand-in.
            self._today_record.forecast_low_f = None if classification.low_is_estimated else classification.today_low

    async def _async_send_briefing(
        self,
        now: datetime,
        *,
        send_notifications: bool = True,
        respect_notification_mute: bool = False,
    ) -> None:
        """Generate and send the daily briefing.

        Issue #812: the entire body runs inside ``log_capture.zone_scope()``
        so every ``_LOGGER`` call reached from here is tagged with this
        coordinator's zone in the log_capture ring buffer. Purely additive —
        no change to control flow, return value, or exception propagation
        below.

        Issue #817 Part 3/4 — two independent gates, shared by every caller (one
        pipeline, not a forked copy per caller):

        - ``send_notifications``: when False, briefing text is generated/cached exactly as
          normal but zero ``notify.*`` service calls are made. Used by the dashboard's
          Regenerate button — the user is already looking at the screen, so a real push/email
          is unnecessary. Default True (every other caller: the debug tab's Send Briefing
          button, and — see below — the scheduled daily trigger).
        - ``respect_notification_mute``: when True, notifications are further gated by this
          zone's own ``CONF_BRIEFING_NOTIFICATIONS_ENABLED`` config (see
          ``zone_registry.default_briefing_notifications_enabled`` and the v19->v20 migration)
          — on a multi-zone install, only the designated zone sends. Default False, so a
          manual button press always means what it says regardless of this zone's mute state
          (deliberate — a manual "Send Briefing" from the debug tab on a muted zone is a real
          test action, not the unattended daily spam this mute exists to prevent). Only the
          scheduled ``briefing_time`` trigger (``_async_send_briefing_scheduled`` below) passes
          True.

        Issue #1102: a shut-down instance refuses up front. The scheduled trigger is
        registered without ``_zone_scoped`` (so F11 does not reach it), and the push and
        email below are raw ``notify`` calls.
        """
        if _refuse_if_shut_down(self, "send the daily briefing", label=_coordinator_label):
            return
        with log_capture.zone_scope(self.zone_label):
            if self._briefing_sent_today:
                return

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
                    return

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

            # Inject thermal model into automation engine for adaptive scheduling
            if self.config.get("learning_enabled", True):
                thermal_model = self.learning.get_thermal_model(
                    learning_health=self.observations.learning_health(),
                    # self._last_outdoor_temp: same reading forecast.current_outdoor_temp
                    # would give this cycle — set by _apply_outdoor_temp() above on a real
                    # fetch, or by the regular update cycle moments earlier when reusing.
                    outdoor_temp_f=self._last_outdoor_temp,
                    solar_factor=_solar_factor(now.hour),
                )
                self._thermal_model = thermal_model
                self._solar_phase_offset = (
                    thermal_model.get("solar_phase_offset_h") or THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT
                )
            else:
                thermal_model = {}
                self._thermal_model = {}
            confidence = thermal_model.get("confidence", "none")
            obs_count = thermal_model.get("observation_count_heat", 0) + thermal_model.get("observation_count_cool", 0)
            _LOGGER.debug(
                "Thermal model: confidence=%s observations=%d heat_rate=%s cool_rate=%s",
                confidence,
                obs_count,
                thermal_model.get("heating_rate_f_per_hour"),
                thermal_model.get("cooling_rate_f_per_hour"),
            )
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
            # thermal_model is already computed from self.learning.get_thermal_model() above.
            # Offloaded to executor — ODE integration + OLS math blocks the event loop otherwise.
            if self._v3_curve_wanted():  # Issue #1230 R6 (X5): see the main cycle's build
                self._last_predicted_indoor = await self._executor_job(
                    functools.partial(
                        _build_predicted_indoor_future,
                        self.weather.hourly,
                        self.config,
                        dt_util.now(),
                        current_indoor_temp=self._get_indoor_temp(),
                        thermal_model=thermal_model,
                        occupancy_mode=self._occupancy_mode,
                        band_schedule=self._target_band_schedule,
                        classification=classification,
                        tou_precondition_window=self.tou.bank_window(),
                        zone_service=_zone_service_of(self),
                        ventilation=self._ventilation_forecast(),  # Issue #1914
                    )
                )
            else:
                self._last_predicted_indoor = []
            _LOGGER.debug(
                "Caching predicted indoor curve (briefing): %d points",
                len(self._last_predicted_indoor),
            )
            await self._refresh_control_prediction()
            self.window_advice.compute_plan()
            await decide(
                self,
                self.automation_engine.apply_classification,
                classification,
                predicted_indoor=self.control_predicted_indoor(),
                indoor_temp=self._get_indoor_temp(),
                nat_vent_cutoff=self.window_advice.cutoff,
                nat_vent_cutoff_already_reached=self.window_advice.cutoff_already_reached,
            )

            # Initialize today's learning record, preserving any counters already accumulated
            # today (e.g. after an HA restart mid-day that fires briefing again). Issue #602:
            # extracted to _ensure_today_record() so the regular classification cycle can also
            # call it — this call site is now just the once-daily "make sure it's current" path.
            self._ensure_today_record(classification)

            # Issue #1436 audit: the briefing send is a planning step (it may have re-classified and re-applied the day
            # above); the plan is brought up to date here, and the text below only reads it.
            self.timeline.run("briefing")

            # Generate briefing text and track which suggestions were sent
            suggestions = self.learning.generate_suggestion_msgs()
            if self._today_record:
                self._today_record.suggestion_sent = self.learning.get_last_suggestion_keys()

            self._last_briefing, self._last_briefing_short = self._build_briefing_text(
                classification, suggestions=suggestions
            )
            self._briefing_day_type = classification.day_type
            self._briefing_today_high = classification.today_high
            self._briefing_windows_recommended = classification.forecast_windows_recommended
            # Issue #847 (extended to evening_open_time by #876): bake in this cycle's
            # nat_vent_cutoff/reason/evening_open_time alongside day_type/today_high so
            # _maybe_regenerate_briefing_for_drift()'s drift triggers have a correct
            # starting point to compare against.
            _plan_at_generation = self.window_advice.plan or {}
            self._briefing_nat_vent_cutoff = _plan_at_generation.get("nat_vent_cutoff")
            self._briefing_nat_vent_cutoff_reason = _plan_at_generation.get("nat_vent_cutoff_reason")
            self._briefing_evening_open_time = _plan_at_generation.get("evening_open_time")
            self._briefing_tou_bank = self._briefing_tou_bank_key()
            self._briefing_humid_blocking = self._humid_blocks() is not None
            self._briefing_outdoor_air_blocking = self._outdoor_air_blocked()  # Issue #1867

            # In observe-only mode, skip sending the notification
            if not self._automation_enabled:
                _LOGGER.info("[DRY RUN] Briefing generated but notification skipped (automation disabled)")
                self._briefing_sent_today = True
                await self._async_save_state()
                return

            # Issue #817 Part 3/4: combine this call's own request (send_notifications — False
            # for Regenerate) with the zone-mute gate (only checked when the caller opts in via
            # respect_notification_mute — the scheduled trigger only). One boolean, computed
            # once, applied uniformly to both the push and email blocks below.
            _zone_muted = respect_notification_mute and not self.config.get(CONF_BRIEFING_NOTIFICATIONS_ENABLED, True)
            _should_notify = send_notifications and not _zone_muted
            if not _should_notify:
                _LOGGER.info(
                    "Briefing generated but notification skipped (%s)",
                    "zone not the designated notifier" if _zone_muted else "notify=False (regenerate)",
                )
            else:
                # Send push notification — short TLDR summary
                _notify_svc = self.config["notify_service"]
                _notify_name = _notify_svc.split(".")[-1] if "." in _notify_svc else _notify_svc
                # Issue #1341: title and text in the language HA uses (hass.config.language).
                _title = i18n.render(i18n.Msg("briefing.title"), i18n.hass_language(self.hass))
                if self.config.get("push_briefing", True):
                    await self.hass.services.async_call(
                        "notify",
                        _notify_name,
                        {"message": _briefing_display(self.hass, self._last_briefing_short), "title": _title},
                    )
                # Send email — full briefing
                if self.config.get("email_briefing", True):
                    await self.hass.services.async_call(
                        "notify",
                        "send_email",
                        {"message": _briefing_display(self.hass, self._last_briefing), "title": _title},
                    )
                _LOGGER.info("Daily briefing sent — day type: %s", classification.day_type)

            self._briefing_sent_today = True
            await self._async_save_state()

    async def _async_send_briefing_scheduled(self, now: datetime) -> None:
        """Scheduled ``briefing_time`` trigger — the one call site that respects this zone's mute.

        Issue #817 Part 3: registered with ``async_track_time_change`` instead of
        ``_async_send_briefing`` directly, so the automatic daily trigger (the actual source of
        cross-zone notification spam) is the only caller that opts into
        ``respect_notification_mute=True``. Manual invocations (both dashboard buttons, via
        ``api.py``) call ``_async_send_briefing`` directly and never set this — see that
        method's docstring for why.
        """
        await self._async_send_briefing(now, respect_notification_mute=True)

    async def _async_morning_wakeup(self, now: datetime) -> None:
        """Handle morning wake-up."""
        self._release_held_schedule_times(CONF_WAKE_TIME)  # Issue #890: a bedtime held since today's bedtime
        _indoor_temp = self._get_indoor_temp()
        await decide(self, self.automation_engine.handle_morning_wakeup, indoor_temp=_indoor_temp)

    async def _async_bedtime(self, now: datetime) -> None:
        """Handle bedtime setback."""
        self._release_held_schedule_times(CONF_SLEEP_TIME)  # Issue #890: a wake-up time held since this morning
        await decide(self, self.automation_engine.handle_bedtime)

    def _peak_arrivals(self) -> PeakArrival:
        """Whether someone came home during a high-cost period (Issue #1984; created on first use)."""
        arrivals = self.__dict__.setdefault("_peak_arrival", PeakArrival())
        return arrivals if isinstance(arrivals, PeakArrival) else PeakArrival()

    def _thermostat_target_temp_step(self) -> Any:
        """The thermostat's advertised ``target_temp_step`` (raw; None when it advertises none or is unreadable)."""
        try:
            cs = self.hass.states.get(self._control_climate_entity())
        except Exception:  # noqa: BLE001 - an unreadable state means "unknown step" (whole degree)
            return None
        attrs = getattr(cs, "attributes", None)
        return attrs.get("target_temp_step") if isinstance(attrs, dict) else None

    def current_hold(self, now: datetime | None = None) -> CurrentHold | None:
        """What the house is held to right now: the ONE display resolver every surface reads (Issue #1404).

        Occupant view: while a time-of-use bank owns the thermostat the house is held to the bank target (what the
        thermostat is told), not the schedule band; when the bank ends at the high-cost period's start the schedule
        band returns. Returns the hold (``band``), the schedule band underneath (``schedule_band``: home, sleep, Away
        or Vacation, i.e. ``AutomationEngine._resolved_comfort_band()``), the bank (target, mode, end) and the band in
        force when it ends (``after_band``; Away/Vacation: the setback widened for the period). None before the first
        classification or when it cannot be resolved (callers then keep their own path).

        DISPLAY ONLY: no decision reads it. What the thermostat is told and when is decided by
        ``apply_classification()`` / ``apply_tou_precondition()`` / ``apply_tou_away_vacation_precondition()`` exactly
        as Issues #1393/#1395 left them; ``_resolved_comfort_band()`` (the decision band) is unchanged. Read-only, so
        the executor-side chart builder may call it.
        """
        c = getattr(self, "_current_classification", None)
        ae = getattr(self, "automation_engine", None)
        if c is None or ae is None:
            return None
        try:
            if now is None:
                now = dt_util.now()
            occ = self._occupancy_mode
            schedule = decide_sync(self, ae._resolved_comfort_band, c)
            bank = self.tou.bank_hold(now)
            if bank is None:
                fire = ae.fireplace_hold_active() is True  # Issue #1545: ``schedule`` is already the fire hold
                return CurrentHold(
                    band=schedule,
                    schedule_band=schedule,
                    occupancy_mode=occ,
                    family="heat" if fire else self._armed_family(now),
                    fireplace=fire,
                    safety_hold=self._engine_safety_hold_now(now),  # Issue #1985
                    linked=self._linked_note(),  # Issue #1986
                )
            res = self.tou.phase
            away = occ in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
            after = self._band_at_period_start(c, bank.ends, float(res.expansion_f or 0.0) if away else 0.0)
            return CurrentHold(
                band=tou_bank_band(schedule, bank.target, bank.mode),
                schedule_band=schedule,
                bank=bank,
                after_band=after,
                occupancy_mode=occ,
                family=bank.mode,
            )
        except Exception:  # noqa: BLE001 - a display read must never break a surface
            _LOGGER.debug("current hold unavailable", exc_info=True)
            return None

    def _band_at_period_start(self, c: Any, at: datetime, expansion_f: float) -> ComfortBand:
        """The engine's band as a high-cost period starts at ``at``: widened by ``expansion_f`` (Away / Vacation), held
        by "When away: Off" (Issue #1985) or a Lower / Off period (Issue #1984), inside the safe temperatures."""
        occ = self._occupancy_mode
        return resolve_active_band(
            c,
            self.config,
            occupancy_mode=occ,
            now=at,
            tou_expansion_f=expansion_f,
            safety_hold=self._engine_planned_safety_hold(occ, at),
            tou_peak=self.tou.peak_at(at),
        )

    def _linked_note(self) -> tuple[str, dict[str, Any]] | None:
        """What this zone does for the zones it is linked with (Issue #1986), for ``CurrentHold.linked``."""
        runner = linked_group_live.runner_for(self)
        return runner.note(self) if runner is not None else None

    def _linked_status(self) -> CodedText | None:
        """The Status line while this zone holds back for a linked zone, or heats in its place (Issue #1986)."""
        note = self._linked_note()
        return CodedText("linked_zones", linked_sentence_msg(note, lowercase=True)) if note is not None else None

    def _engine_safety_hold_now(self, now: datetime | None = None) -> SafetyHold | None:
        """The engine's ``safety_hold_now`` (Issue #1985), None for an engine without it (a test stub)."""
        fn = getattr(self.automation_engine, "safety_hold_now", None)
        hold = fn(now) if callable(fn) else None
        return hold if isinstance(hold, SafetyHold) else None

    def _engine_planned_safety_hold(self, occupancy_mode: str, at: datetime | None = None) -> SafetyHold | None:
        """The engine's ``planned_safety_hold`` (Issue #1985), None for an engine without it (a test stub)."""
        fn = getattr(self.automation_engine, "planned_safety_hold", None)
        hold = fn(occupancy_mode, at) if callable(fn) else None
        return hold if isinstance(hold, SafetyHold) else None

    def _hold_at(self) -> Callable[[datetime, str], SafetyHold | None]:
        """``band_resolver_for``'s ``hold_at`` (Issue #1985): the planned hold for any instant and occupancy."""
        return lambda at, occupancy_mode: self._engine_planned_safety_hold(occupancy_mode, at)

    def _armed_family(self, now: datetime) -> str | None:
        """The family the comfort-edge selector armed ("heat"/"cool"), for an occupied, awake home; else None.

        Issue #1404 (end-of-bank mirror): at a cool bank's end the band write can arm HEAT at the floor (the house sits
        there), so a surface keyed on the day's mode ("Cool at 76") contradicts the thermostat (heat 68). Read-only;
        None while asleep (the morning briefing is sent then and describes the day), away/vacation (the setback edge
        follows the day's mode) or when the selector has not resolved since the last non-selector mode change.
        """
        if self._occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION) or _in_sleep_window(now, self.config):
            return None
        fam = getattr(self.automation_engine, "_last_resolved_family", None)
        return {"heating": "heat", "cooling": "cool"}.get(fam) if isinstance(fam, str) else None

    def current_hold_payload(self, now: datetime | None = None) -> dict[str, Any] | None:
        """The ``current_hold`` field of the status and timeline REST bodies (Issue #1404), display unit; None when
        no bank owns the thermostat (the schedule band is already ``ca_target_heat``/``ca_target_cool``)."""
        hold = self.current_hold(now)
        if hold is not None and hold.bank is None and hold.fireplace:
            return self.fireplace.hold_payload(hold)
        if hold is None or hold.bank is None:
            return None
        unit = self.config.get("temp_unit", "fahrenheit")
        after = hold.after_band or hold.schedule_band
        _lang = i18n.hass_language(getattr(self, "hass", None))
        _text_msg = hold_sentence_msg(hold, unit)
        _after_msg = hold_after_msg(hold, unit)
        _res = self.tou.phase
        return {
            "kind": "tou_bank",
            "mode": hold.bank.mode,
            "target": display_temp(hold.bank.target, unit),
            # Issue #1984: the target is the schedule's pre-heat / pre-cool limit, not the comfort-band edge.
            "limited": bool(
                _res is not None
                and getattr(_res, "limited", False) is True
                and getattr(_res, "schedule_id", None) == hold.bank.schedule_id
            ),
            "ends": hold.bank.ends.isoformat(),
            "schedule_id": hold.bank.schedule_id,
            "heat": display_temp(hold.band.floor, unit),
            "cool": display_temp(hold.band.ceiling, unit),
            "schedule_heat": display_temp(hold.schedule_band.floor, unit),
            "schedule_cool": display_temp(hold.schedule_band.ceiling, unit),
            "after_heat": display_temp(after.floor, unit),
            "after_cool": display_temp(after.ceiling, unit),
            # Issue #1341: the prose in the backend language, plus the same sentences as {key, params} wire messages.
            "text": i18n.render(_text_msg, _lang) if _text_msg is not None else None,
            "text_msg": _text_msg.to_wire() if _text_msg is not None else None,
            "after_text": i18n.render(_after_msg, _lang) if _after_msg is not None else "",
            "after_text_msg": _after_msg.to_wire() if _after_msg is not None else None,
        }

    async def _occupancy_bank_write(self) -> OccupancyBankWrite | None:
        """Write the new occupancy's time-of-use bank target in place of its band (Issue #1409); the write, or None.

        Occupant view: leaving during a home pre-cool used to write the Away band (cool 80, AC off) and then the Away
        bank (cool 77) five minutes later, which can stop and restart the AC; coming home during an Away pre-heat
        wrote heat 68 then heat 76. Now the bank for the new occupancy is written once. Uses the bank's own gates:
        nothing is claimed during start-up coalescing, outside the bank window, or when an override, door/window pause,
        nat-vent or whole-house fan would defer the bank (``tou.bank_in_force``: ``tou_bank_gates_pass``); the bank
        write itself re-checks them (``tou.async_apply_bank``). A write counts only when the thermostat accepted it
        (EXECUTED or UNCONFIRMED, the test ``tou.async_apply_bank`` uses for the bank it remembers); a failed or
        rejected write returns None so the caller still writes the band, instead of leaving the old occupancy's bank
        on until the bank check.
        """
        ae = self.automation_engine
        if ae is None or self._current_classification is None or self._startup_coalesce_active:
            return None
        self.tou.resolve()  # the resolution for the NEW occupancy
        res = self.tou.bank_in_force(dt_util.now())  # control source: the bank's own window and gates
        if res is None:
            return None
        before = ae._hvac_write_record
        await self.tou.async_apply_bank()
        record = ae._hvac_write_record
        if record is before or getattr(record, "result", None) not in (
            HvacCommandResult.EXECUTED,
            HvacCommandResult.UNCONFIRMED,
        ):
            return None
        return OccupancyBankWrite(target_f=float(res.target), mode=str(res.mode), result=record.result)

    async def _run_occupancy_handler(self, mode: str) -> None:
        """Run the engine's occupancy handler for an occupancy CHANGE (Issue #1409): inside an open bank window the
        handler's band write becomes the new occupancy's bank write. The only entry the occupancy toggle (and its
        delayed away timer) uses; the harness drives occupancy events through it too."""
        ae = self.automation_engine
        handler = {
            OCCUPANCY_AWAY: ae.handle_occupancy_away,
            OCCUPANCY_VACATION: ae.handle_occupancy_vacation,
        }.get(mode, ae.handle_occupancy_home)
        ae._occupancy_bank_write = self._occupancy_bank_write
        if mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):  # Issue #1984: the schedule's own choice is back
            self.tou.left()
        else:
            self.tou.arrived(dt_util.now())
        # Issue #1985: off with a restart is decided from the room now, before the handler plans with it
        _step = getattr(ae, "step_away_restart", None)
        if (
            callable(_step)
            and not getattr(self, "_startup_coalesce_active", False)
            and getattr(self, "_current_classification", None) is not None
        ):
            _step()
        with ae.occupancy_change():  # scoped to this task (a context variable), not engine-wide
            await handler()
        # Issue #1984: home again before the setback was ever applied, the restore above has nothing to write; a period
        # an arrival relaxed still goes to the usual temperatures now. No change of the period's band: nothing is sent.
        if self.tou.relaxed_peak() is not None:
            await self.tou.async_check_period(source="arrival")
        # Issue #1985: a thermostat set to Off while nobody is home (or back from Off) is re-routed now, also when the
        # handler's write was deferred (a door open, an override pending); no change of holds: nothing is sent.
        _sync = getattr(ae, "sync_away_off_holds", None)
        if self.sources.router is not None and callable(_sync) and _sync() is True:
            await self.sources.async_reroute(f"occupancy {mode}")

    async def _async_five_minute_check(self, _now: Any) -> None:
        """What must not wait for the next 30-minute cycle: the early bedtime setback, the overshoot limiter, the zones
        this one is linked with, and the high-cost periods (their bank opens on time, a missed edge is caught)."""
        await self.emitter.check_early_stop()
        await self.emitter.check_overshoot_limit()
        self.check_linked_zones("5-minute check")  # Issue #1986
        await self.tou.async_check()

    def _compute_pre_cool_trigger_time(self) -> datetime | None:
        """Compute the pre-cool trigger time for tonight.

        Thin ``self``-bound wrapper around the pure ``_compute_pre_cool_trigger_time_pure()``
        (Issue #514) — see that module-level function's docstring for the algorithm
        (nat-vent window close + delay, or wake_time - offset fallback). Kept as a method
        for existing callers that expect bound access to live classification/config/clock.
        """
        return _compute_pre_cool_trigger_time_pure(
            self._current_classification,
            self.config,
            dt_util.now(),
            decided=self._pre_cool_decision(),
        )

    def _pre_cool_decision(self) -> PreCoolDecision | None:
        """``_pre_cool_decided`` when it is a real record (Issue #1378; tests build partial coordinators)."""
        decided = getattr(self, "_pre_cool_decided", None)
        # Production and tests only ever assign a PreCoolDecision or None here.
        return decided if isinstance(decided, PreCoolDecision) else None

    def _pre_cool_modifier_for_night(self, at: datetime) -> float | None:
        """Pre-cool eligibility for the night containing ``at``, on the day it wakes into (Issue #1378)."""
        return resolve_pre_cool_modifier_for_night(
            self._current_classification,
            self.config,
            at=at,
            now=dt_util.now(),
            decided=self._pre_cool_decision(),
        )

    def _held_pre_cool_span(self, now: datetime) -> tuple[datetime, datetime, float] | None:
        """``(since, coming wake-up, ceiling)`` of the pre-cool the thermostat is holding now, or None.

        Once tonight's trigger has fired, ``_compute_pre_cool_trigger_time()`` answers for the NEXT night. The rest of
        tonight is therefore drawn from what the engine holds, never from that next night's forecast.
        """
        engine = getattr(self, "automation_engine", None)
        in_force = getattr(engine, "_pre_cool_band_in_force_now", None)  # a pure read: the chart builds off the loop
        band = in_force() if in_force is not None else None
        since = getattr(engine, "_pre_cool_band_since", None)
        if not isinstance(band, ComfortBand) or not isinstance(since, datetime):
            return None
        wake = next_schedule_event(self.config, CONF_WAKE_TIME, dt_util.as_local(now))
        return (since, wake, band.ceiling) if wake is not None else None

    def _build_target_band_for(
        self,
        now: datetime,
        thermal_model: dict | None,
        hourly_forecast_override: list[dict] | None = None,
        *,
        with_tou_window: bool = True,
        with_tou_peaks: bool = True,
        occupancy_mode: str | None = None,
    ) -> list[dict]:
        """Compute the target-band schedule for *now* — the single shared implementation
        behind both ``get_chart_data()``'s own on-demand computation (which supplies its
        own live ``now`` and freshly-fetched ``thermal_model``) and the once-per-cycle
        cache built by ``_resolve_target_band_schedule()`` below (Issue #514).

        Extracted verbatim from ``get_chart_data()`` (the canonical "call site A" per the
        Issue #514/#470 investigation) so there is exactly one place that builds the
        hourly-timestamp list, resolves the pre-cool trigger/target, and calls
        ``_compute_target_band_schedule()`` — no second, independently-maintained copy of
        this block anywhere in the module.

        ``occupancy_mode`` (Issue #1425) overrides the zone's occupancy for a DISPLAY layer only (the home band drawn
        while the away timer has not applied the setback yet); every decision caller leaves it None.
        """
        _band_timestamps = []
        for _fc_entry in (
            hourly_forecast_override if hourly_forecast_override is not None else self.weather.hourly
        ) or []:
            _dt_str = _fc_entry.get("datetime") or _fc_entry.get("time")
            if not _dt_str:
                continue
            try:
                _dt_obj = datetime.fromisoformat(_dt_str)
                _band_timestamps.append(dt_util.as_local(_dt_obj) if _dt_obj.tzinfo else _dt_obj)
            except ValueError, TypeError:
                continue

        # Compute pre-cool band parameters for chart dip visualization
        _pc_trigger_h: float | None = None
        _pc_target: float | None = None
        # Issue #1378: eligibility is judged for the trigger's own night (after midnight that night wakes into
        # TODAY, not the classification's tomorrow), the same way the scheduler and the handler judge it.
        _pc_trigger_time = self._compute_pre_cool_trigger_time() if self._current_classification else None
        _pc_held = self._held_pre_cool_span(now)
        if not _zone_service_of(self).cool:
            _pc_trigger_time = _pc_held = None  # Issue #1544: no pre-cool dip drawn in a zone that cannot cool now
        if _pc_trigger_time is not None:
            _pc_modifier = self._pre_cool_modifier_for_night(_pc_trigger_time)
            if _pc_modifier is not None:
                _pc_local = dt_util.as_local(_pc_trigger_time)
                _pc_trigger_h = _pc_local.hour + _pc_local.minute / 60.0
                _pc_target = compute_pre_cool_target(self.config, _pc_modifier)

        band = list(
            _compute_target_band_schedule(
                _band_timestamps,
                self.config,
                occupancy_mode if occupancy_mode is not None else self._occupancy_mode,
                now,
                thermal_model=thermal_model,
                classification=self._current_classification,
                pre_cool_trigger_h=_pc_trigger_h,
                pre_cool_target=_pc_target,
                pre_cool_from=_pc_trigger_time,
                pre_cool_held=_pc_held,
                tou_precondition_window=self.tou.bank_window() if with_tou_window else None,
                restore_hold=self._occupancy_restore_held_cache,
                tou_peaks=self.tou.peak_windows(now, timedelta(hours=48)) if with_tou_peaks else (),  # Issue #1984
            )
        )
        # Issue #1986: the hours this zone leaves its heating or cooling to a linked zone (forecast and chart alike)
        ae = getattr(self, "automation_engine", None)
        if ae is None or not isinstance(getattr(ae, "_linked_hold", None), SafetyHold):
            return band
        return linked_band(band, now, ae._linked_hold, ae._linked_hold_ahead, self.config)

    def _occupancy_restore_held(self) -> bool:
        """True while the engine is holding a deferred arrival-home comfort restore (Issue #1050).

        EVENT LOOP ONLY: the engine accessor reads ``hass.states`` and self-clears its pending
        marker. ``get_chart_data()`` runs in an executor thread (api.py) and reaches the band
        builder, so it must never call this -- it reads ``_occupancy_restore_held_cache``, which
        this method refreshes once per cycle from ``_resolve_target_band_schedule()``.
        """
        engine = getattr(self, "automation_engine", None)
        accessor = getattr(engine, "occupancy_restore_hold_reason", None)
        held = callable(accessor) and isinstance(accessor(), str)
        self._occupancy_restore_held_cache = held
        return held

    def _resolve_target_band_schedule(self) -> None:
        """Resolve and cache this cycle's target-band schedule (Issue #514) — cached on
        ``self._target_band_schedule``.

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
        main cycle and the briefing now pass ``band_schedule=self._target_band_schedule``
        (cached here) to ``_build_predicted_indoor_future()``, so that fallback is never
        reached by any production caller again — only by direct/standalone tests of
        ``_build_predicted_indoor_future()`` that don't supply ``band_schedule``.

        ``get_chart_data()`` is unaffected by this cache — it continues to compute its own
        band on demand (live ``now``, freshly-fetched ``thermal_model``) via
        ``_build_target_band_for()`` directly, since it must reflect the exact moment a
        chart request arrives, not the last 30-min cycle's snapshot.
        """
        self._occupancy_restore_held()  # refresh the loop-side cache the executor path reads
        update_parts(self)  # the band below shows what they plan
        self._target_band_schedule = self._build_target_band_for(
            dt_util.now(),
            self.control_thermal_model(self._thermal_model if self.automation_engine else None),
        )

    def _target_band_lower_upper_now(self) -> tuple[float | None, float | None]:
        """Return this cycle's cached target-band lower/upper for the current instant
        (Issue #514).

        Reads ``self._target_band_schedule`` — resolved once per cycle by
        ``_resolve_target_band_schedule()`` above — rather than recomputing the band.
        Per the Issue #514 design decision, ``chart_log`` entries persist an immutable
        per-cycle snapshot of "what was the target at time T"; that snapshot must come
        from the same single choke-point computation every other consumer reads this
        cycle, never a fresh independent recompute (that would just reintroduce the
        call-site-divergence bug class Phase 2 closed).

        The schedule is keyed by hourly forecast timestamps, not "now" itself, so this
        picks the latest entry at-or-before now (the hour bucket currently in effect),
        falling back to the earliest available entry if now precedes every entry (e.g.
        immediately after startup, before the first forecast hour has passed).

        Returns ``(None, None)`` if no schedule has been resolved yet (e.g. an
        event-driven chart_log write firing before the first cycle's
        ``_resolve_target_band_schedule()`` call, or a partially-instantiated test
        coordinator) — callers persist that as a null-safe "unknown", never a guess.
        """
        schedule = getattr(self, "_target_band_schedule", None)
        if not schedule:
            return None, None
        chosen = _band_entry_at(schedule, dt_util.now())
        if live_periods(getattr(self, "config", None)) is not None:
            # Issue #2004: a comfort period can start or end inside the hour the cached entry covers.
            now = dt_util.now()
            model = self.control_thermal_model(self._thermal_model if self.automation_engine else None)
            chosen = next(iter(self._build_target_band_for(now, model, [{"datetime": now.isoformat()}])), chosen)
        return chosen.get("lower"), chosen.get("upper")

    def _fan_cycling_target_now(self) -> float:
        """This cycle's real nat-vent-style thermostatic cycling target — the same
        number ``automation.py``'s live ``nat_vent_temperature_check()`` cycles the
        fan around — computed unconditionally (Issue #998), independent of whether
        a formal nat-vent *session* is open. ``_nat_vent_target_now()`` below wraps
        this with the ``_natural_vent_active`` gate its own (chart-only) contract
        requires; ``_compute_effective_target_now()`` calls this directly for any
        physically-running fan mechanism (a manual override or untracked run
        included), since the cycling formula itself doesn't care why the fan is on.
        """
        return self._fan_cycling_band_now().target

    def _fan_cycling_band_now(self) -> NatVentBand:
        """The nat-vent band points in force now, from the one pure ``nat_vent_band()`` (Issue #1872)."""
        comfort_heat = float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
        return nat_vent_band(
            comfort_heat_raw=comfort_heat,
            comfort_cool=float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
            sleep_heat=float(self.config.get(CONF_SLEEP_HEAT, comfort_heat)),
            in_sleep_window=_in_sleep_window(dt_util.now(), self.config),
            hysteresis=float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F)),
        )

    def _nat_vent_target_now(self) -> float | None:
        """This cycle's real nat-vent thermostatic cycling target, or None if nat-vent is
        not currently active (Phase 3a, chart target-line).

        Uses the shared ``nat_vent_cycling.compute_nat_vent_target()`` helper (Phase 3a-pre
        DRY consolidation) — the same formula ``automation.py``'s live
        ``nat_vent_temperature_check()`` decision path uses — rather than re-deriving the
        comfort-midpoint/sleep-floor math a third time here. Only meaningful while
        ``automation_engine._natural_vent_active`` is True; callers persist ``None``
        otherwise, matching the field's documented semantics in ``chart_log.append()``.
        """
        if not (self.automation_engine and self.automation_engine._natural_vent_active):
            return None
        return self._fan_cycling_target_now()

    def _compute_effective_target_now(
        self,
        *,
        hvac_mode: str | None,
        target_temp: float | None,
        fan_status: str,
    ) -> tuple[float | None, str | None]:
        """Issue #998: whatever temperature the house is actually being steered
        toward right now, regardless of which mechanism is doing the steering.

        Unlike ``_nat_vent_target_now()`` (which is chart-only and goes ``None``
        the moment there's no formal nat-vent *session*), this is meant to always
        have an answer during normal operation. Priority:

        1. HVAC actively driving (mode not "off", a real commanded setpoint is
           present) — the thermostat's own setpoint.
        2. A CA-relevant fan mechanism is physically running — ground-truth aware
           via ``fan_status.is_ca_fan_running()``, the existing single source of
           truth for this exact distinction (covers a real nat-vent session, a
           manual RF-remote override, or an untracked-but-real run) — the
           nat-vent-style cycling target (``_fan_cycling_target_now()``), the same
           number the fan is actually cycling around regardless of *why* it's on.
        3. Otherwise (nothing actively running — windows open or closed, idle) —
           the passive comfort-band edge from ``_resolve_active_comfort_band()``
           (the same resolver already used for incident detection and ``api.py``'s
           ``ca_target_heat``/``ca_target_cool`` fields), matching the day's active
           direction (heat → floor, else → ceiling) — what the house is
           structurally trying to stay within even with nothing running.

        Returns ``(value, source)`` where ``source`` is ``"hvac"``, ``"whf"``, or
        ``"passive"`` — lets a display pick the right label/color without
        re-deriving this same priority logic.
        """
        # Issue #1956 (alpha on only): while the heating is let to coast (overshoot limiter, bedtime early stop) the
        # house is aiming for the lowered heat target, also observe-only, so hardware CA does not drive can follow it.
        coast = el.coast_view_of(self)
        if coast is not None:
            return float(coast["heat_f"]), "hvac"
        if hvac_mode not in (None, "", "off") and target_temp is not None:
            return target_temp, "hvac"
        if is_ca_fan_running(fan_status):
            return self._fan_cycling_target_now(), "whf"
        _lower, _upper = self._resolve_active_comfort_band()
        _heat_direction = bool(self._current_classification and self._current_classification.hvac_mode == "heat")
        return (_lower if _heat_direction else _upper), "passive"

    def _cancel_pre_cool_trigger(self) -> None:
        """Cancel any pending pre-cool trigger timer (Issue #1102, F5).

        Shared by the nat-vent-exit reschedule, the midnight reset and async_shutdown().
        ``getattr`` default: tests partially instantiate the coordinator via object.__new__.
        """
        cancel = getattr(self, "_pre_cool_trigger_cancel", None)
        if cancel is not None:
            cancel()
            _LOGGER.debug("Pre-cool trigger timer cancelled")
        self._pre_cool_trigger_cancel = None

    def _maybe_schedule_pre_cool(self) -> None:
        """Schedule the overnight pre-cool trigger if tonight is eligible and not yet scheduled."""
        now = dt_util.now()
        if self._pre_cool_trigger_scheduled:
            decided = self._pre_cool_decision()
            if decided is None or decided[0] >= pre_cool_waking_date(now, self.config):
                return
            # Issue #1378: the night it was decided for is over (it fired before this morning's wake); decide the
            # next one now, while today's classification still sees that night's day as "tomorrow".
            self._pre_cool_trigger_scheduled = False
        if not _zone_service_of(self).cool:
            # Issue #1544: no overnight pre-cool is planned, shown or promised in a zone that cannot cool now (no
            # cooling equipment, a cool lockout or the Heat-only season). Not marked scheduled: the next cycle asks
            # again, so a lockout that releases this evening still gets tonight's pre-cool.
            return
        trigger_time = self._compute_pre_cool_trigger_time()
        if trigger_time is None:
            return
        if trigger_time <= now:
            _LOGGER.info(
                "Pre-cool trigger time %s already passed; skipping scheduling",
                dt_util.as_local(trigger_time).strftime("%H:%M"),
            )
            return

        # Build the pre-cool target for status display
        _modifier = self._pre_cool_modifier_for_night(trigger_time)
        pre_cool_target = compute_pre_cool_target(self.config, _modifier if _modifier is not None else 0.0)
        if _modifier is not None:
            # Issue #1378: remember which night this was decided for, and how, so it survives the 23:59 reset.
            # The deciding day's own forecast high/low is the base for the fire-time trend re-check -- only when
            # that day is the one before the night's waking day (decided before midnight / after wake).
            _waking = pre_cool_waking_date(trigger_time, self.config)
            _c = self._current_classification
            _prev_is_today = _waking != dt_util.as_local(now).date()
            self._pre_cool_decided = PreCoolDecision(
                _waking,
                _modifier,
                getattr(_c, "today_high", None) if _prev_is_today else None,
                getattr(_c, "today_low", None) if _prev_is_today else None,
            )

        self._pre_cool_trigger_cancel = _track_point_in_time(
            self, self._zone_scoped(self._async_pre_cool_trigger), trigger_time
        )
        self._pre_cool_trigger_scheduled = True
        self._pre_cool_trigger_dt = trigger_time
        self._pre_cool_target = pre_cool_target
        self._pre_cool_status = CodedText(
            "scheduled",
            i18n.Msg(
                "status.pre_cool_status.scheduled",
                target=i18n.Temp(pre_cool_target, self.config.get("temp_unit", "fahrenheit")),
                t=_clock_time(trigger_time),
            ),
        )

    async def _async_pre_cool_trigger(self, now: datetime) -> None:
        """Handle the overnight pre-cool trigger point."""
        self._pre_cool_trigger_dt = None  # trigger has fired; no longer a future candidate
        # Issue #1378: judge the night on the day it wakes into. After midnight the classification is already that
        # day's, so its "tomorrow" is a day too far; it is re-checked on the fresh forecast for today
        # (warming trend from the recorded decision, or hot).
        _modifier = self._pre_cool_modifier_for_night(now)
        if _modifier is None:
            _LOGGER.info("Pre-cool trigger fired: skipped — the day this night wakes into is not pre-cool eligible")
            self._pre_cool_status = None
            await self.async_refresh()
            return
        nat_vent_just_closed = not self.automation_engine.natural_vent_active
        indoor_temp = self._get_indoor_temp()
        result = await decide(
            self,
            self.automation_engine.handle_pre_cool,
            indoor_temp=indoor_temp,
            nat_vent_just_closed=nat_vent_just_closed,
            modifier=_modifier,
            # Issue #1645: the engine has no plan of its own until apply_classification() runs (not for 300 s after
            # a restart); the coordinator's restored one is what judged this night eligible, so it is used too.
            classification=self._current_classification,
        )
        _LOGGER.info("Pre-cool trigger handler completed: %s", result)
        # Issue #1341: compare the result's code, never its English text.
        _result_code = code_of(result, "")
        _result_params = result.msg.params if msg_of(result) is not None else {}
        if _result_code == "suppressed_session":
            self._pre_cool_status = CodedText("suppressed", i18n.Msg("status.pre_cool_status.suppressed_session"))
        elif _result_code == "suppressed_achieved":
            self._pre_cool_status = CodedText(
                "suppressed", i18n.Msg("status.pre_cool_status.suppressed_achieved", **_result_params)
            )
        elif _result_code == "not_applied":
            # Issue #1049: the write was blocked/failed/not sent -- never present it as active.
            self._pre_cool_status = CodedText(
                "not_applied", i18n.Msg("status.pre_cool_status.not_applied", **_result_params)
            )
        elif _result_code == "applied":
            self._pre_cool_status = CodedText("active", i18n.Msg("status.pre_cool_status.active", **_result_params))
        elif _result_code == "skipped_cool_unavailable":
            # Issue #1544: the zone could not cool when the trigger fired (a lockout or the season engaged after it
            # was scheduled): the "Pre-cool scheduled" line must not stay on Status for a pre-cool that never runs.
            self._pre_cool_status = None
        await self.async_refresh()

    def _maybe_reschedule_pre_cool_on_nat_vent_exit(self) -> None:
        """Pull a pending pre-cool trigger earlier when nat-vent exits for real, ahead
        of its originally-scheduled window_close_time (#437 follow-up).

        Occupant impact without this: a nat-vent session that ends early — the
        reactivation gate exiting, a sensor closing, outdoor rising, an away/vacation
        ceiling exit, or a startup reconcile — leaves pre-cool waiting on the STATIC
        classification-time schedule (window_close_time + 30 min, computed once at
        classification time), wasting the AC-vs-free-cooling decision gap between the
        real exit and the stale trigger time. Called from _emit_event() on every
        natural_vent_active True->False transition.
        """
        from .const import PRE_COOL_POST_NAT_VENT_DELAY_MINUTES

        if not self._current_classification:
            return
        # Issue #1378: judged for the pending trigger's own night (see _pre_cool_modifier_for_night()).
        _modifier = self._pre_cool_modifier_for_night(self._pre_cool_trigger_dt or dt_util.now())
        new_trigger = _decide_pre_cool_reschedule(
            current_trigger_at=self._pre_cool_trigger_dt,
            pre_cool_eligible=_modifier is not None,
            nat_vent_close_delay_minutes=PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
            now=dt_util.now(),
        )
        if new_trigger is None:
            return
        self._cancel_pre_cool_trigger()
        self._pre_cool_trigger_cancel = _track_point_in_time(
            self, self._zone_scoped(self._async_pre_cool_trigger), new_trigger
        )
        self._pre_cool_trigger_dt = new_trigger
        _local_trigger = dt_util.as_local(new_trigger)
        self._pre_cool_status = CodedText(
            "rescheduled", i18n.Msg("status.pre_cool_status.rescheduled", t=_clock_time(_local_trigger))
        )
        _LOGGER.info(
            "Pre-cool trigger pulled earlier to %s — nat-vent exited ahead of its scheduled window close",
            _local_trigger.strftime("%H:%M"),
        )

    def _note_thermostat_action(self, old_action: str, new_action: str, *, entity: str | None = None) -> None:
        """Note a heating/cooling report (for the no-report notice), and stamp each start and stop (Issue #1512).

        Issue #1546: the no-report watch is the main thermostat's (its learning); a second source's reports (``entity``
        another thermostat) never count as the main one reporting."""
        _main = (getattr(self, "config", None) or {}).get("climate_entity")
        _other_source = isinstance(entity, str) and entity != _main and self.sources.router is not None
        if not _other_source and (is_hvac_compressor_active(old_action) or is_hvac_compressor_active(new_action)):
            self._note_hvac_action_reported()
        if is_hvac_compressor_active(old_action) and not is_hvac_compressor_active(new_action):
            self._last_compressor_stop_ts = dt_util.now().timestamp()
        if is_hvac_compressor_active(new_action) and not is_hvac_compressor_active(old_action):
            self._last_compressor_start_ts = dt_util.now().timestamp()
        # the blower period now starting is linked to the stop just before it (kept for the whole period)
        if new_action == "fan" and old_action != "fan":
            self._overrun_fan_linked = is_hvac_compressor_active(old_action) or self._blower_overrun_recent()
        elif new_action != "fan":
            self._overrun_fan_linked = False

    async def _fan_reconcile_347(
        self,
        fan_mode_attr: str,
        hvac_action_attr: str,
        *,
        recent_hvac_session_ended: bool,
        thermostat_blower_phase: bool,
    ) -> None:
        """The #347 reconcile of a thermostat blower CA does not own (adopt as nat-vent, turn off, or observe)."""
        await decide(
            self,
            self.automation_engine.reconcile_fan_on_startup,
            indoor=self._get_indoor_temp(),
            outdoor=self._last_outdoor_temp,
            # Issue #423: this is the exact site that could misfire on a WHF config —
            # hvac_action transitioning to "fan" is a thermostat-internal event unrelated
            # to a physically separate whole-house fan. Archetype-aware derivation checks
            # the real fan entity's state instead of assuming this transition means it.
            thermostat_fan_running=self._derive_thermostat_fan_running_for_reconcile(
                fan_mode_attr=fan_mode_attr, hvac_action_attr=hvac_action_attr
            ),
            any_sensor_open=self._any_sensor_open(),
            trigger="thermostat_state_change",
            recent_hvac_session_ended=recent_hvac_session_ended,
            # only when set, so the ordinary call is unchanged
            **({"thermostat_blower_phase": True} if thermostat_blower_phase else {}),
        )

    def _defer_fan_reconcile_for_lead_in(self, fan_start_ts: float) -> None:
        """Re-check an unowned ``idle -> fan`` after BLOWER_LEAD_IN_DEFER_S (Issue #1535), heat and cool alike."""

        async def _later(_now: Any) -> None:
            self._lead_in_recheck_cancel = None
            if getattr(self, "_shut_down", False) is True:
                return
            started = getattr(self, "_last_compressor_start_ts", None)
            if isinstance(started, int | float) and started >= fan_start_ts - 1.0:
                _LOGGER.info("The thermostat's fan was the blower's lead-in before a run: not adopted (Issue #1535)")
                return
            state = self.hass.states.get(self._control_climate_entity())
            ae = self.automation_engine
            if (
                state is None
                or str(state.attributes.get("hvac_action", "")).lower() != "fan"
                or ae._fan_active
                or ae._natural_vent_active
                or ae._fan_override_active
                or ae._fan_command_pending
                or self._is_recent_fan_command(threshold_seconds=30.0)
            ):
                return
            await self._fan_reconcile_347(
                str(state.attributes.get("fan_mode", "")),
                "fan",
                recent_hvac_session_ended=False,
                thermostat_blower_phase=False,
            )

        prev = getattr(self, "_lead_in_recheck_cancel", None)
        if prev is not None:  # a newer fan start replaces the pending re-check
            with contextlib.suppress(Exception):
                prev()
        try:
            self._lead_in_recheck_cancel = _call_later(self, BLOWER_LEAD_IN_DEFER_S, self._zone_scoped(_later))
        except Exception:  # noqa: BLE001 - a scheduling problem must never break the listener
            self._lead_in_recheck_cancel = None
            _LOGGER.debug("lead-in fan re-check not scheduled", exc_info=True)

    def _ca_command_in_flight(self) -> bool:
        """A CA thermostat/fan command is in flight: pending flags, or a mode/setpoint command under 3 s ago."""
        ae = self.automation_engine
        return bool(
            ae._hvac_command_pending
            or ae._fan_command_pending
            or ae._temp_command_pending
            or self._is_recent_hvac_command()
        )

    def _supersede_thermostat_override(
        self,
        old_mode: str,
        new_mode: str,
        *,
        source: str = "normal",
        old_setpoint_f: float | None = None,
        new_setpoint_f: float | None = None,
    ) -> None:
        """Fix D (#282): the occupant changed the thermostat during an override -- supersede it, re-detect.

        A different mode (#201/#1216), or a new setpoint in the override's own mode (``source="setpoint"``, Issue
        #1712): either way it is the occupant's newest action and gets its own confirmation and its own hold.
        """
        ae = self.automation_engine
        if source == "setpoint":
            _LOGGER.info(
                "New setpoint during active override grace: %s -> %s F (mode=%s) — restarting (Issue #1712)",
                old_setpoint_f,
                new_setpoint_f,
                new_mode,
            )
        else:
            _LOGGER.info(
                "New mode change during active override grace: %s → was overriding %s — restarting",
                new_mode,
                ae._manual_override_mode,
            )
        # Issue #664: this is the real production trigger for OVERRIDE_SUPERSEDED,
        # not OVERRIDE_CANCELLED — clear_manual_override() here never calls
        # _cancel_grace_timers() (Issue #282's "Fix D" deliberately leaves the
        # still-running grace protecting the NEW override handle_manual_override()
        # is about to (re)detect below), unlike cancel_override()'s real
        # OVERRIDE_CANCELLED behavior which clears both confirm AND grace. Feeding
        # this as OVERRIDE_CANCELLED (as Issue #647 originally did, shadow-only)
        # would have made an authoritative FSM wrongly force grace to NONE here.
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        decide_sync(
            self,
            ae._replace_thermostat_override,
            reason="new_override_during_grace",
            fsm_kind=_OGFEventKind.OVERRIDE_SUPERSEDED,
            clear_fan=False,
        )
        decide_sync(
            self,
            ae.handle_manual_override,
            source=source,
            old_mode=old_mode,
            new_mode=new_mode,
            classification_mode=(self._current_classification.hvac_mode if self._current_classification else None),
            old_setpoint_f=old_setpoint_f,
            new_setpoint_f=new_setpoint_f,
        )

    def _ca_fan_command_in_flight(self) -> bool:
        """A CA fan command is in flight or under 30 s old: a thermostat side effect of it cannot be told apart."""
        return bool(self.automation_engine._fan_command_pending or self._is_recent_fan_command(threshold_seconds=30.0))

    def _note_dropped_change(self, event: Any, old_state: Any, new_state: Any, keys: Iterable[str]) -> None:
        """Issues #1603/#1612/#1613: an occupant change the in-flight-command guards dropped is judged again later.

        ``keys`` are what the detector dropped: ``"state"`` (the mode) or attribute names (setpoint attributes,
        ``fan_mode``). Only the guards dropped it (each detector already ruled out CA's own echo first). A mode of
        ``fan_only`` is never re-judged: CA never writes it, so it may be a thermostat's side effect of CA's own fan
        command. Drops merge (the first pre-drop value is kept); one re-check runs ``DROPPED_CHANGE_RECHECK_S`` later.
        """
        attempt = int(getattr(event, "recheck_attempt", 0)) + 1
        drop = getattr(self, "_dropped_change", None)
        if drop is None:
            drop = {"before": {}, "after": {}, "context": getattr(event, "context", None)}
        for key in keys:
            after = _state_value(new_state, key)
            if key == "state" and after == "fan_only":
                _LOGGER.debug("Mode change to fan_only during a CA command not re-checked: may be its side effect")
                continue
            drop["before"].setdefault(key, _state_value(old_state, key))
            drop["after"][key] = after
        if not drop["after"]:
            return
        if attempt > DROPPED_CHANGE_RECHECK_MAX_ATTEMPTS:
            _LOGGER.warning(
                "Thermostat change %s not re-checked: Climate Advisor commands kept the guard set (Issue #1603)",
                drop["after"],
            )
            self._dropped_change = None
            return
        drop["attempt"] = attempt
        self._dropped_change = drop
        prev = getattr(self, "_dropped_change_recheck_cancel", None)
        if prev is not None:
            with contextlib.suppress(Exception):
                prev()
        try:
            self._dropped_change_recheck_cancel = _call_later(
                self, DROPPED_CHANGE_RECHECK_S, self._zone_scoped(self._async_recheck_dropped_change)
            )
        except Exception:  # noqa: BLE001 - a scheduling problem must never break the listener
            self._dropped_change_recheck_cancel = None
            _LOGGER.debug("dropped thermostat-change re-check not scheduled", exc_info=True)

    async def _async_recheck_dropped_change(self, _now: Any = None) -> None:
        """Re-run the SAME thermostat-change detection for what is still showing of a dropped change.

        The synthetic event is the live state with only the dropped keys set back to their pre-drop values in
        ``old_state``; a key no longer showing its dropped value (a later change, an echo of a later CA write
        included, was judged by the listener itself) is left out. Bookkeeping that belongs to the real event
        (promise reading, equipment/runtime edges, swing and observation samples) is not repeated.
        """
        self._dropped_change_recheck_cancel = None
        drop, self._dropped_change = getattr(self, "_dropped_change", None), None
        if drop is None or getattr(self, "_shut_down", False) is True:
            return
        live = self.hass.states.get(self._control_climate_entity())
        if live is None:
            return
        keys = [k for k, v in drop["after"].items() if _state_value(live, k) == v and drop["before"][k] != v]
        if not keys:
            return
        old_value = {k: drop["before"][k] for k in keys}
        old_attrs = {**live.attributes, **{k: v for k, v in old_value.items() if k != "state"}}
        old = _RecheckState(old_value.get("state", live.state), old_attrs)
        new = _RecheckState(live.state, dict(live.attributes))
        _LOGGER.info("Re-checking a thermostat change that landed during a CA command: %s (Issue #1603)", keys)
        await self._async_thermostat_changed(
            _RecheckEvent({"old_state": old, "new_state": new}, drop["context"], drop["attempt"]), recheck=True
        )

    def _fan_is_blower_only(self, action: str | None, hvac_mode: str | None = None) -> bool:
        """``hvac_action`` ``fan`` in a heating or cooling mode (heat, cool, heat_cool, auto): the blower alone, never
        a run (owner decision 2026-11-13). False for any other action, in ``fan_only`` mode (the fan_only session, #912)
        and for an off / unavailable / unknown mode."""
        return str(action or "").lower() == "fan" and str(hvac_mode or "") in ("heat", "cool", "heat_cool", "auto")

    def _thermostat_has_reported_runs(self) -> bool:
        """This climate entity has reported heating/cooling (so a run can follow its fan lead-in, Issue #1535)."""
        watch = getattr(self, "_hvac_report_watch", None) or {}
        return bool(watch.get("ever_reported")) and watch.get("entity") == (getattr(self, "config", None) or {}).get(
            "climate_entity"
        )

    def _note_hvac_action_reported(self) -> None:
        """The thermostat reported heating/cooling: it is not a thermostat that never does."""
        entity = (getattr(self, "config", None) or {}).get("climate_entity")
        self._hvac_report_watch = {"entity": entity, "unreported_s": 0.0, "ever_reported": True}

    def _tick_hvac_action_watch(self) -> None:
        """5-minute tick: count the time a thermostat that has NEVER reported heating/cooling spends in a heating or
        cooling mode. Once this climate entity has reported a run it is never counted again (verification 2026-11-13:
        idle time of a reporting thermostat during a mild spell or a vacation raised a false notice)."""
        entity = self.config.get("climate_entity")
        state = self.hass.states.get(entity) if entity else None
        now = dt_util.now().timestamp()
        watch = dict(getattr(self, "_hvac_report_watch", None) or {})
        if watch.get("entity") != entity:
            watch = {"entity": entity, "unreported_s": 0.0, "ever_reported": False}
        last = watch.get("last_ts")
        watch["last_ts"] = now
        if state is not None and is_hvac_compressor_active(state.attributes.get("hvac_action", "")):
            watch.update(unreported_s=0.0, ever_reported=True)
        elif watch.get("ever_reported"):
            pass  # this thermostat reports its runs: idle time in a heating mode (a mild spell) is not "unreported"
        elif state is not None and state.state in ("heat", "cool", "heat_cool", "auto") and isinstance(last, float):
            watch["unreported_s"] = float(watch.get("unreported_s") or 0.0) + max(0.0, min(now - last, 900.0))
        self._hvac_report_watch = watch

    def _fan_profile(self) -> FanProfile:
        """Issue #1556/#1566: what each of the live thermostat's fan modes does -- learned evidence over the name guess.

        The one source every fan_mode read and write uses (the engine reaches it through ``_fan_profile_provider``).
        """
        entity = (getattr(self, "config", None) or {}).get("climate_entity")
        if self.sources.router is not None:
            entity = self._control_climate_entity()  # Issue #1546: fan writes go to the source in use
        hass = getattr(self, "hass", None)
        state = hass.states.get(entity) if hass is not None and entity else None
        return live_fan_profile(getattr(self, "_thermostat_profiles", None), state)

    def _thermostat_identity(self, entity: str) -> ThermostatIdentity:
        """Issue #1568: the configured thermostat's fingerprint -- its device registry entry, else its entity id.

        A replaced thermostat is a new device (a new profile); the same device keeps its profile across a restart,
        an update and a renamed entity. Read-only registry lookups; any failure falls back to the entity id.
        """
        try:
            entry = er.async_get(self.hass).async_get(entity)
            device_id = entry.device_id if entry is not None else None
            if isinstance(device_id, str) and device_id:
                device = dr.async_get(self.hass).async_get(device_id)
                manufacturer = getattr(device, "manufacturer", None) if device is not None else None
                model = getattr(device, "model", None) if device is not None else None
                return ThermostatIdentity(
                    f"device:{device_id}",
                    manufacturer if isinstance(manufacturer, str) else None,
                    model if isinstance(model, str) else None,
                )
        except Exception:  # noqa: BLE001 - a registry hiccup must not stop learning; the entity id still identifies it
            _LOGGER.debug("Thermostat identity: registry lookup failed for %s", entity, exc_info=True)
        return ThermostatIdentity(f"entity:{entity}")

    def _tick_thermostat_profile(self) -> None:
        """5-minute tick (Issues #1566-#1568): learn what each fan mode does from the thermostat's own reports.

        1. Select the configured thermostat's profile by fingerprint (a swapped device starts fresh and the old one
           is archived; a device seen before is restored; a changed mode list keeps evidence for unchanged modes).
        2. Add the minutes since the last tick to the current fan mode's evidence when ``hvac_action`` reads
           ``fan`` or ``idle`` (heating/cooling carries no fan-mode evidence). Nothing is inferred from temperatures.
        3. Log the profile once whenever a role, a sent value or a problem changes (INFO), and a WARNING while no
           safe fan-off value exists.
        """
        entity: str | None = self.config.get("climate_entity")
        router = self.sources.router
        if router is not None:
            entity = (
                self._control_climate_entity()
            )  # Issue #1546: the profile of the source in use (each device its own)
        state = self.hass.states.get(entity) if entity else None
        if not entity or state is None or state.state in ("unavailable", "unknown"):  # no entity -> no state
            self._thermostat_profile_last_ts = None  # no reading: do not credit the gap to any mode
            return
        store = self._thermostat_profiles
        now = dt_util.now()
        attrs = state.attributes
        fan_modes = attrs.get("fan_modes") if isinstance(attrs.get("fan_modes"), (list, tuple)) else None
        identity = self._thermostat_identity(entity)
        previous = store.active
        change = store.select(identity, fan_modes, now.isoformat())
        if change.kind == "new":
            _LOGGER.info("Thermostat profile started: device=%s fan_modes=%s", identity.label, list(fan_modes or []))
        elif (
            change.kind in ("swapped", "restored")
            and router is not None
            and previous is not None
            and previous.identity.label in {self._thermostat_identity(e).label for e in router.sources}
        ):
            # Issue #1546: the other heat source took over; each keeps its own profile (not a replaced thermostat)
            _LOGGER.info("Thermostat profile: heat source in use is now device=%s", identity.label)
        elif change.kind in ("swapped", "restored"):
            _LOGGER.warning(
                "Thermostat changed: device=%s (was %s) -- %s; fan_modes=%s",
                identity.label,
                previous.identity.label if previous else "unknown device",
                "restored the profile learned for it earlier" if change.kind == "restored" else "learning it fresh",
                list(fan_modes or []),
            )
        if change.added or change.removed:
            _LOGGER.info(
                "Thermostat fan modes changed: device=%s added=%s removed=%s -- evidence kept for unchanged modes",
                identity.label,
                list(change.added),
                list(change.removed),
            )
        action = attrs.get("hvac_action")
        if action not in (None, "") and store.note_reports_hvac_action():
            _LOGGER.info("Thermostat reports hvac_action: device=%s -- fan modes can be learned", identity.label)
        if str(action).strip().lower() == "fan" and store.note_reports_fan():
            _LOGGER.info("Thermostat reports its blower (hvac_action=fan): device=%s", identity.label)
        # Issue #1566 review H2: in fan_only/dry the system itself runs the blower, whatever the fan mode says.
        kind = evidence_kind(action) if state.state not in ("fan_only", "dry") else None
        last = self._thermostat_profile_last_ts
        self._thermostat_profile_last_ts = now.timestamp()
        if kind is not None and isinstance(last, float):
            store.record(attrs.get("fan_mode"), fan=kind, minutes=max(0.0, min(now.timestamp() - last, 900.0)) / 60.0)
        profile = self.thermostat_profile(identity)
        signature = profile.signature()
        if signature != self._thermostat_profile_logged:
            self._thermostat_profile_logged = signature
            _LOGGER.info("Thermostat profile: %s", profile.describe())
            if profile.fan.modes and profile.fan.off_value is None:
                _LOGGER.warning(
                    "Fan control held back: no fan mode on this thermostat is known to leave the blower idle "
                    "(device=%s fan_modes=%s) -- Climate Advisor will not send a fan-off command it cannot trust",
                    identity.label,
                    list(profile.fan.modes),
                )

    def thermostat_profile(self, identity: ThermostatIdentity | None = None) -> ThermostatProfile:
        """Issue #1569: the configured thermostat in one object -- identity, learned fan roles, declared capabilities
        (through the engine's single accessor) and whether it has reported heating/cooling."""
        if identity is None:
            active = self._thermostat_profiles.active
            entity_identity = ThermostatIdentity(f"entity:{self.config.get('climate_entity')}")
            identity = active.identity if active is not None else entity_identity
        return ThermostatProfile(
            identity=identity,
            fan=self._fan_profile(),
            capabilities=self.automation_engine._get_thermostat_capabilities(),
            reports_runs=self._thermostat_has_reported_runs(),
        )

    def thermostat_profile_diagnostics(self) -> dict[str, Any]:
        """Issue #1566: the live profile with its evidence, plus the archived thermostats, for diagnostics."""
        out = self.thermostat_profile().as_dict()
        out["archived_devices"] = [
            {
                "device": a.identity.label,
                "fan_modes": list(a.fan_modes),
                "last_seen": a.last_seen,
            }
            for a in self._thermostat_profiles.archived()
        ]
        return out

    def thermostat_action_notice(
        self, decisions: str | None = None, engine_learning: str | None = None
    ) -> dict[str, Any] | None:
        """Occupant notice for a thermostat that has never reported when it heats or cools, or None (owner 2026-11-13).

        Shown once this climate entity, never having reported ``heating``/``cooling``, has spent
        THERMOSTAT_NO_ACTION_NOTICE_S (3 days) in a heating/cooling mode; never for an entity that has reported a run.
        Climate Advisor then measures no runtime and learns no heating/cooling rate from it; the notice names what the
        decisions use instead: ``decisions`` (the primary engine in control when it is not v3), the defaults while
        ``engine_learning`` (a primary engine that is not ready yet: the decisions use the blank default model), else
        the rates learned before or the defaults."""
        watch = getattr(self, "_hvac_report_watch", None) or {}
        if watch.get("entity") != self.config.get("climate_entity") or watch.get("ever_reported"):
            return None
        if float(watch.get("unreported_s") or 0.0) < THERMOSTAT_NO_ACTION_NOTICE_S:
            return None
        cache = getattr(getattr(getattr(self, "learning", None), "_state", None), "thermal_model_cache", None)
        cache = cache if isinstance(cache, dict) else {}
        rate_prior = cache.get("rate_prior")
        rp: dict[str, Any] = rate_prior if isinstance(rate_prior, dict) else {}
        learned = any(
            isinstance(rp.get(f"k_active_{m}"), dict) or (cache.get(f"observation_count_{m}") or 0) > 0
            for m in ("heat", "cool")
        )
        if decisions:
            in_use = str(decisions)
            use = i18n.Msg("status.thermostat_notice.use_engine", engine=str(decisions))
        elif engine_learning:
            in_use = "default"
            use = i18n.Msg("status.thermostat_notice.use_defaults_learning", engine=str(engine_learning))
        elif learned:
            in_use = "learned"
            use = i18n.Msg("status.thermostat_notice.use_learned")
        else:
            in_use = "default"
            use = i18n.Msg("status.thermostat_notice.use_defaults")
        msg = i18n.Msg("status.thermostat_notice.text", use=use)
        # English text: this row also feeds the AI context (D9); ``text_msg`` is what a surface renders in the
        # viewer's language.
        return {"rate_in_use": in_use, "ever_reported": False, "text": i18n.render_en(msg), "text_msg": msg.to_wire()}

    def _blower_overrun_recent(self) -> bool:
        """The burner/compressor stopped within ``BLOWER_OVERRUN_LINK_S``: a ``fan`` now is the run's overrun."""
        ts = getattr(self, "_last_compressor_stop_ts", None)
        if not isinstance(ts, int | float) or isinstance(ts, bool):
            return False
        return 0.0 <= dt_util.now().timestamp() - float(ts) <= BLOWER_OVERRUN_LINK_S

    def _thermostat_session_still_running(self) -> bool:
        """Whether the thermostat's current state shows the tracked session running (Issue #1241).

        Applies the session-edge rule of ``_async_thermostat_changed`` to the live state, so a session
        is kept only when an edge with this state on both sides would keep it running. An unreadable
        thermostat counts as not running.
        """
        _owner = getattr(self, "_hvac_session_entity", None)  # Issue #1546: the source whose run the session is
        state = self.hass.states.get(
            _owner if _owner and self.sources.router is not None else self._control_climate_entity()
        )
        if state is None:
            return False
        ae = self.automation_engine
        return thermostat_reports_running(
            state.state,
            str(state.attributes.get("hvac_action", "")).lower(),
            ca_ventilating=bool(ae._fan_active or ae._natural_vent_active),
        )

    async def _async_end_of_day(self, now: datetime) -> None:
        """Finalize the day's record and reset for tomorrow."""
        if self._today_record:
            # Compute avg indoor temp from history
            if self._indoor_temp_history:
                self._today_record.avg_indoor_temp = round(
                    sum(t for _, t in self._indoor_temp_history) / len(self._indoor_temp_history),
                    1,
                )
            # Capture observed outdoor high/low for weather bias learning
            if self.config.get("learning_enabled", True) and self._outdoor_temp_history:
                observed_temps = [t for _, t in self._outdoor_temp_history]
                self._today_record.observed_high_f = round(max(observed_temps), 1)
                self._today_record.observed_low_f = round(min(observed_temps), 1)
            # Flush any accumulated runtime for whichever session mode is active.
            # Issue #912: previously an unconditional _flush_hvac_runtime() call, which
            # only ever wrote hvac_runtime_minutes — a fan_only session spanning the
            # day rollover would silently lose its tail. _flush_runtime_for_mode() is a
            # strict superset: for heat/cool it does exactly what _flush_hvac_runtime()
            # did, and additionally flushes fan_only's own counter when that's the
            # active mode. No-ops safely if no session is active.
            self._flush_runtime_for_mode(self._hvac_session_mode)
            if self.runtime_today is not None:
                self.runtime_today.step_fan()  # Issue #2066
            # Watchdog: if HVAC ran significantly but no thermal observations were recorded, warn
            if self._today_record.hvac_runtime_minutes > 30.0 and self._today_record.thermal_session_count == 0:
                # Issue #1775: the heating/cooling cycle path logs "Thermal HVAC cycle excluded" (one line per
                # cycle, with its reason); name the reasons of today's cycles instead of an unrelated log line.
                _excl = self.cycles.exclusions_for_day(self._today_record.date)
                _excl_txt = ", ".join(f"{c} x{n}" for c, n in sorted(_excl.items(), key=lambda kv: (-kv[1], kv[0])))
                # Issue #1532: when EVERY exclusion today is structural (the sensor's resolution or the runs' length
                # cannot identify a rate) nothing is broken and it repeats every night, so say so, warn on the first
                # such day of this run only, then log at INFO. Any other reason, or none recorded, stays a WARNING.
                if _excl and all(c in _STRUCTURAL_CYCLE_REASONS for c in _excl):
                    _structural_fmt = (
                        "Thermal learning watchdog: %.1f min HVAC runtime today but zero thermal observations"
                        " recorded; every cycle excluded today is structural, not a fault (%s): the thermostat's"
                        " sensor resolution or the length of the runs cannot identify a rate. %s"
                    )
                    _first = not self._structural_watchdog_warned
                    self._structural_watchdog_warned = True
                    _LOGGER.log(
                        logging.WARNING if _first else logging.INFO,
                        _structural_fmt,
                        self._today_record.hvac_runtime_minutes,
                        _excl_txt,
                        "Warned once; later days of this run log this at INFO." if _first else "Logged at INFO.",
                    )
                else:
                    _LOGGER.warning(
                        "Thermal learning watchdog: %.1f min HVAC runtime today but zero thermal"
                        " observations recorded; cycles excluded today: %s — see the 'Thermal HVAC cycle excluded'"
                        " lines in the HA log for each cycle's reason",
                        self._today_record.hvac_runtime_minutes,
                        _excl_txt or "none recorded",
                    )
                self._emit_event(
                    "thermal_learning_no_observations",
                    {
                        "cycle_exclusions": _excl,
                        "hvac_runtime_minutes": round(self._today_record.hvac_runtime_minutes, 1),
                        "thermostat_fan_only_runtime_minutes": round(
                            self._today_record.thermostat_fan_only_runtime_minutes, 1
                        ),
                        "thermal_session_count": self._today_record.thermal_session_count,
                    },
                )
            self._apply_estimated_cost(self._today_record)
            self.learning.record_day(self._today_record)
            await self._executor_job(self.learning.save_state)
            _LOGGER.info("Day record saved for learning")

        self._today_record = None
        self._briefing_sent_today = False
        self._briefing_day_type = None
        self._briefing_today_high = None
        self._briefing_windows_recommended = None
        self._briefing_nat_vent_cutoff = None
        self._briefing_nat_vent_cutoff_reason = None
        self._briefing_evening_open_time = None
        self._briefing_tou_bank = None
        self._briefing_humid_blocking = None
        self._briefing_outdoor_air_blocking = None
        # Issue #1241: a session still running at 23:59 carries over. The flush above already credited
        # today's part and reset its timer to now, so the rest lands in tomorrow's record (and the live
        # getters keep counting). Clearing it here dropped every post-rollover minute. The clear was also
        # the only daily bound on a session whose off-edge was missed, so keep that: drop the session
        # unless the thermostat still reports it running by the same rule the session edges use.
        if self._hvac_session_mode is not None and not self._thermostat_session_still_running():
            _LOGGER.info(
                "Day rollover: thermostat no longer reports the %s session running; ending it (Issue #1241)",
                self._hvac_session_mode,
            )
            self._hvac_session_mode = None
            self._hvac_session_entity = None
        if self._hvac_session_mode is None:
            self._hvac_on_since = None
            self._thermostat_fan_only_on_since = None
        self._last_violation_check = None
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

        # Reset pre-cool state for the new day -- except a pre-cool decided for the night now starting (Issue #1378).
        # Its trigger is usually after midnight (wake - 4 h); cancelling it here and re-deciding on the new day's
        # classification judged the night on the day AFTER the one it banks for, so a warm day before a hot one
        # lost its overnight pre-cool. Kept, the 00:00 cycle does not schedule a second one for the same night.
        _decided = getattr(self, "_pre_cool_decided", None)
        if isinstance(_decided, tuple) and _decided[0] > dt_util.as_local(dt_util.now()).date():
            _LOGGER.info(
                "Day reset: keeping the pre-cool decided for the night ending %s (Issue #1378)",
                _decided[0].isoformat(),
            )
        else:
            self._cancel_pre_cool_trigger()
            self._pre_cool_trigger_scheduled = False
            self._pre_cool_status = None
            self._pre_cool_trigger_dt = None
            self._pre_cool_target = None
            self._pre_cool_decided = None

        await self._async_save_state()

    @_whf_safety_after_event(_whf_after_sensor_event)
    async def _async_door_window_changed(self, event: Event) -> None:
        """Handle a door/window sensor state change with debounce."""
        entity_id = event.data.get("entity_id", "")
        new_state = event.data.get("new_state")
        if not new_state:
            return

        # Issue #1215: a promise reading at the transition, so a sealed-house run (P9) ends where the window opened.
        self.watch.record_reading()
        self.cycles.flags()  # Issue #1512: windows are an exclusion flag on the open cycles

        # Issue #489: refresh immediately on every raw transition (open or closed) so
        # contact_status/contact_sensors reflect live sensor state right away. It does not
        # affect the debounce below, which still exclusively gates the HVAC pause/resume and
        # nat-vent decision. It is NOT display-only: the refresh runs the regular cycle
        # (apply_classification -> band apply), which writes the comfort setpoint through the
        # single setpoint path -- with the remote-sensor offset HELD while the sensor is inside
        # its debounce (Issue #1194 b, FREEZE).
        self.hass.async_create_task(self.async_request_refresh())

        # Issue #1181: remember the last REAL reading (old state first, so a missed earlier event still
        # leaves the right record). A sensor that goes dark keeps this record; it is what lets a pause the
        # sensor caused outlive the outage. Persisted so a restart during the outage keeps it.
        _record_changed = self._record_sensor_reading(entity_id, event.data.get("old_state"))
        _record_changed = self._record_sensor_reading(entity_id, new_state) or _record_changed
        if _record_changed:
            await self._async_save_state()

        if self._is_sensor_open(entity_id):
            # Issue #645: a group/helper sensor re-reporting "on" after being unavailable
            # (e.g. re-registering during an HA restart/integration reload) is not a genuine
            # door-open event — the physical state never changed, HA's state machine just
            # stamped a fresh last_changed on the unavailable->on transition. Starting a
            # normal debounce timer here would treat a window that's been open for hours the
            # same as a window that just opened, silently re-arming the ~10-minute debounce
            # protection on every restart. Record the blip's last_changed so
            # _sensor_debounce_pending() can exclude it, and skip debounce entirely — a
            # genuinely brand-new sensor (never seen this session) has no _door_open_timers
            # entry either way, so live guards (_apply_comfort_band(), etc.) still see it as
            # open via _any_monitored_sensor_open(); nothing here weakens that.
            # old_state is deliberately NOT treated as a blip when None — HA's state-changed
            # listener only fires with old_state=None when the entity had no prior state at
            # all (not the case for an already-registered sensor waking from unavailable),
            # and treating it as a blip would risk silently skipping debounce on a genuine
            # first-ever open in some other, more exotic startup ordering.
            old_state = event.data.get("old_state")
            if is_availability_recovery(old_state):
                if new_state.last_changed is not None:
                    self._sensor_reconnect_blip_last_changed[entity_id] = new_state.last_changed
                _LOGGER.info(
                    "Contact sensor reconnected while open: %s (was %s) — not a genuine open event, skipping debounce",
                    entity_id,
                    old_state.state if old_state else "none",
                )
                return

            # Sensor transitioned to open — start debounce timer if not already running
            if entity_id in self._door_open_timers:
                return  # Timer already pending for this sensor

            debounce_sec = self.config.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS)
            _expiry_time = instant_after(debounce_sec)
            _expiry_iso = _expiry_time.isoformat()
            self._door_open_timer_expiry[entity_id] = _expiry_iso
            _LOGGER.info(
                "Contact sensor opened: %s — debounce started (%ds), nat vent eval at %s",
                entity_id,
                debounce_sec,
                dt_util.as_local(_expiry_time).strftime("%H:%M:%S"),
            )

            @callback
            def _debounce_expired(_now: Any, eid: str = entity_id) -> None:
                """Debounce period elapsed — schedule async check."""

                async def _do_debounce() -> None:
                    self._door_open_timers.pop(eid, None)
                    self._door_open_timer_expiry.pop(eid, None)
                    if self._is_sensor_open(eid):
                        c = self._current_classification
                        _LOGGER.info(
                            "Debounce expired for %s — evaluating nat vent conditions "
                            "(classification=%s, hvac_mode=%s, windows_recommended=%s)",
                            eid,
                            c.day_type if c else "none",
                            c.hvac_mode if c else "none",
                            c.windows_recommended if c else False,
                        )
                        await decide(self, self.automation_engine.handle_door_window_open, eid)
                        # Trigger coordinator refresh so sensor entities reflect post-evaluation state
                        self.hass.async_create_task(self.async_request_refresh())
                        if self._today_record:
                            self._today_record.door_window_pause_events += 1
                            sensor_key = eid.split(".")[-1]
                            self._today_record.door_pause_by_sensor[sensor_key] = (
                                self._today_record.door_pause_by_sensor.get(sensor_key, 0) + 1
                            )

                            # Track window compliance — credit any open during a windows-recommended day
                            c = self._current_classification
                            if c and c.windows_recommended and not self._today_record.windows_opened:
                                self._today_record.windows_recommended = True  # credit and denominator agree (O5)
                                self._today_record.windows_opened = True
                                self._today_record.window_open_actual_time = dt_util.now().isoformat()

                            # Always track physical window opens (independent of recommendations)
                            if not self._today_record.windows_physically_opened:
                                self._today_record.windows_physically_opened = True
                                self._today_record.window_physical_open_time = dt_util.now().isoformat()

                            await self._async_save_state()

                self.hass.async_create_task(_do_debounce())

            cancel = _call_later(self, debounce_sec, self._zone_scoped_sync(_debounce_expired))
            self._door_open_timers[entity_id] = cancel
        else:
            # Sensor transitioned to closed — cancel any pending debounce timer
            cancel = self._door_open_timers.pop(entity_id, None)
            self._door_open_timer_expiry.pop(entity_id, None)
            self._sensor_reconnect_blip_last_changed.pop(entity_id, None)
            if cancel:
                cancel()
                _LOGGER.info("Contact sensor closed: %s — debounce cancelled", entity_id)

            # Issue #1048 change 19: a closed->closed (or unavailable->closed) re-report
            # carries no information. After an HA restart every contact sensor re-registers
            # and fires one of these, which flooded the Activity Log with ~48 identical
            # "all sensors closed" rows. Skip only when nothing could need clearing: the
            # prior state exists and was not open, the engine is not paused by a door (a
            # persisted pause must still clear after a restart), nat-vent is inactive and no
            # fan session is live (handle_all_doors_windows_closed() also ends those).
            # old_state=None (no prior state at all) always proceeds.
            _old_state = event.data.get("old_state")
            _engine = self.automation_engine
            if (
                _old_state is not None
                and not self._state_is_open(_old_state)
                and not _engine._paused_by_door
                and not _engine._natural_vent_active
                and not _engine._fan_active
                and not _engine._fan_override_active
            ):
                _LOGGER.debug(
                    "Contact sensor closed re-report skipped: %s (was %s) — nothing paused or ventilating",
                    entity_id,
                    getattr(_old_state, "state", "none"),
                )
                return

            # Check if ALL monitored sensors are now closed. Issue #1181: a sensor that is dark after last
            # reading OPEN is not closed -- it holds the pause until it reports again (owner decision D1).
            all_closed = not self._any_sensor_holding_open()
            if not all_closed and self._sensor_real_reading(new_state) is None:
                _LOGGER.info(
                    "Contact sensor unreadable: %s (state=%r) — last real reading %s; any door/window pause it caused"
                    " holds until it reports again or the thermostat is changed",
                    entity_id,
                    getattr(new_state, "state", "none"),
                    self._sensor_last_readings().get(entity_id, "none"),
                )
            if all_closed:
                # Track window close time if we were tracking compliance
                if (
                    self._today_record
                    and self._today_record.windows_opened
                    and self._today_record.window_close_actual_time is None
                ):
                    self._today_record.window_close_actual_time = dt_util.now().isoformat()
                # Track physical close time (independent of recommendations)
                if (
                    self._today_record
                    and self._today_record.windows_physically_opened
                    and self._today_record.window_physical_close_time is None
                ):
                    self._today_record.window_physical_close_time = dt_util.now().isoformat()
                await decide(self, self.automation_engine.handle_all_doors_windows_closed)
                # Issue #489: post-decision refresh, mirroring the open path's
                # post-handle_door_window_open refresh above — covers the real-pause-
                # resume case (HVAC mode/temp restored, grace started), not just the
                # display-only case already handled by the top-of-function refresh.
                self.hass.async_create_task(self.async_request_refresh())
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

        Resolves indoor once via self._get_indoor_temp() — the sleep-aware resolver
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
        indoor = self._get_indoor_temp()
        # Issue #1983: a held backup thermostat may have to start (the room passed its limit); no-op without holds
        await self.sources.async_hold_check("temperature")
        if indoor is None:
            return
        # Issue #1037: indoor reads again — end any blind-fan episode. After a blind stop the
        # engine's backstop is cancelled, so this healthy-reading path is the only thing that
        # can notice the sensor returning. Synchronous no-op when no episode is live.
        self.automation_engine.note_indoor_available(indoor)
        if self.automation_engine._natural_vent_active:
            await decide(
                self, self.automation_engine.nat_vent_temperature_check, indoor, outdoor=self._last_outdoor_temp
            )
        if self.automation_engine._fan_active or self.automation_engine._natural_vent_active:
            await decide(
                self,
                self.automation_engine.fan_thermostat_check,
                indoor=indoor,
                outdoor=self._last_outdoor_temp,
                trigger="tick",
            )
        await decide(
            self,
            self.automation_engine.comfort_family_temperature_check,
            indoor,
            predicted_indoor=self.control_predicted_indoor(),
        )

    async def _on_sleep_indoor_temp_changed(self, event: Event) -> None:
        """Listener for ``sleep_indoor_temp_entity`` state changes (Issue #964).

        Registered only when a sleep-window indoor sensor is configured (see
        ``async_setup()``) — a plain async listener, same shape as
        ``_async_thermostat_changed()``, which ``async_track_state_change_event``
        awaits directly (no ``@callback`` needed; that's only required for a
        synchronous listener). Gated on ``sleep_sensor_counts()`` (the sleep window AND somebody home,
        Issue #1826) so a bedroom-sensor tick outside it — when it isn't the authoritative source and
        ``_get_indoor_temp()`` would resolve to the primary/hallway sensor anyway —
        doesn't trigger a pointless re-check; the hallway listener
        (``_async_thermostat_changed``) already covers that case.
        """
        self._refresh_indoor_sensor_health()  # Issue #1033: before the window gate so exit/recovery are seen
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
        await decide(self, self.automation_engine.remote_offset_check)

    async def _async_overcool_tick(self) -> None:
        """The one entry to the humid-overcool decision (Issue #1694): the 5-minute tick and every hvac_action change.

        Silent during the startup-coalescing window (a restart writes the normal setpoint; overcool is in memory only).
        """
        if getattr(self, "_shut_down", False) is True or self._startup_coalesce_active:
            return
        engine = getattr(self, "automation_engine", None)
        if engine is None or not callable(getattr(engine, "overcool_check", None)):
            return
        await decide(self, engine.overcool_check)

    async def _track_hvac_runtime_edges(self, old_state: Any, new_state: Any, *, entity: str | None = None) -> None:
        """HVAC runtime tracking via hvac_action (preferred) or mode: on/off/glide edges of the session.

        Starts/flushes the runtime timer and opens/ends the heat/cool thermal observation at the thermostat's
        real edges. Called by ``_async_thermostat_changed`` ahead of the startup-coalescing return (Issue #1286).
        """
        new_action = new_state.attributes.get("hvac_action", "").lower()
        old_action = old_state.attributes.get("hvac_action", "").lower()
        self._note_thermostat_action(
            old_action, new_action, entity=entity if entity is not None else getattr(new_state, "entity_id", None)
        )

        # Owner decision 2026-11-13 ("Never, remove it."): a heating or cooling run exists ONLY when the thermostat
        # reports hvac_action heating/cooling. The #93 mode fallback (a mode selected and hvac_action fan / missing
        # counted as running) and its #1240 refinement are superseded: a fan, a missing hvac_action or a selected
        # mode is never a run. The thermostat's fan_only session (#912) is unchanged: mode fan_only and not idle.
        was_running = is_session_running(old_state.state, old_action)
        is_running = is_session_running(new_state.state, new_action)
        # Issue #986: CA's own fan or natural ventilation is never the thermostat's fan_only session.
        if (
            is_running
            and not is_hvac_compressor_active(new_action)
            and (self.automation_engine._fan_active or self.automation_engine._natural_vent_active)
        ):
            is_running = False

        _LOGGER.info(
            "_async_thermostat_changed: hvac action=%s was_running=%s is_running=%s",
            new_action,
            was_running,
            is_running,
        )
        self.cycles.thermostat_event(old_state, new_state, was_running, is_running)  # Issue #1512
        # Issue #1546: one HVAC session at a time, owned by the source that started it; its runtime and thermal
        # observation end on that source's own edge. Another source's edges never start or end it.
        _entity = entity if entity is not None else getattr(new_state, "entity_id", None)
        _owner = getattr(self, "_hvac_session_entity", None)
        if _owner is not None and isinstance(_entity, str) and _entity != _owner and self.sources.router is not None:
            return

        if not was_running and is_running:
            # HVAC just turned on — determine session_mode from hvac_action or hvac_mode
            action = new_action
            if action == "heating":
                session_mode = "heat"
            elif action == "cooling":
                session_mode = "cool"
            elif new_state.state == "fan_only":
                session_mode = "fan_only"
            else:
                session_mode = None
            # Issue #912: store the resolved mode and start the correctly-scoped timer
            # via _RUNTIME_TRACKING, instead of unconditionally setting _hvac_on_since
            # (which blended fan_only runtime into hvac_runtime_minutes). Only heat/cool
            # start a thermal observation — a fan_only session is not compressor/burner
            # activity and must never be recorded as an OBS_TYPE_HVAC_COOL observation.
            self._hvac_session_mode = session_mode
            self._hvac_session_entity = _entity if isinstance(_entity, str) else None
            if session_mode in self._RUNTIME_TRACKING:
                self._start_runtime_timer(session_mode)
            # Issue #1234: a phantom session (mode change while hvac_action reads idle/off) never reaches
            # here since #1240 gates is_running on is_hvac_action_reported_idle, so it opens no observation
            # and no swing sample; the real hvac_action edge starts the observation.
            if session_mode in ("heat", "cool"):
                await self.observations.start_hvac(session_mode)
        elif was_running and not is_running:
            # HVAC just turned off — flush runtime (whichever mode was active) and end
            # active phase
            self._flush_runtime_for_mode(self._hvac_session_mode)
            for _hvac_ot in (OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL):
                self.observations.end_hvac(_hvac_ot)
            self._hvac_on_since = None
            self._thermostat_fan_only_on_since = None
            self._hvac_session_mode = None
            self._hvac_session_entity = None
            self._spawn(self._async_save_state())
        elif was_running and is_running and old_action != new_action:
            # heat_cool mode: hvac_action switched heating↔cooling mid-session
            if is_hvac_compressor_active(old_action) and is_hvac_compressor_active(new_action):
                _LOGGER.info(
                    "heat_cool mid-session switch %s → %s: abandoning current event",
                    old_action,
                    new_action,
                )
                for _hvac_ot in (OBS_TYPE_HVAC_HEAT, OBS_TYPE_HVAC_COOL):
                    self.observations.abandon(
                        _hvac_ot, "heat_cool mode switch mid-session", reason_code=REJECT_HVAC_MODE_SWITCH
                    )
                new_session_mode = "heat" if new_action == "heating" else "cool"
                self._glide_hvac_session_mode(new_session_mode)
                await self.observations.start_hvac(new_session_mode)
            elif (
                old_state.state != new_state.state
                and old_state.state in self._RUNTIME_TRACKING
                and new_state.state in self._RUNTIME_TRACKING
            ):
                # Issue #912: hvac_action distinguished old vs. new (e.g. "" vs. "fan")
                # but neither side is a running heat/cool action, so the inner branch
                # above didn't apply — this is a heat/cool <-> fan_only glide instead.
                self._glide_hvac_session_mode(new_state.state)
        elif (
            was_running
            and is_running
            and old_action == new_action
            and old_state.state != new_state.state
            and old_state.state in self._RUNTIME_TRACKING
            and new_state.state in self._RUNTIME_TRACKING
        ):
            # Issue #912: in-place mode change among tracked modes (heat/cool/fan_only)
            # where hvac_action gave no distinguishing signal at all on either side (both
            # sides fell back to state-based was_running/is_running detection above), so
            # no on/off edge was ever detected for this transition. Most common case: a
            # thermostat whose hvac_action doesn't reliably report during a post-heat-
            # cycle fan_only purge.
            self._glide_hvac_session_mode(new_state.state)

    @_whf_safety_after_event(_whf_after_thermostat_event)
    @_overcool_after_thermostat_event
    async def _async_thermostat_changed(self, event: Event, *, recheck: bool = False) -> None:
        """Track thermostat changes for learning (detect manual overrides).

        ``recheck``: the dropped-change re-check (Issue #1603) -- detection only, the real event's bookkeeping ran.
        """
        # Issue #1676: the recalibration watch sees the new reading before any learning, decision or evidence reads it.
        if not recheck:
            _old = event.data.get("old_state")
            self._observe_thermostat_recal(previous_action=_old.attributes.get("hvac_action") if _old else None)
        # Issue #1128: evidence first, before any early return below (sync, no I/O, never raises).
        if not recheck:
            self.watch.record_reading()
            self._linked_thermostat_changed(event)  # Issue #1986
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not new_state or not old_state:
            return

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

        # Issue #1048 change 9: remember when heating/cooling equipment was last seen active
        # (per direction) for the comfort stall alert. Before any early return so a short
        # cycle between two 30-min coordinator updates is never missed.
        if not recheck:  # Issue #1603: equipment facts of the real event, not repeated by the re-check
            self._note_equipment_activity(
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
            await self._track_hvac_runtime_edges(old_state, new_state, entity=event.data.get("entity_id"))

        # Bug 1 (Issue #321): Suppress override detection during startup coalescing window
        if self._suppress_during_startup_coalescing(f"thermostat override detection for {new_state.state}"):
            return

        # Issue #1033: climate_fallback zones have no indoor listener — feed the health funnel here.
        if self.config.get("indoor_temp_source", TEMP_SOURCE_CLIMATE_FALLBACK) == TEMP_SOURCE_CLIMATE_FALLBACK:
            self._refresh_indoor_sensor_health()

        # Bug 3 (Issue #321) / Issue #327 / Issue #858, consolidated by Issue #964:
        # per-temperature-tick re-evaluation of nat-vent cycling, thermostatic fan
        # backstop, and comfort-family FSM. All three used to independently decide
        # whether to fire off the same "did current_temperature change" dirty-check,
        # but only fan_thermostat_check() resolved the actual value through the
        # sleep-aware _get_indoor_temp() (which swaps to sleep_indoor_temp_entity
        # during the sleep window) — nat_vent_temperature_check() and
        # comfort_family_temperature_check() each read the raw climate-entity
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

        # Expected-state confirmation suppression: if thermostat is confirming an automation
        # command (same mode, within 2 minutes), this is not a user override.
        # Covers cloud-thermostat lag where _hvac_command_pending is already cleared by the time
        # the state-change event arrives (e.g. 3–30s for Ecobee/Nest cloud round-trips).
        _last_cmd_mode = self.automation_engine._last_commanded_hvac_mode
        _last_cmd_time = self.automation_engine._last_commanded_hvac_time
        # Single-setpoint only (Issue #301): the dual-setpoint heat_cool path is removed.
        # CA always sends one call with hvac_mode + single temperature; no _pending_setpoint_low/high.
        _is_expected_confirmation = (
            _last_cmd_mode is not None
            and _last_cmd_time is not None
            and new_state.state == _last_cmd_mode
            and seconds_since(_last_cmd_time, now=dt_util.now()) < 120  # Issue #1244: real time across DST
        )
        # Issue #1246: CA can send two mode writes inside the echo window (door-close restore, then a family flip);
        # a slow cloud thermostat reports the FIRST after the second was sent. Membership in the recent own-write
        # list, not equality with the last one. Only an actual mode change is an echo (and is consumed).
        _is_own_mode_echo = (
            old_state.state != new_state.state
            and self.automation_engine.recognise_own_mode_echo(new_state.state) is True  # `is True`: stub-safe
        )
        _is_expected_confirmation = _is_expected_confirmation or _is_own_mode_echo
        # Issue #1049: the thermostat waking from unavailable/unknown (often reporting Off or
        # stale attributes) is a reconnect, never an occupant action. Computed once; gates all
        # four override-detection sites below. No early return — other bookkeeping must run.
        _is_availability_recovery = is_availability_recovery(old_state)

        _mode_override_detected = False  # set by any of the mode-change override registrations below
        # Fix D (Issue #282) candidate: a real mode change, to a DIFFERENT mode than the active override's, that is not
        # CA's own command confirming/echoing. Whether a CA command is in flight decides now vs re-check (#1603).
        _supersede_candidate = (
            old_state.state != new_state.state
            and not is_unavailable_state(new_state.state)
            and not _is_availability_recovery
            and self.automation_engine._manual_override_active
            and new_state.state != self.automation_engine._manual_override_mode
            and not _is_expected_confirmation
        )

        # The plain mode-override candidate (no override active); the in-flight guard is applied at the branch.
        _normal_mode_candidate = bool(
            old_state.state != new_state.state
            and not is_unavailable_state(new_state.state)
            and not _is_availability_recovery
            and not self.automation_engine._manual_override_active
            and not _is_expected_confirmation
            and self._current_classification
            # Issue #618 investigation note: an earlier version of this fix flipped this
            # comparison to check classification.hvac_mode first. Reverted — the full test
            # suite caught test_heat_cool_override.py::test_heat_cool_to_cool_fires_override_
            # when_ca_commanded_heat_cool failing, which documents that comparing against
            # _last_commanded_hvac_mode (not classification.hvac_mode) was itself a deliberate
            # prior fix ("Bug C"): when CA is running heat_cool banding, its actual commanded
            # mode ("heat_cool") legitimately differs from classification's simplified
            # heat/cool/off recommendation, and a user switching away from heat_cool must still
            # be detected as a real override even though the new mode happens to match
            # classification. Flipping priority here silently reintroduced Bug C. The
            # 2026-08-10 incident's 14:20 "Manual override detected" was, on reflection,
            # correct: CA's last real command was genuinely "off" (from the WHF-suppression
            # bug fixed elsewhere in this issue), so a change away from that CA-issued state IS
            # a real, undirected deviation — PATH B's existing self-resolution (10-minute
            # confirm window, no grace started, "transient" notification) is the correct,
            # already-working handling for "turned out to match what CA wants anyway." See the
            # PR discussion for this issue for the full analysis.
            and new_state.state
            != ca_expected_mode(
                self.automation_engine._last_commanded_hvac_mode,
                self._current_classification.hvac_mode if self._current_classification else None,
            )
        )

        # Detect manual HVAC override during a door/window pause.
        # Note: we intentionally do NOT require old_state == "off" here.
        # The async _set_hvac_mode("off") service call may not have
        # propagated to HA's state machine yet when the user quickly
        # turns HVAC back on, so old_state could still be the pre-pause
        # mode (e.g. "cool"). The paused_by_door flag is authoritative.
        # We DO require old_state != new_state to skip attribute-only events
        # (e.g. hvac_action idle→cooling) where the HVAC mode didn't change.
        if (
            self.automation_engine.is_paused_by_door
            and old_state.state != new_state.state
            and new_state.state not in ("off", "unavailable", "unknown")
            and not _is_availability_recovery
        ):
            _any_command_pending = (
                self.automation_engine._hvac_command_pending
                or self.automation_engine._fan_command_pending
                or self.automation_engine._temp_command_pending
            )
            if _is_expected_confirmation:
                _LOGGER.debug(
                    "Skipping pause-override: thermostat confirmed automation command (mode=%s, commanded %.1fs ago)",
                    _last_cmd_mode,
                    # Every _record_commanded_mode caller stamps _last_commanded_hvac_time in the same synchronous
                    # step, and neither field is persisted, so the time is set whenever a command was recorded.
                    seconds_since(cast(datetime, _last_cmd_time), now=dt_util.now()),
                )
            elif not _any_command_pending and not self._is_recent_hvac_command(threshold_seconds=3.0):
                _LOGGER.info(
                    "Manual HVAC override detected during door/window pause: %s -> %s",
                    old_state.state,
                    new_state.state,
                )
                await decide(
                    self,
                    self.automation_engine.handle_manual_override_during_pause,
                    old_mode=old_state.state,
                    new_mode=new_state.state,
                    classification_mode=(
                        self._current_classification.hvac_mode if self._current_classification else None
                    ),
                )
                _mode_override_detected = True
                self._cancel_all_debounce_timers()
            else:
                _LOGGER.debug(
                    "Skipping pause-override detection: HVAC mode change was automation-initiated "
                    "(hvac_pending=%s, fan_pending=%s, temp_pending=%s, recent_command=%s)",
                    self.automation_engine._hvac_command_pending,
                    self.automation_engine._fan_command_pending,
                    self.automation_engine._temp_command_pending,
                    self._is_recent_hvac_command(threshold_seconds=3.0),
                )
                self._note_dropped_change(event, old_state, new_state, ("state",))  # Issue #1613: re-check
        elif _supersede_candidate and not self._ca_command_in_flight():
            # Fix D (Issue #282): mode change to a DIFFERENT mode while grace is active.
            # The existing elif below guards with `not _manual_override_active`, so this
            # branch fires first and handles the re-override case.
            self._supersede_thermostat_override(old_state.state, new_state.state)
            _mode_override_detected = True
        elif _supersede_candidate:
            # Issue #1603: the same change, but a CA command is in flight (pending flags or the 3 s window). Dropping
            # it left "manual override: off" over a house the occupant had switched to cool/heat until grace expiry,
            # which then acted on the abandoned Off. Re-check it once the guard clears.
            self._note_dropped_change(event, old_state, new_state, ("state",))
        elif _normal_mode_candidate and self._ca_command_in_flight():
            # Issue #1612: the plain mode override below, but a CA command is in flight: re-check once it clears
            # (dropped, CA's next write of its plan undid the occupant's mode with no override or grace).
            self._note_dropped_change(event, old_state, new_state, ("state",))
        elif _normal_mode_candidate:
            # Mode changed outside of door/window pause to something
            # different from what CA is actively controlling — manual override
            _LOGGER.info(
                "Manual HVAC override detected: %s -> %s (classification wants %s)",
                old_state.state,
                new_state.state,
                cast(DayClassification, self._current_classification).hvac_mode,  # _normal_mode_candidate needs one
            )
            self.chart.add_override_row()
            decide_sync(
                self,
                self.automation_engine.handle_manual_override,
                old_mode=old_state.state,
                new_mode=new_state.state,
                classification_mode=(self._current_classification.hvac_mode if self._current_classification else None),
            )
            _mode_override_detected = True

        new_action = new_state.attributes.get("hvac_action", "").lower()
        old_action = old_state.attributes.get("hvac_action", "").lower()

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
        if old_action != "fan" and new_action == "fan":
            _ae_347.note_observed_fan_origin(
                "post_heat_tail"
                if old_action in ("heating", "cooling") or self._blower_overrun_recent()
                else "thermostat_schedule"
                if old_action in ("idle", "off", "")
                else "unknown"
            )
        elif old_action == "fan" and new_action != "fan":
            _ae_347._note_observed_fan_stopped()
        if not _fan_ctl_347:
            # No fan configured: the thermostat's blower is not CA's to adopt or reconcile — log the edge only.
            if old_action != "fan" and new_action == "fan":
                _LOGGER.info("HVAC fan started outside CA control (fan_mode=disabled)")
                _ae_347._note_observed_fan_started()
            elif old_action == "fan" and new_action != "fan":
                _LOGGER.info("HVAC fan stopped outside CA control (fan_mode=disabled)")
        elif (
            old_action == "fan"
            and new_action != "fan"
            and not _ae_347._fan_active
            and not _ae_347._natural_vent_active
            and not _ae_347._fan_override_active
            and not self._is_recent_fan_command(threshold_seconds=30.0)
        ):
            _LOGGER.info("HVAC fan stopped outside CA control (thermostat schedule)")
        if (
            _fan_ctl_347
            and old_action != "fan"
            and new_action == "fan"
            and _old_fan_mode_347 == _new_fan_mode_347
            and not _ae_347._fan_active
            and not _ae_347._natural_vent_active
            and not _ae_347._fan_override_active
            # Issue #417: every sibling race-sensitive check in this file (e.g. lines
            # ~2875, ~2916, ~2939, ~3225, ~3300, and _async_fan_remote_changed() ~4106,
            # added for Issue #567) guards against CA's own in-flight fan commands with
            # these two checks — this was the one place that didn't, letting a CA-issued
            # nat-vent cycle-on transiently look "unowned" to this listener before
            # _activate_fan()'s flags settle.
            and not _ae_347._fan_command_pending
            and not self._is_recent_fan_command(threshold_seconds=30.0)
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
            _recent_hvac_session_ended_618 = is_hvac_compressor_active(old_action) or self._blower_overrun_recent()
            if (
                not _recent_hvac_session_ended_618
                and self._fan_is_blower_only(new_action, new_state.state)
                and self._thermostat_has_reported_runs()
            ):
                # Issue #1535 (mirror of #1534 on the lead-in side): on a thermostat that reports its burner /
                # compressor, ``idle -> fan`` in a heat/cool mode may be the blower's lead-in before a run. Wait
                # BLOWER_LEAD_IN_DEFER_S: a run starting meanwhile makes it the run's blower (never adopted); a fan
                # still running alone then is reconciled as before (a genuine schedule / outside fan).
                self._defer_fan_reconcile_for_lead_in(dt_util.now().timestamp())
            else:
                await self._fan_reconcile_347(
                    _new_fan_mode_347,
                    new_action,
                    recent_hvac_session_ended=_recent_hvac_session_ended_618,
                    # the blower phase right after a run (heating -> fan, or the Ecobee's idle -> fan 1 s later)
                    thermostat_blower_phase=_recent_hvac_session_ended_618,
                )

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
            and ae._fan_active
            and not ae._fan_override_active
        ):
            _fan_mode = ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
            if (
                _fan_mode in (FAN_MODE_HVAC, FAN_MODE_BOTH)
                and not ae._natural_vent_active
                and not ae.economizer_session_active
            ):
                _LOGGER.warning("Thermostat set to off while HVAC fan was marked active — clearing stale fan state")
                ae.clear_stale_hvac_fan_flag()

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

        # Detect manual override: temperature changed but not by us
        # In heat_cool mode the thermostat exposes target_temp_high/target_temp_low, not temperature.
        # _setpoint_override_detected gates Block 3 (fan_mode): a single thermostat event that
        # includes BOTH a setpoint change AND a fan_mode change must only fire the setpoint path.

        # Issue #359 Fix A: compute fan-cancel flag BEFORE Block 2 so it can guard setpoint
        # override detection.  When an ecobee user turns the fan off, the thermostat simultaneously
        # restores its comfort-program setpoint — Block 2 would otherwise misread that as a manual
        # setpoint override and start a grace period that blocks CA's intended setpoint.
        _b2_old_fan_mode = old_state.attributes.get("fan_mode")
        _b2_new_fan_mode = new_state.attributes.get("fan_mode")
        _fan_cancel_in_this_event = (
            _b2_old_fan_mode is not None
            and _b2_new_fan_mode is not None
            and is_thermostat_fan_physically_active(_b2_old_fan_mode, "", profile=self._fan_profile())
            and not is_thermostat_fan_physically_active(_b2_new_fan_mode, "", profile=self._fan_profile())
        )

        _setpoint_override_detected = False
        if new_state.state == "heat_cool":
            # Issue #1048: heat_cool exposes a low and a high setpoint. Record whichever one(s)
            # actually changed (the larger move when both did); the old code always read the high
            # setpoint, so a low-only change was logged as magnitude 0.
            _sp_attrs = [
                _a
                for _a in ("target_temp_high", "target_temp_low")
                if new_state.attributes.get(_a) != old_state.attributes.get(_a)
            ]
            _setpoint_changed = bool(_sp_attrs)
            _sp_attr = _sp_attrs[0] if _sp_attrs else "target_temp_high"
            new_temp, old_temp = new_state.attributes.get(_sp_attr), old_state.attributes.get(_sp_attr)
        else:
            _sp_attr = "temperature"
            _sp_attrs = [_sp_attr]
            new_temp = new_state.attributes.get("temperature")
            old_temp = old_state.attributes.get("temperature")
            _setpoint_changed = new_temp != old_temp

        # Issue #1232: a cloud thermostat can report Climate Advisor's own setpoint write 30-120 s after it was sent,
        # past the 30 s recency guards below. Recognise it by Context, else by value (after rounding to the
        # thermostat's step) against the engine's bounded memory of what CA wrote, inside the 180 s echo window.
        # ``is True`` keeps MagicMock-stubbed engines inert. Computed only for a real setpoint change; a recognised
        # echo is consumed from the memory here, whichever other guard would also have suppressed it.
        _own_setpoint_echo = False
        if _setpoint_changed and not _is_availability_recovery:
            _ev_context = getattr(event, "context", None)
            _own_setpoint_echo = (
                self.automation_engine.recognise_own_setpoint_echo(
                    {_a: new_state.attributes.get(_a) for _a in _sp_attrs},
                    step=new_state.attributes.get("target_temp_step"),
                    event_context_id=getattr(_ev_context, "id", None),
                    event_context_parent_id=getattr(_ev_context, "parent_id", None),
                    event_context_user_id=getattr(_ev_context, "user_id", None),
                )
                is True
            )
        # Issue #1397: a thermostat reporting a value within 0.5 F of the setpoint CA last wrote to it (a HomeKit
        # thermostat answers 18.0 C, then 17.9 C a minute later) is holding CA's setpoint, not the occupant. No time
        # window; the reference is dropped below once a change is counted as the occupant's.
        _holds_own_setpoint = False
        if _setpoint_changed and not _is_availability_recovery and not _own_setpoint_echo:
            _ev_context = getattr(event, "context", None)
            _holds_own_setpoint = (
                self.automation_engine.holds_own_setpoint(
                    {_a: new_state.attributes.get(_a) for _a in _sp_attrs},
                    event_context_user_id=getattr(_ev_context, "user_id", None),
                )
                is True
            )

        _setpoint_judgeable = bool(
            _setpoint_changed
            # Issue #1049: a reconnecting thermostat has no prior setpoint — that is a reading
            # appearing, not an occupant changing it. (Only the recovery case: a missing prior
            # setpoint in any other transition keeps its original override semantics.)
            and not _is_availability_recovery
            and self._today_record
            and not _own_setpoint_echo  # Issue #1232: CA's own write echoing back late (value/Context match)
            and not _holds_own_setpoint  # Issue #1397: within 0.5 F of CA's own setpoint
            and not _fan_cancel_in_this_event  # Issue #359 Fix A: fan-off echo suppresses grace
        )
        _setpoint_guarded = _setpoint_judgeable and bool(  # guards only for a candidate (short-circuit as before)
            self.automation_engine._temp_command_pending
            or self.automation_engine._hvac_command_pending
            or self._is_recent_hvac_command(threshold_seconds=30.0)
            or self._is_recent_temp_command(threshold_seconds=30.0)
            or self._ca_fan_command_in_flight()
        )
        _setpoint_candidate = _setpoint_judgeable and not _setpoint_guarded
        # Issue #1613: dropped only by CA's own setpoint/mode command guards -> re-check once they clear. Not inside a
        # CA fan-command window: a thermostat may restore its program setpoint after a fan command (ecobee, the
        # post-fan verify), which cannot be told from the occupant.
        if _setpoint_judgeable and _setpoint_guarded and not self._ca_fan_command_in_flight():
            self._note_dropped_change(event, old_state, new_state, _sp_attrs)
        # Owner decision (2026-10-31, Issue #1133): while the whole-house fan has suppressed HVAC, the
        # thermostat reads Off only because of the fan and a window is open. A temperature-only change then
        # does not stop the fan, does not resume heat/cool (that would heat an open window) and is not a manual
        # override at all -- only a mode change or turning the fan off ends the session. ``is True`` keeps
        # MagicMock-stubbed engines inert.
        _setpoint_ignored_for_whf = _setpoint_candidate and self.automation_engine._whf_owns_hvac() is True
        if _setpoint_ignored_for_whf:
            _LOGGER.info(
                "Setpoint change ignored: whole-house fan owns HVAC, not a manual override "
                "old_temp=%s new_temp=%s hvac_mode=%s (only a mode change or the fan turning off ends the session)",
                old_temp,
                new_temp,
                new_state.state,
            )
        # Owner ruling (2026-11-04, Issue #1325): a thermostat that is Off takes no setpoint, so a setpoint-only change
        # while its live mode is Off is not a change at all -- no override, no confirmation, no grace. (An occupant's
        # own change TO Off is a mode change and is handled by the mode block, not here.)
        _setpoint_ignored_while_off = _setpoint_candidate and new_state.state == "off"
        if _setpoint_ignored_while_off:
            _LOGGER.debug(
                "Setpoint change ignored: thermostat is Off, a setpoint change while Off is not an override "
                "old_temp=%s new_temp=%s",
                old_temp,
                new_temp,
            )
        # Issue #1775: observe-only (automation off) -- Climate Advisor wrote no plan, so a setpoint step (the
        # thermostat's own schedule, an app, the occupant) is not a deviation from anything and is not an override:
        # no confirmation, no grace, no manual_overrides count. One Activity row records it instead.
        _setpoint_observed_only = (
            _setpoint_candidate
            and not _setpoint_ignored_for_whf
            and not _setpoint_ignored_while_off
            and getattr(self, "_automation_enabled", True) is False
        )
        if _setpoint_observed_only:
            _setpoint_override_detected = True  # one root cause per event: the fan_mode block below stays suppressed
            _obs_unit = self.config.get("temp_unit", "fahrenheit")
            _obs_pairs = [
                (read_attribute_temp_f(old_state, _a, _obs_unit)[0], read_attribute_temp_f(new_state, _a, _obs_unit)[0])
                for _a in _sp_attrs
            ]
            _obs_changed: list[tuple[float | None, float]] = [(o, n) for o, n in _obs_pairs if n is not None]
            if _obs_changed:
                _obs_old, _obs_new = max(_obs_changed, key=lambda _p: abs(_p[1] - _p[0]) if _p[0] is not None else 0.0)
                # As in the counted-override branch: this value is now the thermostat's/occupant's, not CA's last write
                # (a later return to CA's old value must be seen as a change again; no stale reference after re-enable).
                self.automation_engine.forget_held_own_setpoint()
                _LOGGER.info(
                    "Thermostat setpoint changed while automation is off: %s -> %s (mode=%s) -- recorded, "
                    "not an override (Issue #1775)",
                    old_temp,
                    new_temp,
                    new_state.state,
                )
                if not _mode_override_detected:  # a mode change in the same event already registered its own record
                    self._emit_event(
                        "thermostat_setpoint_changed",
                        {
                            "mode": new_state.state,
                            "old_setpoint_f": round(_obs_old, 2) if _obs_old is not None else None,
                            "new_setpoint_f": round(_obs_new, 2),
                        },
                    )
        elif _setpoint_candidate and not _setpoint_ignored_for_whf and not _setpoint_ignored_while_off:
            # Mark setpoint detection as fired so Block 3 (fan_mode) is suppressed for this event.
            # A single event that changes both setpoint and fan_mode has one root cause; two
            # simultaneous grace periods from one event would confuse the automation engine.
            _setpoint_override_detected = True
            # Issue #1048: override records are stored in internal °F (read through the unit-aware
            # helper), so every consumer converts once at its display boundary.
            _ov_unit = self.config.get("temp_unit", "fahrenheit")
            old_val = new_val = None
            old_setpoint_f = new_setpoint_f = None
            _setpoint_numeric = True
            try:
                _pairs: list[tuple[float, float]] = []
                for _a in _sp_attrs:
                    _o = read_attribute_temp_f(old_state, _a, _ov_unit)[0]
                    _n = read_attribute_temp_f(new_state, _a, _ov_unit)[0]
                    if _o is not None and _n is not None:
                        _pairs.append((round(_o, 2), round(_n, 2)))
                if not _pairs:
                    raise ValueError("setpoint not numeric")
                old_val, new_val = max(_pairs, key=lambda _p: abs(_p[1] - _p[0]))
                old_setpoint_f, new_setpoint_f = old_val, new_val
                magnitude = round(new_val - old_val, 2)
                # Issue #583: increment the counter only after the append below is guaranteed
                # to succeed, so manual_overrides and len(override_details) can never diverge.
                _record = cast(DailyRecord, self._today_record)  # _setpoint_judgeable (above) requires a record
                _record.manual_overrides += 1
                _record.override_details.append(
                    {
                        "time": dt_util.now().strftime("%H:%M"),
                        "old_temp": old_val,
                        "new_temp": new_val,
                        "direction": "up" if magnitude > 0 else "down",
                        "magnitude": abs(magnitude),
                    }
                )
                # Issue #1397: counted as the occupant's, so CA no longer holds this setpoint (dialling back to CA's
                # value is the occupant again, until CA writes it).
                self.automation_engine.forget_held_own_setpoint()
            except ValueError, TypeError:
                # A missing PRIOR setpoint with a readable new one (Sensi reports temperature=null while Off)
                # is a real occupant change and keeps its original override semantics (Issue #1049, pinned by
                # test_missing_prior_setpoint_without_unavailable_...). Only an UNREADABLE NEW value -- the
                # setpoint vanishing, e.g. an HVAC-off transition reporting None (#583) -- registers nothing.
                _setpoint_numeric = any(
                    read_attribute_temp_f(new_state, _a, _ov_unit)[0] is not None for _a in _sp_attrs
                )
                if _setpoint_numeric and _is_expected_confirmation:
                    # Issue #1133 L6: the prior setpoint is missing (a thermostat that reports temperature=null
                    # while Off) and CA itself commanded this mode within the last 120 s -- this is CA's own
                    # restore echoing back late (past the 30 s recency guards), not the occupant. Scoped to the
                    # missing-prior case: with a real prior value a quick occupant tweak right after a CA write
                    # must still count.
                    _setpoint_numeric = False
                    _LOGGER.info(
                        "Setpoint change skipped: echo of Climate Advisor's own command (prior setpoint missing) "
                        "new_temp=%s hvac_mode=%s",
                        new_temp,
                        new_state.state,
                    )
                # Issue #583: diagnostic evidence for the still-open Phase (b) investigation
                # (leading hypothesis: a WHF-triggered HVAC-off transition producing a None
                # temperature reading outside the ~30s command-recency window). Do NOT count
                # this as an override — old_temp/new_temp isn't a real setpoint pair.
                try:
                    _cmd_age = (
                        f"{seconds_since(_last_cmd_time, now=dt_util.now()):.0f}s ago"
                        if _last_cmd_time is not None
                        else "None"
                    )
                except TypeError, AttributeError:
                    _cmd_age = "None"
                _LOGGER.debug(
                    "Setpoint override swallowed (non-numeric temp): old_temp=%s new_temp=%s "
                    "hvac_mode=%s last_hvac_command=%s",
                    old_temp,
                    new_temp,
                    new_state.state,
                    _cmd_age,
                )
            _LOGGER.debug("Possible manual override detected: %s -> %s", old_temp, new_temp)
            await self._async_save_state()
            # Setpoint-only override: mode matches what CA is actively controlling.
            # Use _last_commanded_hvac_mode so heat_cool mode is handled (classification.hvac_mode
            # is always "cool"/"heat"/"off" — never "heat_cool" — so the old check missed heat_cool).
            ae = self.automation_engine
            _ca_active_mode = ca_expected_mode(
                ae._last_commanded_hvac_mode,
                self._current_classification.hvac_mode if self._current_classification else None,
            )
            if not _setpoint_numeric:
                # Not a real setpoint pair: nothing was counted above, so nothing may be registered as an
                # override either (it used to log and then fall through to handle_manual_override). Only this
                # block is skipped -- the rest of the handler (fan_mode detection, runtime tracking) still has
                # to run for the same event, so this is a guarded skip, not a function return.
                _LOGGER.info("Setpoint change skipped: non-numeric reading, no override registered")
            elif _mode_override_detected:
                pass  # the mode block already registered this event's change: one event, one override
            elif ae._manual_override_active and new_state.state == ae._manual_override_mode:
                # Issue #1712: a new setpoint in the held override's own mode is the occupant's newest action. It
                # used to be dropped here, so the FIRST hold's expiry put the plan back over it. Supersede the held
                # override exactly like a second mode change (Fix D, #201/#1216): its grace keeps running until the
                # new change is confirmed and gets its own full hold.
                self._supersede_thermostat_override(
                    old_state.state,
                    new_state.state,
                    source="setpoint",
                    old_setpoint_f=old_setpoint_f,
                    new_setpoint_f=new_setpoint_f,
                )
            elif (
                ae._override_confirm_pending
                and not ae._manual_override_active
                and (ae._override_confirm_source == "setpoint" or new_state.state != ae._override_confirm_mode)
            ):
                # Issue #1712 (pending side): a setpoint change inside the confirmation window is the newest change;
                # record it and restart the window from it as a setpoint change. That covers a second setpoint, and a
                # pending mode change the occupant has since switched back from (it would self-resolve and take the
                # new setpoint with it). A pending MODE change still showing confirms against the live thermostat,
                # setpoint included, so it is left to run.
                _LOGGER.info(
                    "Setpoint changed again while pending confirmation: %s -> %s (mode=%s) — restarting (Issue #1712)",
                    old_temp,
                    new_temp,
                    new_state.state,
                )
                decide_sync(
                    self,
                    ae.handle_manual_override,
                    source="setpoint",
                    old_mode=old_state.state,
                    new_mode=new_state.state,
                    classification_mode=(
                        self._current_classification.hvac_mode if self._current_classification else None
                    ),
                    old_setpoint_f=old_setpoint_f,
                    new_setpoint_f=new_setpoint_f,
                )
            elif (
                not ae._manual_override_active
                and not ae._override_confirm_pending
                and self._current_classification is not None
                and new_state.state == _ca_active_mode
            ):
                _LOGGER.info(
                    "Setpoint-only manual override detected: %s -> %s (mode=%s matches CA active mode)",
                    old_temp,
                    new_temp,
                    new_state.state,
                )
                decide_sync(
                    self,
                    ae.handle_manual_override,
                    source="setpoint",
                    old_mode=old_state.state,
                    new_mode=new_state.state,
                    classification_mode=(
                        self._current_classification.hvac_mode if self._current_classification else None
                    ),
                    old_setpoint_f=old_setpoint_f,
                    new_setpoint_f=new_setpoint_f,
                )
        elif _fan_cancel_in_this_event and _setpoint_changed:
            # Issue #359 Fix A: fan-off echo branch — the thermostat restored its comfort-program
            # setpoint as a side-effect of the fan being turned off (ecobee behavior).  Do NOT start
            # a grace period.  Instead, schedule a re-assertion so CA's intended setpoint wins after
            # the thermostat settles.
            _LOGGER.info(
                "Setpoint override suppressed: fan-off echo detected, scheduling re-assertion (thermostat=%s)",
                new_temp,
            )
            self.hass.async_create_task(self._async_reassert_setpoint_after_fan_off())

        # Detect manual fan_mode attribute changes on thermostat (Issue #37)
        new_fan_mode = new_state.attributes.get("fan_mode")
        old_fan_mode = old_state.attributes.get("fan_mode")
        _fan_ctl_37 = fan_control_enabled(self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED))
        _fan_cfg_37 = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        _blower_is_ca_fan_37 = thermostat_blower_is_ca_fan(_fan_cfg_37)
        if not _fan_ctl_37 and new_fan_mode is not None and old_fan_mode is not None and new_fan_mode != old_fan_mode:
            _LOGGER.info(
                "HVAC fan_mode changed outside CA control: %s -> %s (fan_mode=disabled)", old_fan_mode, new_fan_mode
            )
        elif (
            _fan_ctl_37
            and not _blower_is_ca_fan_37
            and new_fan_mode is not None
            and old_fan_mode is not None
            and new_fan_mode != old_fan_mode
        ):
            # Issue #1197 (owner decision 2026-11-01): under whole_house_fan the thermostat's blower is the
            # occupant's own equipment, not Climate Advisor's fan -- no override, no grace, no fan-off handling.
            _LOGGER.info(
                "Thermostat blower change ignored: not Climate Advisor's fan (fan_mode=%s) %s -> %s",
                _fan_cfg_37,
                old_fan_mode,
                new_fan_mode,
            )
        _fan_mode_judgeable = bool(
            _fan_ctl_37
            and _blower_is_ca_fan_37
            and new_fan_mode is not None
            and old_fan_mode is not None
            and new_fan_mode != old_fan_mode
            # Issue #774: an active fan override must not block re-detection of the fan
            # turning OFF — that's the override's own defining condition ending, and is
            # exactly what `_fan_cancel_in_this_event` (computed above) identifies. Only an
            # ON-direction re-detection while already overridden is the redundant case this
            # guard exists to skip.
            and (not self.automation_engine._fan_override_active or _fan_cancel_in_this_event)
            # a mode change in the same event that confirms CA's own command: its fan_mode may come with it
            and not (_is_expected_confirmation and old_state.state != new_state.state)
            and not _setpoint_override_detected
            # Issue #1133: one thermostat event, one root cause -- a mode-change override wins over a fan-ON press
            # in the same event, but the fan-OFF/cancel direction still has to end a thermostat-fan override.
            and not (_mode_override_detected and not _fan_cancel_in_this_event)
        )
        # CA's own mode/setpoint command windows. ``_is_expected_confirmation`` is, for a fan-mode-only event (the
        # mode unchanged), only the 120 s "thermostat in the mode CA last commanded" window: a time guard too.
        _fan_mode_hvac_guarded = _fan_mode_judgeable and bool(
            self.automation_engine._hvac_command_pending
            or self._is_recent_hvac_command(threshold_seconds=30.0)
            or _is_expected_confirmation
        )
        if _fan_mode_judgeable and _fan_mode_hvac_guarded and not self._ca_fan_command_in_flight():
            # Issue #1613: dropped only by CA's own mode/setpoint command guard -> re-check once it clears. Inside a
            # CA fan-command window it may be that command's own echo: never re-checked.
            self._note_dropped_change(event, old_state, new_state, ("fan_mode",))
        if _fan_mode_judgeable and not _fan_mode_hvac_guarded and not self._ca_fan_command_in_flight():
            _fan_ct = self.automation_engine._fan_command_time
            try:
                _fan_cmd_age = (
                    f"{seconds_since(_fan_ct, now=dt_util.now()):.0f}s ago" if _fan_ct is not None else "None"
                )
            except TypeError, AttributeError:
                _fan_cmd_age = "None"
            try:
                _hvac_cmd_age = (
                    f"{seconds_since(_last_cmd_time, now=dt_util.now()):.0f}s ago"
                    if _last_cmd_time is not None
                    else "None"
                )
            except TypeError, AttributeError:
                _hvac_cmd_age = "None"
            _LOGGER.info(
                "Manual HVAC fan_mode change detected: %s -> %s (fan_cmd=%s, hvac_cmd=%s, expected_confirmation=%s)",
                old_fan_mode,
                new_fan_mode,
                _fan_cmd_age,
                _hvac_cmd_age,
                _is_expected_confirmation,
            )
            # Issue #359 Fix B: direction-aware dispatch — fan-off routes to on_fan_turned_off()
            # (clears fan state, gates nat-vent re-activation) instead of handle_fan_manual_override()
            # (which sets the "user turned fan ON" override flag).
            if _fan_cancel_in_this_event:
                decide_sync(
                    self,
                    self.automation_engine.on_fan_turned_off,
                    fan_before=str(old_fan_mode),
                    fan_after=str(new_fan_mode),
                    hvac_fan=True,
                )
            else:
                decide_sync(
                    self,
                    self.automation_engine.handle_fan_manual_override,
                    fan_before=str(old_fan_mode),
                    fan_after=str(new_fan_mode),
                    hvac_fan=True,
                )

    async def _async_command_fan_entity(self, *, on: bool) -> bool:
        """Issue a turn_on or turn_off service call to the configured WHF fan entity (Issue #361).

        Used by command-only reconciliation; reuses the same domain-split pattern as
        automation.py ``_activate_fan()`` / ``_deactivate_fan()``.

        Issue #589: this is the automation's only action choke point that did not honor
        ``_automation_enabled``/``dry_run`` — disabling automation left this specific
        fan-reconciliation path free to keep issuing real hardware commands. Gated here,
        matching the "[DRY RUN] Would ..." convention used by automation.py's other
        choke points (``_activate_fan``/``_deactivate_fan``/``_set_hvac_mode``/etc.).

        Returns True if a real service call was issued, False if skipped (no fan entity
        configured, or automation disabled).
        """
        fan_entity_id = self.config.get(CONF_FAN_ENTITY)
        if not fan_entity_id:
            _LOGGER.debug("_async_command_fan_entity: no fan_entity configured — skipping")
            return False
        domain = fan_entity_id.split(".")[0]  # fan, switch or input_boolean
        service = "turn_on" if on else "turn_off"
        if _refuse_if_shut_down(self, f"call {domain}.{service} {fan_entity_id}", label=_coordinator_label):
            return False
        if not self._automation_enabled:
            _LOGGER.info(
                "[DRY RUN] Would command fan entity %s.%s entity_id=%s (automation disabled)",
                domain,
                service,
                fan_entity_id,
            )
            return False
        _LOGGER.debug(
            "_async_command_fan_entity: %s.%s entity_id=%s",
            domain,
            service,
            fan_entity_id,
        )
        # Issue #1128: this is the one command path that does not go through the engine's choke
        # point, so it reports to the promise journal itself (Issue #1129: no Context, by design --
        # it only runs in command-only mode where fan-entity echoes are never read as overrides).
        self.watch.observe_command(domain, service, {"entity_id": fan_entity_id}, "fan")
        await self.hass.services.async_call(domain, service, {"entity_id": fan_entity_id})
        return True

    @_whf_safety_after_event(_whf_after_fan_event)
    async def _async_fan_entity_changed(self, event: Event) -> None:
        """Detect manual fan entity state changes (Issue #37), then re-check WHF safety (Issue #1144).

        The safety check (decorator) runs AFTER the override handling and regardless of any of its early
        returns (command-only skip, startup coalescing, override already active, the 30 s echo guard): those
        guards exist to avoid mis-attributing a change, but the safety rule is about the fan's physical
        state, not about who caused it. Running after the override is recorded also avoids re-creating
        the #1130 refresh race.
        """
        # Issue #1215: take a promise reading AT the transition (evidence first, before every early return), so the
        # whole-house-fan sealed-house promise (P9) sees when a run starts and when it ends, not only the last
        # periodic sample inside it (on 2026-11-01 it reported 87 s for a fan that ran 177 s).
        self.watch.record_reading()
        self.cycles.flags()  # Issue #1512: a fan run is an exclusion flag on the open cycles
        # Issue #361: command-only mode — entity state changes are command echoes, not physical signals.
        if not self._fan_state_feedback_enabled():
            _LOGGER.debug(
                "fan_entity state change ignored — fan_state_feedback=False"
                " (command echo only, not a physical override signal)"
            )
            return

        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not new_state or not old_state:
            return

        # Issue #1178: the fan entity waking from unavailable/unknown stamps a fresh last_changed that nobody
        # pressed -- the same reconnect filter the thermostat listener applies (Issue #1049). Recorded before every
        # early return so the ground-truth occupant stamp can tell the wake-up from an occupant turning the fan on.
        # Only a wake-up INTO on matters: a reconnect to off must not keep a later real turn-on from its stamp.
        if is_availability_recovery(old_state) and new_state.state == "on":
            _reconnected_at = getattr(new_state, "last_changed", None)
            if isinstance(_reconnected_at, datetime):
                self._whf_reconnect_changed_at = _reconnected_at
                _LOGGER.info(
                    "Fan entity reconnected (%s -> %s): not an occupant action for the safety-rule stamp",
                    old_state.state,
                    new_state.state,
                )

        # Issue #491: suppress fan-entity override detection during startup coalescing —
        # a real WHF entity can report a transient state blip while HA is still settling
        # right after restart, which was previously misread as a fresh manual override.
        if self._suppress_during_startup_coalescing(f"fan override detection for {new_state.state}"):
            return

        if new_state.state == old_state.state:
            return

        # Issue #1215: on a dual-entity install the TRANSMITTER (control) entity is not a witness of what the
        # occupant did. The QuietCool firmware flips it on its own (a remote press sets it at once, and it corrects
        # itself from the power reading after a lag: off at 90 s for a start that never produced power, or a brief
        # "on" when an off lags past 25 s), none of which is a person at the fan. Occupant on/off detection comes
        # only from the POWER entity (below) and the RF remote events (_async_fan_remote_changed). Everything else
        # the transmitter fed stays: the promise reading above, the reconnect stamp above, and the WHF safety
        # re-check (decorator), which keys on the physical reading anyway. No display refresh here: it would run
        # before the press was classified (the #1130 race).
        if is_dual_entity_transmitter_event(
            self.config.get(CONF_FAN_ENTITY),
            self.config.get(CONF_FAN_STATE_ENTITY),
            self._fan_state_feedback_enabled(),
            event.data.get("entity_id"),
        ):
            # Not an override, but still the occupant's start on its way (HomeKit / HA UI flips the transmitter now,
            # the power reading follows): mark it so CA's own start does not read the lag as #449 drift.
            _ctx = event.context
            if (
                not self.automation_engine._fan_command_pending
                and not self.automation_engine.fan_command_context_matches(
                    getattr(_ctx, "id", None), getattr(_ctx, "parent_id", None)
                )
            ):
                self.automation_engine.note_occupant_fan_action()
            _LOGGER.info(
                "Fan transmitter entity change ignored for override detection: %s -> %s"
                " (dual-entity install: only the power entity and RF remote events detect the occupant)",
                old_state.state,
                new_state.state,
            )
            return

        # Issue #510: refresh immediately on every genuine physical transition, regardless of
        # whether an override is currently active or what caused it -- so the displayed status
        # never waits on the next scheduled coordinator poll (up to 30 min) to reflect reality.
        # Display-only: does not affect the override-detection/decision logic. Previously
        # this refresh only fired from inside the "override already active" branch,
        # leaving the display stale whenever a physical transition happened with NO override
        # active (the exact mechanism behind Issue #510's reported staleness). Mirrors the
        # identical Issue #489 pattern already used for door/window.
        #
        # Issue #1130: the refresh is requested only AFTER the transition has been classified
        # (override / grace recorded), never before. HA starts the refresh task eagerly and the
        # debouncer runs it immediately, so scheduling it first let _async_update_data()'s
        # untracked-fan backstop switch off a fan the occupant had just turned on (and, for an
        # off press, let nat-vent re-engage before the grace period started). `finally` keeps
        # the display refresh on every exit path of the classification, as before.
        _LOGGER.debug(
            "fan_entity physical transition %s -> %s — requesting refresh (after override detection)"
            " so displayed status stays live",
            old_state.state,
            new_state.state,
        )
        try:
            # Issue #482: HA attaches the originating service call's Context to every
            # state-changed Event. When CA itself issued the fan command (via
            # automation.py's _call_fan_service_with_context), it records that Context's id.
            # If this event's own context.id (or its parent_id, for cases where the target
            # integration wraps CA's context in a child context) matches a recently-issued
            # CA command, that is an authoritative "CA caused this" signal — logged here on
            # EVERY change (matched or not) so a future investigation has direct evidence
            # instead of needing cross-source timestamp archaeology (the gap this issue
            # closes).
            #
            # Issue #561: matches against a short-lived set of recently-issued command
            # contexts (automation_engine.fan_command_context_matches()) rather than a
            # single last-write-wins id — two fan commands issued in close succession (e.g.
            # a duplicate reactivation attempt from a since-fixed reentrancy gap) could
            # otherwise have the second command's context overwrite the first's before this
            # listener evaluated the first command's resulting event, misattributing CA's
            # own action to the user.
            #
            # This is treated as an ADDITIONAL/corroborating signal alongside the
            # existing _fan_command_pending/timing checks below, not a replacement for
            # them: context propagation through third-party fan/switch integrations
            # (especially a one-way RF transmitter entity with no feedback of its own)
            # is not guaranteed reliable by HA core, so a non-match here does not prove
            # the change was external — it only fails to prove it was CA's. A match,
            # however, is conclusive.
            event_context = getattr(event, "context", None)
            event_context_id = getattr(event_context, "id", None) if event_context is not None else None
            event_context_parent_id = getattr(event_context, "parent_id", None) if event_context is not None else None
            # Issue #561: matches against a short-lived set of recently-issued CA command
            # contexts rather than a single last-write-wins id — a second overlapping fan
            # command could otherwise overwrite the first's id before this listener saw the
            # first command's resulting event, causing CA's own action to be misattributed
            # as a manual override.
            context_confirms_ca = self.automation_engine.fan_command_context_matches(
                event_context_id, event_context_parent_id
            )
            _LOGGER.debug(
                "fan_entity state change provenance: %s -> %s event_context_id=%s"
                " event_context_parent_id=%s context_confirms_ca=%s",
                old_state.state,
                new_state.state,
                event_context_id,
                event_context_parent_id,
                context_confirms_ca,
            )

            # Skip if this change was initiated by us — either the transient
            # command-pending bookkeeping (existing guard) or a confirmed event.context
            # match (Issue #482, additional signal).
            if self.automation_engine._fan_command_pending or context_confirms_ca:
                if context_confirms_ca and not self.automation_engine._fan_command_pending:
                    _LOGGER.info(
                        "Fan entity change attributed to CA via event.context match (id=%s) —"
                        " suppressing (would otherwise have been evaluated as external)",
                        event_context_id,
                    )
                return

            # Issue #787: `unavailable` on this entity can reflect a transient connectivity/API
            # dropout (e.g. an ESPHome encryption-handshake hiccup between Home Assistant and the
            # device) rather than a real physical change. The sibling remote listener
            # (_async_fan_remote_changed, Issue #495) already guards `unavailable` for the same
            # physical device family; this listener never had the equivalent treatment, so a brief
            # connectivity blip was misread as a manual override (going unavailable->on) followed
            # immediately by a manual cancel (on->unavailable), each starting its own bogus grace
            # period. Cross-check the ground-truth fan_state_entity (when fan_state_feedback is
            # enabled) before trusting either direction of an `unavailable` transition.
            if new_state.state == "unavailable" or old_state.state == "unavailable":
                ground_truth_on = self._get_fan_physical_state()
                if ground_truth_on is not None:
                    # Use the ground-truth reading in place of the (possibly bogus) raw
                    # entity state for the dispatch decision below. The existing dispatch
                    # conditions already produce "no dispatch" whenever this matches what
                    # CA currently believes (_fan_active) — no separate early-return needed
                    # here, and none should be added: an `unavailable->on` recovery must
                    # still correctly dispatch handle_fan_manual_override() if ground truth
                    # shows a real state CA doesn't already expect (e.g. a genuine override
                    # that happens to coincide with a connectivity blip).
                    _LOGGER.info(
                        "Fan entity availability blip (%s -> %s) — using ground truth"
                        " (fan_state_entity) instead of the raw transition: physically %s",
                        old_state.state,
                        new_state.state,
                        "on" if ground_truth_on else "off",
                    )
                    is_on = ground_truth_on
                else:
                    # No ground-truth fan_state_entity configured (Type-1 install) — there is no
                    # way to confidently distinguish a connectivity blip from a real physical
                    # change here. Do not dispatch a manual override/cancel off an `unavailable`
                    # transition with no corroborating signal; a debounce-based mitigation for
                    # this case is tracked as a follow-up (see Issue #787).
                    _LOGGER.warning(
                        "Fan entity unavailable transition (%s -> %s) with no fan_state_entity"
                        " configured — cannot confirm this is a real change; skipping"
                        " override/cancel classification",
                        old_state.state,
                        new_state.state,
                    )
                    return
            else:
                is_on = new_state.state in {"on"}

            # Issue #1198: a remote press is waiting for the fan to report on. The configured state entity
            # (a power detector) lags the RF press by 8-15 s, so the press is applied HERE, the moment the
            # fan's ground truth reads on, rather than at a fixed deadline. While it still reads off, the
            # command entity's echo of the same press must not record its own separate (token-less)
            # override: that would defeat the gate and double-record the press.
            _remote_pending = getattr(self, "_fan_remote_confirm_burst", None) is not None
            _remote_burst_open = getattr(self, "_fan_remote_burst", None) is not None
            if is_on and (_remote_pending or _remote_burst_open):
                _ground_truth = self._get_fan_physical_state()
                if _ground_truth is True and _remote_pending:
                    pending = self._take_pending_fan_remote_confirm()
                    _LOGGER.info(
                        "Fan remote press confirmed by the fan (%s -> %s): recording override",
                        old_state.state,
                        new_state.state,
                    )
                    # _remote_pending (read just above) means a confirm burst is waiting, so the take returns it.
                    self._apply_fan_remote_override(cast(_PendingFanRemoteBurst, pending))
                    return
                if _remote_pending or _ground_truth is False:
                    # Dual-entity installs: the transmitter (command entity) echoes the press within ~1-2 s,
                    # before the burst flushes and long before the detector reports. The remote press owns
                    # this turn-on; recording a token-less override here would hold HVAC off for the default
                    # grace even if the fan never runs.
                    _LOGGER.info(
                        "Fan entity on deferred to the remote press (%s -> %s): waiting for the fan to report running",
                        old_state.state,
                        new_state.state,
                    )
                    return
                # Burst open and the fan already reads running: fall through to the normal path.

            # Skip if fan override is already active AND this is not the fan turning off — the
            # display refresh is requested in the finally below, after this classification (Issue #510); an "on"
            # transition here is a redundant re-announcement, already accounted for. An "off"
            # transition, however, is the override's own defining condition ending and must not
            # be swallowed here (Issue #774) — it falls through to the direction-aware dispatch
            # below instead of returning.
            if self.automation_engine._fan_override_active and is_on:
                _LOGGER.info(
                    "Fan/state entity changed while override already active (%s -> %s) — "
                    "skipping override re-detection (display refresh follows in the finally below)",
                    old_state.state,
                    new_state.state,
                )
                return

            # Skip if a fan command was issued recently (cloud thermostat echo guard). Issue #1215: only a transition
            # the same way as CA's last WHF command can be its lagging echo; the fan turning ON seconds after CA's
            # stop is the occupant at the remote (the sibling of the RF-event guard in _async_fan_remote_changed).
            if self._is_recent_fan_command(threshold_seconds=30.0):
                _direction = self.automation_engine.last_whf_command_direction(30.0)
                if fan_transition_is_echo_of(_direction, is_on):
                    return
                _LOGGER.info(
                    "Fan transition processed: cannot be an echo of CA's last command is_on=%s ca_command=%s",
                    is_on,
                    _direction,
                )

            if is_on and not self.automation_engine._fan_active:
                # Fan turned on externally — manual override
                _LOGGER.info(
                    "Manual fan override detected: %s -> %s (integration expected fan off)",
                    old_state.state,
                    new_state.state,
                )
                decide_sync(
                    self,
                    self.automation_engine.handle_fan_manual_override,
                    fan_before=str(old_state.state),
                    fan_after=str(new_state.state),
                    event_context_id=event_context_id,
                )
            elif not is_on and (self.automation_engine._fan_active or self.automation_engine._fan_override_active):
                # Fan turned off externally — route to on_fan_turned_off() to clear fan state and
                # gate nat-vent re-activation (Issue #359 Fix C).  handle_fan_manual_override() is
                # the "user turned fan ON" path and must NOT be called here.
                #
                # Issue #774: the `_fan_override_active` half of this condition matters when an
                # active fan override (user turned the fan on, CA backed off) ends because the
                # fan turns back off — `_fan_active` stays False for the whole life of an override
                # (CA never "owns" that run), so checking `_fan_active` alone would silently drop
                # this dispatch for exactly the case an override protects.
                _LOGGER.info(
                    "Fan turned off externally: %s -> %s (integration expected fan on)",
                    old_state.state,
                    new_state.state,
                )
                decide_sync(
                    self,
                    self.automation_engine.on_fan_turned_off,
                    fan_before=str(old_state.state),
                    fan_after=str(new_state.state),
                    event_context_id=event_context_id,
                )
        finally:
            self.hass.async_create_task(self.async_request_refresh())

    async def _async_fan_remote_changed(self, event: Event) -> None:
        """Handle a QuietCool RF wall remote event (Issue #486, extended by Issue #519).

        `event` is a state-changed event for the configured ``fan_remote_entity`` (an
        HA ``event.*`` entity — each remote press fires as a state change to a new
        timestamp, with the decoded command in ``attributes['event_type']``). See
        docs/fan-remote-spec.md for the firmware contract
        (gunkl/quietcool-house-fan).

        Issue #519: timer AND speed tokens are now both acted on (previously only timer);
        `on` is only meaningful as context within an already-open burst (a bare `on` with
        nothing else pending is NOT actionable on its own — physical fan-entity detection
        already covers plain on/off, see fan-remote-spec.md); `off` cancels any pending
        burst outright. Speed/timer events accumulate into a short-lived burst
        (`_arm_fan_remote_burst`/`_flush_fan_remote_burst`) instead of triggering
        `handle_fan_manual_override()` directly, so a single physical interaction that
        touches both fields (common — see docs/remote-capture-protocol.md) produces ONE
        decision, not two.
        """
        new_state = event.data.get("new_state")
        if not new_state or is_unavailable_state(new_state.state):
            return

        # Issue #1198: remember the timestamp of EVERY event this listener sees (acted on or not:
        # suppressed by startup coalescing or the echo guard, off, bare on, unknown tokens), so
        # the same timestamp re-announced later is always recognised as a duplicate. Recording only
        # acted-on events let a stale restore after an ESPHome reconnect through as a new press.
        previous_event_ts = self._last_fan_remote_event_ts
        self._last_fan_remote_event_ts = new_state.state

        # Issue #495: dedup on the event's own timestamp (the entity's `state` field IS the
        # firmware event timestamp — confirmed via live history: e.g. state=
        # "2026-07-13T03:48:40.960+00:00"). The QuietCool event.* entity flaps to
        # `unavailable` at arbitrary times (observed independent of restart — 08:13, 08:46,
        # 16:58, 17:40, 18:03, 19:05 in one day) and restores its STALE last event_type with
        # the SAME timestamp. Without this guard, that restore is processed as a fresh press:
        # confirmed live — a phantom 2h override (`fan_manual_override
        # {remote_timer_hours: 2.0}`) fired at 16:58:02 with zero user action, exactly when
        # the entity restored to its stale timer_2h (frozen since 06:41). This generalizes
        # Issue #491's restart-only stale-event guard to every unavailable->restore flap.
        if new_state.state == previous_event_ts:
            if is_availability_recovery(event.data.get("old_state")):
                # Issue #1198: the device reconnected and re-announced its last press.
                _LOGGER.info(
                    "Fan remote event ignored: re-announced after reconnect (ts=%s, event_type=%s)",
                    new_state.state,
                    new_state.attributes.get("event_type"),
                )
            else:
                _LOGGER.debug(
                    "Fan RF remote event ignored — already seen this event (ts=%s, repeat state write)",
                    new_state.state,
                )
            return

        # Issue #1198: a timestamp we have not seen but that is old is still a re-announcement (the
        # first one after a restart where the entity was unavailable, so nothing could be seeded).
        # A real press is stamped when the device's event reaches HA, seconds at most before now.
        event_age_s = self._fan_remote_event_age_seconds(new_state.state)
        if event_age_s is not None and event_age_s > REMOTE_EVENT_MAX_AGE_SECONDS:
            _LOGGER.info(
                "Fan remote event ignored: stale event time, restored on reconnect"
                " (age=%.0fs max=%.0fs ts=%s event_type=%s)",
                event_age_s,
                REMOTE_EVENT_MAX_AGE_SECONDS,
                new_state.state,
                new_state.attributes.get("event_type"),
            )
            return

        event_type = new_state.attributes.get("event_type")

        # Issue #491: suppress during startup coalescing — the QuietCool remote's event.*
        # entity can re-announce its last retained event_type (a stale timer press) while
        # HA is still settling right after restart, indistinguishable from a fresh press.
        if self._suppress_during_startup_coalescing(f"fan remote event_type={event_type}"):
            return

        # Issue #567: echo guard — the QuietCool device transmits AND receives on the same
        # RF channel (see fan-remote-spec.md), so a CA-issued fan command can be heard back
        # by this same receive-side entity and misread as a fresh manual press. Mirrors the
        # existing echo guard in _async_fan_entity_changed() (see the sibling-site list at
        # _is_recent_fan_command()'s definition) — event.context matching isn't available
        # here since CA never calls a service on this receive-only entity.
        if self._is_recent_fan_command(threshold_seconds=30.0):
            # Issue #1215: type-aware. An echo is the same kind of event as the command it echoes; a timer / speed /
            # on press after CA's turn_off is the occupant (15:07: timer_1h, 22 s after CA's stop, was dropped and
            # he got the 180 minute default instead of one hour).
            _direction = self.automation_engine.last_whf_command_direction(30.0)
            if remote_event_is_echo_of(_direction, event_type):
                _LOGGER.debug(
                    "Fan RF remote event ignored — recent CA-issued fan command (echo guard), event_type=%s"
                    " ca_command=%s",
                    event_type,
                    _direction,
                )
                return
            _LOGGER.info(
                "Fan RF remote event processed: cannot be an echo of CA's last command event_type=%s ca_command=%s",
                event_type,
                _direction,
            )

        # Issue #1215: a remote event that is not an echo is the occupant at the fan (see note_occupant_fan_action).
        self.automation_engine.note_occupant_fan_action()
        is_timer, hours = parse_remote_timer_event(event_type)
        speed = parse_remote_speed_event(event_type)

        if is_timer or speed is not None:
            is_new_burst = self._fan_remote_burst is None
            burst = self._fan_remote_burst or _PendingFanRemoteBurst()
            if is_new_burst:
                # Snapshot "was it already running" exactly once, right now, before
                # anything in THIS interaction has had a chance to change the fan's state —
                # Part 2's override-vs-comfort decision needs the PRE-interaction state, not
                # a later re-read (see _flush_fan_remote_burst()'s docstring for why).
                physical_on = self._get_fan_physical_state()
                burst.was_running_before = (
                    physical_on if physical_on is not None else self.automation_engine._fan_active
                )
            if speed is not None:
                burst.speed = speed
            if is_timer:
                burst.timer_hours = hours
                burst.has_timer = True
            self._fan_remote_burst = burst
            self._arm_fan_remote_burst()
            _LOGGER.info(
                "Fan remote burst %s: speed=%s timer_hours=%s was_running_before=%s",
                "started" if is_new_burst else "extended",
                burst.speed,
                burst.timer_hours,
                burst.was_running_before,
            )
        elif event_type == "off":
            self._cancel_fan_remote_burst()  # supersedes any not-yet-applied override intent
        # else: unknown/ignored token, or a bare "on" with no open burst — unchanged behavior.

    def _cancel_fan_remote_burst(self, reason: str = "off received") -> None:
        """Cancel any pending fan-remote burst without flushing it (Issue #519).

        Called when `off` arrives — turning the fan off supersedes any not-yet-applied
        override/comfort intent from a burst still being combined — and from
        async_shutdown() (Issue #1102), so the burst timer cannot fire on a dead instance.
        """
        burst_cancel = getattr(self, "_fan_remote_burst_cancel", None)
        if burst_cancel is not None:
            burst_cancel()
            self._fan_remote_burst_cancel = None
        if getattr(self, "_fan_remote_burst", None) is not None:
            _LOGGER.info("Fan remote burst cancelled — %s", reason)
            self._fan_remote_burst = None
        # Issue #1198: a press still waiting for the fan to confirm is superseded the same way.
        confirm_cancel = getattr(self, "_fan_remote_confirm_cancel", None)
        if confirm_cancel is not None:
            confirm_cancel()
            self._fan_remote_confirm_cancel = None
        if getattr(self, "_fan_remote_confirm_burst", None) is not None:
            _LOGGER.info("Fan remote press awaiting confirmation cancelled — %s", reason)
            self._fan_remote_confirm_burst = None

    def _take_pending_fan_remote_confirm(self) -> _PendingFanRemoteBurst | None:
        """Claim the press awaiting fan confirmation (cancelling its give-up timer), or None (Issue #1198)."""
        burst = getattr(self, "_fan_remote_confirm_burst", None)
        confirm_cancel = getattr(self, "_fan_remote_confirm_cancel", None)
        if confirm_cancel is not None:
            confirm_cancel()
            self._fan_remote_confirm_cancel = None
        self._fan_remote_confirm_burst = None
        return burst

    def _fan_remote_event_age_seconds(self, timestamp: str) -> float | None:
        """Age of a remote event's state time (HA's receive time of the press) vs now, or None (Issue #1198).

        Never raises: an unparseable or timezone-mismatched value degrades to None, which the caller
        treats as "cannot judge" (the event is then processed as before).
        """
        try:
            stamp = dt_util.parse_datetime(timestamp)
            if not isinstance(stamp, datetime):
                return None
            return float((dt_util.now() - stamp).total_seconds())
        except Exception:
            return None

    def _arm_fan_remote_burst(self) -> None:
        """(Re-)arm the burst-combining window (Issue #519).

        Cancels any in-flight timer and starts a fresh one — called on every new
        speed/timer event within an open burst, so the window extends (rather than
        flushing twice) as long as related events keep arriving.
        """
        if self._fan_remote_burst_cancel is not None:
            self._fan_remote_burst_cancel()

        @callback
        def _burst_window_elapsed(_now: Any) -> None:
            self._fan_remote_burst_cancel = None
            self.hass.async_create_task(self._flush_fan_remote_burst())

        self._fan_remote_burst_cancel = _call_later(
            self, REMOTE_BURST_WINDOW_SECONDS, self._zone_scoped_sync(_burst_window_elapsed)
        )

    @_whf_safety_after_call("rf_burst")
    async def _flush_fan_remote_burst(self) -> None:
        """Apply the accumulated burst's decision once the combining window elapses (Issue #519).

        Classification (see Part 2 of the #519 design):
        1. A timer selection (with or without speed) is ALWAYS an override — an explicit
           timer press is always manual intent, matching the pre-#519 behavior exactly.
        2. A bare speed press (no timer) is an override only if the fan was NOT already
           running before this interaction started (``was_running_before``, snapshotted at
           burst-open time in ``_async_fan_remote_changed`` — see that snapshot's own
           comment for why it must NOT be re-read here at flush time: by now the fan has
           typically already turned on, which would make a fresh read say "yes" for nearly
           every case, including genuine off->on overrides, silently misclassifying them as
           comfort-only). If the fan was already running, this is a comfort-only speed
           adjustment — record it via ``handle_fan_speed_observed()`` without arming an
           override/grace/HVAC-suppression.
        """
        burst = self._fan_remote_burst
        self._fan_remote_burst = None
        self._fan_remote_burst_cancel = None
        if burst is None:
            return

        if burst.has_timer:
            is_override = True
            reason = "timer selected"
        elif burst.speed is not None:
            is_override = not bool(burst.was_running_before)
            reason = (
                "fan was off/unknown before this press" if is_override else "fan already running, speed-only change"
            )
        else:
            return  # nothing actionable accumulated (shouldn't normally happen)

        _LOGGER.info(
            "Fan remote burst flushed: outcome=%s speed=%s timer_hours=%s has_timer=%s was_running_before=%s reason=%s",
            "override" if is_override else "comfort-only",
            burst.speed,
            burst.timer_hours,
            burst.has_timer,
            burst.was_running_before,
            reason,
        )
        if is_override:
            # Issue #1198 ground-truth gate: a press the fan does not act on is not a manual override.
            # False only when state feedback exists and the fan reads off; None (command-only install,
            # unavailable entity) cannot be checked and keeps the pre-#1198 behaviour of trusting the press.
            if self._get_fan_physical_state() is False:
                self._defer_fan_remote_override(burst)
                return
            self._apply_fan_remote_override(burst)
        else:
            # Not an override means no timer and a speed was accumulated (see the classification above).
            self.automation_engine.handle_fan_speed_observed(cast(str, burst.speed), is_remote_event=True)
        await self.async_request_refresh()

    def _apply_fan_remote_override(self, burst: _PendingFanRemoteBurst) -> None:
        """Record a flushed remote press as a manual fan override (the pre-#1198 flush body)."""
        duration_seconds = burst.timer_hours * 3600 if burst.timer_hours is not None else None
        decide_sync(
            self,
            self.automation_engine.handle_fan_manual_override,
            fan_before="?",
            fan_after="on",
            duration_override=duration_seconds,
            remote_timer_hours=burst.timer_hours if burst.has_timer else None,
            remote_speed=burst.speed,
            is_remote_event=True,
        )

    def _defer_fan_remote_override(self, burst: _PendingFanRemoteBurst) -> None:
        """Hold a press the fan has not yet confirmed; re-check after REMOTE_CONFIRM_SECONDS (Issue #1198).

        The burst flushes ~1.5 s after the last packet, but a real fan's state entity can lag the RF
        command by several seconds, so a single check at flush time would drop genuine presses.
        """
        if self._fan_remote_confirm_cancel is not None:
            self._fan_remote_confirm_cancel()  # a newer press replaces the pending one (last wins)
        self._fan_remote_confirm_burst = burst
        _LOGGER.info(
            "Fan remote press awaiting fan confirmation: fan reads off, giving up in %.0fs (timer_hours=%s speed=%s)",
            REMOTE_CONFIRM_SECONDS,
            burst.timer_hours,
            burst.speed,
        )

        @callback
        def _confirm_window_elapsed(_now: Any) -> None:
            self._fan_remote_confirm_cancel = None
            pending = self._fan_remote_confirm_burst
            if pending is not None:
                self._spawn(self._confirm_fan_remote_override(pending))

        self._fan_remote_confirm_cancel = _call_later(
            self, REMOTE_CONFIRM_SECONDS, self._zone_scoped_sync(_confirm_window_elapsed)
        )

    @_whf_safety_after_call("rf_burst")
    async def _confirm_fan_remote_override(self, burst: _PendingFanRemoteBurst | None) -> None:
        """Decide a deferred remote press once the fan has had time to report (Issue #1198)."""
        if burst is None or burst is not self._fan_remote_confirm_burst:
            return  # superseded, cancelled, or already applied by the fan listener
        self._fan_remote_confirm_burst = None
        if self._get_fan_physical_state() is False:
            engine = self.automation_engine
            if engine._fan_override_active or engine._grace_active:
                outcome = (
                    "the press itself recorded nothing, but a fan override/grace is already active from another"
                    f" source (fan_override_active={engine._fan_override_active} grace_active={engine._grace_active})"
                )
            else:
                outcome = "no override, grace or HVAC suppression recorded"
            _LOGGER.warning(
                "Fan remote press not confirmed by the fan: %s"
                " (fan still reads off %.0fs after the press, timer_hours=%s speed=%s)",
                outcome,
                REMOTE_CONFIRM_SECONDS,
                burst.timer_hours,
                burst.speed,
            )
            return
        _LOGGER.info("Fan remote press confirmed by the fan: recording override")
        self._apply_fan_remote_override(burst)
        await self.async_request_refresh()

    def _resolve_fan_remote_speed_sensor(self) -> str | None:
        """Resolve the sibling ambient-speed `text_sensor` on the same ESPHome device as
        `fan_remote_entity`, via HA's entity/device registry (Issue #519).

        No new user-facing config: keyed entirely off the already-configured
        `CONF_FAN_REMOTE_ENTITY`. Caches the resolved entity_id once found (registry
        relationships don't change during a running session); NEVER caches a negative
        result — HA's entity/device registry can populate asynchronously at startup, so a
        too-early miss must self-correct on a later call rather than permanently disabling
        the feature for the rest of the session.

        Returns None if `fan_remote_entity` is unset, unregistered, has no device, or no
        sibling `sensor.*` entity matches `REMOTE_SPEED_SENSOR_OBJECT_ID_HINTS` — in every
        case, the caller (`_read_fan_remote_speed`) degrades to "speed unknown," which IS
        the auto-detect + fallback mechanism for installs without the new firmware feature.
        """
        if self._fan_remote_speed_sensor_eid is not None:
            return self._fan_remote_speed_sensor_eid
        remote_entity_id = self.config.get(CONF_FAN_REMOTE_ENTITY)
        if not remote_entity_id:
            return None
        ent_reg = er.async_get(self.hass)
        entry = ent_reg.async_get(remote_entity_id)
        if entry is None or entry.device_id is None:
            return None
        for sibling in er.async_entries_for_device(ent_reg, entry.device_id, include_disabled_entities=False):
            if sibling.domain != "sensor":
                continue
            object_id = sibling.entity_id.split(".", 1)[-1]
            if any(hint in object_id for hint in REMOTE_SPEED_SENSOR_OBJECT_ID_HINTS):
                _LOGGER.info("Fan remote ambient speed sensor discovered: %s", sibling.entity_id)
                self._fan_remote_speed_sensor_eid = sibling.entity_id
                return sibling.entity_id
        return None

    def _read_fan_remote_speed(self) -> str | None:
        """Live, stateless read of the ambient current-speed sensor (Issue #519).

        Mirrors the existing `_get_thermostat_capabilities()` precedent (automation.py): a
        fresh capability/value read every call, degrading to None on anything missing —
        NOT an accumulated "have we ever seen a speed event" persisted boolean. This
        live-read-degrades-to-None behavior IS the auto-detect + fallback mechanism: no
        sibling sensor (older/un-updated firmware) or an unknown/unavailable state both
        resolve to None, identical to today's behavior for installs without this feature.
        """
        entity_id = self._resolve_fan_remote_speed_sensor()
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or is_unavailable_state(state.state):
            return None
        return state.state

    def _read_live_remote_timer_provenance(self) -> tuple[float, float] | None:
        """Read the QuietCool RF remote's live re-announced timer state at restart (Issue #677).

        The clean-slate restart policy (#282/#327) never persists CA's own
        ``_fan_remote_timer_hours``/``_grace_active``/``_timer_boundary_settle_until`` —
        deliberately unchanged here, this reads nothing new into ``climate_advisor_state.json``.
        (Issue #1045 adds a second, independent provenance source for a manual turn-on with NO
        RF timer token: the engine's persisted ``fan_manual_override`` grace end time — see
        ``AutomationEngine._stash_fan_manual_override_rearm``. A live RF token still wins.)
        But the ``fan_remote_entity`` (the same ``event.*`` entity ``_async_fan_remote_changed()``
        listens to) independently re-announces its last retained ``event_type`` as the ESPHome
        device reconnects after restart (see docs/fan-remote-spec.md § Restart Behavior, already
        relied on by Issue #491's startup-coalescing suppression). This is a LIVE read of that
        re-announcement — the same category of live-entity read ``_do_startup_coalesce()``
        already performs for the thermostat mode/fan mode — not new persisted state.

        Without this, when the physical hardware timer naturally shuts the fan off hours after
        a restart wiped CA's in-memory timer bookkeeping, ``on_fan_turned_off()`` starts a fresh
        3-hour "manual" grace period with no memory this was expected, blocking nat-vent
        reactivation for hours despite favorable outdoor air (Issue #677).

        Returns ``(remaining_seconds, token_hours)`` if a genuine, still-unexpired timer token
        is currently retained by the entity, else ``None`` — mirrors ``_read_fan_remote_speed()``'s
        "returns None on anything not applicable" convention. Never raises: any parse failure or
        missing data degrades to None rather than affecting startup.
        """
        try:
            remote_entity_id = self.config.get(CONF_FAN_REMOTE_ENTITY)
            if not remote_entity_id:
                return None
            state = self.hass.states.get(remote_entity_id)
            if state is None or is_unavailable_state(state.state):
                _LOGGER.debug(
                    "RF timer provenance: fan_remote_entity %s unavailable at startup — nothing to resume",
                    remote_entity_id,
                )
                return None
            event_type = state.attributes.get("event_type")
            is_timer, token_hours = parse_remote_timer_event(event_type)
            if not is_timer or token_hours is None:
                # Not a timer token, or `timer_none` (no fixed duration to resume from) —
                # both degrade to "nothing to resume", matching parse_remote_timer_event()'s
                # own contract.
                _LOGGER.debug(
                    "RF timer provenance: event_type=%s is not a resumable timer token — nothing to resume",
                    event_type,
                )
                return None
            press_time = dt_util.parse_datetime(state.state)
            if press_time is None:
                _LOGGER.debug("RF timer provenance: could not parse press timestamp %r", state.state)
                return None
            expires_at = press_time + timedelta(hours=token_hours)
            now = dt_util.now()
            if now >= expires_at:
                # The timer's own natural end already passed — this is what makes a long
                # power outage self-resolving; no separate TTL constant needed.
                _LOGGER.info(
                    "RF timer provenance: %sh timer pressed at %s already expired before restart — nothing to resume",
                    token_hours,
                    state.state,
                )
                return None
            remaining_seconds = (expires_at - now).total_seconds()
            _LOGGER.info(
                "RF timer provenance: live re-announced %sh timer still has %.0fs remaining at"
                " restart — will re-arm on reconcile if fan is still physically running",
                token_hours,
                remaining_seconds,
            )
            return remaining_seconds, token_hours
        except Exception:
            _LOGGER.debug(
                "RF timer provenance read failed — treating as no active timer",
                exc_info=True,
            )
            return None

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
                predicted_indoor=self.control_predicted_indoor(),
                indoor_temp=self._get_indoor_temp(),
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

    def _on_whf_release_reclassify(self, reason: str = "WHF release") -> None:
        """Called by the engine when a manual/remote WHF session releases HVAC suppression
        (Issue #495, ``AutomationEngine._release_whf_and_reclassify``).

        Reuses ``_async_reassert_setpoint_after_fan_off`` (Issue #359 Fix A) rather than a
        separate reclassify path — both scenarios are "a WHF-related HVAC suppression just
        ended, push CA's current classification back to the thermostat" and share the same
        5s-settle-then-reclassify mechanics.

        Deliberately NOT ``@callback``-decorated (Issue #1215): it is a plain synchronous method the engine calls
        from the event loop, and under the test stubs ``@callback`` replaces the method with a mock, which made the
        whole release-reclassify invisible to the harness.
        """
        # Issue #1215: the 5 s settle runs on Home Assistant's own timer (cancelled on unload), not as a sleep inside a
        # task, so it is visible to the time-stepped harness and a reload cannot leave it running on a dead instance.
        _LOGGER.info("WHF release reclassify armed: settle_s=5 reason=%s", reason)
        _previous = getattr(self, "_whf_release_reclassify_cancel", None)
        if _previous is not None:
            _previous()

        @callback
        def _settled(_now: Any) -> None:
            self._whf_release_reclassify_cancel = None
            self._spawn(self._async_reassert_setpoint_now(reason))

        self._whf_release_reclassify_cancel = _call_later(self, 5, self._zone_scoped_sync(_settled))

    @callback
    def _on_post_grace_fan_check(self) -> None:
        """Called by automation engine after any grace period expires (Issue #359 Fix D).

        Schedules a fan-reconciliation check so an untracked fan is caught as soon as
        grace clears rather than waiting for the next 30-min coordinator cycle.
        """
        self.hass.async_create_task(self._async_post_grace_fan_reconcile())

    @callback
    def _on_deferred_reconcile(self) -> None:
        """Called by the engine when a reconcile turn-off the 5-minute floor deferred can land (Issue #1390)."""
        self._spawn(self._async_post_grace_fan_reconcile(trigger="deferred_retry"))

    async def _async_post_grace_fan_reconcile(self, trigger: str = "post_grace_expiry") -> None:
        """Check if the fan is still running and reconcile if needed (Issue #359 Fix D).

        After a grace period expires (``post_grace_expiry``), or when a reconcile turn-off deferred by the
        5-minute toggle floor can land (``deferred_retry``, Issue #1390).
        """
        # Issue #361: command-only mode — no physical-state entity to read.
        # Reset last_commanded so the next _async_update_data() cycle re-asserts the desired state.
        if not self._fan_state_feedback_enabled():
            cmd_only_ae = self.automation_engine
            if cmd_only_ae is not None:
                desired = bool(cmd_only_ae._fan_active)
                _LOGGER.info(
                    "Post-grace fan reconcile (command-only): asserting desired_state=%s"
                    " (feedback unavailable — will re-assert on next cycle)",
                    "on" if desired else "off",
                )
                self._last_commanded_fan_state = None
            return

        ae: AutomationEngine | None = self.automation_engine  # None on a partially built coordinator (tests)
        if ae is None:
            return
        _cs_pg = self.hass.states.get(self._control_climate_entity())
        if _cs_pg is None:
            return
        fan_mode = str(_cs_pg.attributes.get("fan_mode", ""))
        hvac_action = str(_cs_pg.attributes.get("hvac_action", "")).lower()
        # Issue #510 0.3: the outer gate previously used the THERMOSTAT's own fan_mode/
        # hvac_action directly (fan_mode == "on" or hvac_action == "fan"), unconditionally —
        # correct for FAN_MODE_HVAC (thermostat blower IS the fan) but wrong for a WHF
        # install where the fan is a physically separate device: the thermostat's own fan
        # attributes normally show no activity there, so the gate was always False and
        # reconcile_fan_on_startup() below never ran for WHF-only installs, even though the
        # archetype-aware value was ALREADY being computed correctly (just only as an inner
        # call argument, never consulted for the gate itself). Fixed by computing the
        # archetype-aware value once and using it for both the gate and the call — also
        # removes a redundant duplicate computation of "is the fan running" (previously
        # computed once wrong, once right).
        archetype_fan_running = self._derive_thermostat_fan_running_for_reconcile(
            fan_mode_attr=fan_mode,
            hvac_action_attr=hvac_action,
        )
        _LOGGER.info(
            "Post-grace fan check: fan_mode=%s hvac_action=%s archetype_fan_running=%s",
            fan_mode,
            hvac_action,
            archetype_fan_running,
        )
        if archetype_fan_running and not is_hvac_compressor_active(hvac_action):
            await decide(
                self,
                ae.reconcile_fan_on_startup,
                indoor=self._get_indoor_temp(),
                outdoor=self._last_outdoor_temp,
                thermostat_fan_running=archetype_fan_running,
                any_sensor_open=self._any_sensor_open(),
                trigger=trigger,
            )

    def _fan_state_feedback_enabled(self) -> bool:
        """Return True if the fan entity provides reliable physical-state feedback (Issue #361)."""
        return bool(self.config.get(CONF_FAN_STATE_FEEDBACK, False))

    def _get_fan_physical_state(self) -> bool | None:
        """Return whether the fan is physically running, or None if feedback is disabled (Issue #361).

        When ``fan_state_feedback`` is False (command-only mode), returns None — the entity
        state only echoes the last command and cannot be used for override detection.

        When ``CONF_FAN_STATE_ENTITY`` is configured and feedback is enabled, reads that entity's
        state for physical on/off detection.  Falls back to ``CONF_FAN_ENTITY`` state if the
        state entity is unavailable or not configured.  Logs a WARNING (once per unavailability)
        when falling back.

        Returns:
            True/False if the fan is physically running (feedback mode). None means UNKNOWN and
            must never be read as off (Issue #1050, #1048 change 21): command-only mode, an
            unavailable/unknown/missing command entity, an ``assumed_state`` entity, or no fan
            entity configured at all.
        """
        if not self._fan_state_feedback_enabled():
            _LOGGER.debug("_get_fan_physical_state: returning None — fan_state_feedback=False (command-only mode)")
            return None
        fan_state_entity_id = self.config.get(CONF_FAN_STATE_ENTITY)
        if fan_state_entity_id:
            state = self.hass.states.get(fan_state_entity_id)
            state_on = fan_entity_on(state)
            if state_on is not None:
                self._fan_state_entity_unavailable_warned = False  # reset on success
                return state_on
            # Unavailable or missing — warn once then fall back
            if not self._fan_state_entity_unavailable_warned:
                _LOGGER.warning(
                    "Fan state entity %s is unavailable — falling back to fan command entity for physical state",
                    fan_state_entity_id,
                )
                self._fan_state_entity_unavailable_warned = True
        # Fallback: read the fan command entity
        fan_entity_id = self.config.get(CONF_FAN_ENTITY)
        if fan_entity_id:
            return fan_entity_on(self.hass.states.get(fan_entity_id))
        return None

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

    def _run_entity_health_check(self) -> list:
        """Detect missing/unavailable configured entities and notify on new outages (Issue #805).

        Runs every update cycle via ``run_entity_health_sweep()`` (entity_health.py).
        Debounced (edge-triggered): notifies once when an entity transitions from OK to
        missing/unavailable, then at most once per ``_ENTITY_HEALTH_REMINDER_SECONDS``
        while it stays missing — never every cycle, which is exactly the every-30-min
        spam the reporter's own log showed for a different bug and is what motivated
        this debounce shape here too. Recovery is logged at INFO but does not notify
        (keeps this quiet by default).

        Suppressed entirely during the startup-coalesce window
        (``self._startup_coalesce_active``) so entities that simply haven't loaded yet
        at boot never false-positive — the same window ``_compute_automation_status()``
        already uses to suppress alarm-shaped states for the same race condition.

        Isolated in its own try/except: a bug in this detector must never be able to
        abort the update cycle whose only other job that instant is detecting a
        *different* problem — this fix exists to catch silent failures, not add one.
        """
        if self._startup_coalesce_active:
            return []
        try:
            issues = [self._with_entity_health_detail(i) for i in run_entity_health_sweep(self.hass, self.config)]
            self._process_entity_health_transitions(issues)
            return issues
        except Exception:
            _LOGGER.error("Entity health sweep failed internally", exc_info=True)
            return []

    def _with_entity_health_detail(self, issue: EntityHealthIssue) -> EntityHealthIssue:
        """Attach the rule-aware consequence text (Issue #1181 D2, Issue #1181 D5) to a sweep issue.

        The wording lives in ``entity_health.entity_health_consequence``; this only gathers the two facts it
        needs: a door/window sensor's last real reading, and whether the whole-house fan is running (or Climate
        Advisor believes it is) while the thermostat cannot be read.
        """
        whf_running = False
        if issue.config_key == THERMOSTAT_CONFIG_KEY:
            ae = getattr(self, "automation_engine", None)
            whf_running = bool(
                ae is not None and (self._get_fan_physical_state() is True or ae._fan_active or ae._fan_override_active)
            )
        detail_msg = entity_health_consequence_msg(
            issue,
            door_last_reading=self._sensor_last_readings().get(issue.entity_id),
            whf_running=whf_running,
        )
        return dataclasses.replace(
            issue,
            detail=i18n.render_en(detail_msg) if detail_msg is not None else "",
            detail_msg=detail_msg,
        )

    def _process_entity_health_transitions(self, issues: list) -> None:
        """Diff the current sweep result against tracked state and notify on new/stale outages.

        Tracked per ``EntityHealthIssue.state_key``: one slot per entity, so a second door/window sensor that
        fails during the first one's outage is announced too (Issue #1181).
        """
        now = dt_util.now()
        current_keys = set()
        to_notify: list = []
        activity: list[tuple[str, Any]] = []  # Issue #1322: (entity_id, recorder), run after the notification

        for issue in issues:
            key = issue.state_key
            current_keys.add(key)
            tracked = self._entity_health_state.get(key)
            step = next_fallback_episode(
                issue.status,
                tracked["status"] if tracked else None,
                tracked["first_seen"] if tracked else None,
                now,
            )
            if step.kind == "fallback":
                # ok -> missing/unavailable transition — a brand new outage.
                down_since = self._entity_health_down_since(issue, now)
                self._entity_health_state[key] = {
                    "status": issue.status,
                    "first_seen": now,
                    "last_notified": now,
                    "entity_id": issue.entity_id,
                    "friendly_name": issue.friendly_name,
                    "friendly_name_msg": issue.friendly_name_msg.to_wire() if issue.friendly_name_msg else None,
                    "down_since": down_since,
                }
                to_notify.append(issue)
                # Issue #1322: the Activity log records the outage (once per outage, never per reminder).
                outage = {
                    "entity_id": issue.entity_id,
                    # a ``MsgText`` is its English text; ``split_msg_fields`` adds the standard ``<field>_key`` /
                    # ``<field>_params`` (the one convention every event field uses)
                    "friendly_name": msg_text(issue.friendly_name_msg) or issue.friendly_name,
                    "status": issue.status,
                    "criticality": issue.criticality,
                    "detail": msg_text(issue.detail_msg) or issue.detail,
                    "down_since": down_since.isoformat(),
                }
                activity.append((issue.entity_id, lambda data=outage: self._emit_event("entity_unavailable", data)))
            else:
                # "none"/"changed" (missing <-> unavailable): same outage, only the reminder rule applies.
                # Anything but a new outage means an entry was tracked (next_fallback_episode saw its status).
                tracked_entry = cast(dict[str, Any], tracked)
                tracked_entry["status"] = issue.status
                if reminder_due(tracked_entry["last_notified"], now, _ENTITY_HEALTH_REMINDER_SECONDS):
                    tracked_entry["last_notified"] = now
                    to_notify.append(issue)

        for key in list(self._entity_health_state.keys()):
            if key not in current_keys:
                tracked = self._entity_health_state.pop(key)
                down_since = tracked.get("down_since") or tracked.get("first_seen") or now
                outage_minutes = max(0, int(seconds_since(down_since, now=now) // 60))
                _LOGGER.info(
                    "Entity health: %s is available again outage_minutes=%d",
                    key,
                    outage_minutes,
                )
                # Issue #1322: the Activity log records the recovery and how long the entity was out.
                recovered = {
                    "entity_id": tracked.get("entity_id", key),
                    "friendly_name": (
                        msg_text(i18n.Msg.from_wire(tracked["friendly_name_msg"]))
                        if tracked.get("friendly_name_msg")
                        else tracked.get("friendly_name", key)
                    ),
                    "outage_minutes": outage_minutes,
                    "down_since": down_since.isoformat(),
                }
                activity.append((key, lambda data=recovered: self._emit_event("entity_recovered", data)))

        if to_notify:
            self._notify_entity_health_issues(to_notify)
        # Issue #1322: the Activity rows come after the notification and are isolated, so a failure recording them
        # can never cost the occupant the outage notification (this detector exists to catch silent failures).
        for entity_id, record in activity:
            try:
                record()
            except Exception:
                _LOGGER.warning("Entity health: could not record the Activity row for %s", entity_id)

    def _entity_health_down_since(self, issue: EntityHealthIssue, now: datetime) -> datetime:
        """When the entity actually went down: its state's ``last_changed`` (the sweep only runs every cycle).

        A missing entity has no state, and a ``last_changed`` in the future (clock skew) is not trusted: both fall
        back to when Climate Advisor noticed (Issue #1322).
        """
        state = self.hass.states.get(issue.entity_id) if issue.entity_id else None
        changed = getattr(state, "last_changed", None)
        if isinstance(changed, datetime) and changed.tzinfo is not None and changed <= now:
            return changed
        return now

    def _notify_entity_health_issues(self, issues: list) -> None:
        """Log every issue unconditionally, then send one batched user notification.

        The unconditional log happens regardless of whether the push/email call below
        succeeds — ``notify_service`` is itself one of the monitored entities (Issue
        #805), so a broken notify target must not mean the failure goes unrecorded
        anywhere. The HA log is the fallback channel of last resort. An issue's ``detail`` (Issue #1181:
        what Climate Advisor is doing about a dark door/window sensor or an unreadable thermostat) replaces
        the generic "may not be able to control your HVAC" sentence.
        """
        for issue in issues:
            log_fn = _LOGGER.error if issue.criticality == "critical" else _LOGGER.warning
            log_fn(
                "Entity health: %s (%s) is %s%s",
                issue.friendly_name,
                issue.entity_id,
                issue.status,
                f" — {issue.detail}" if issue.detail else "",
            )

        def _name(i: EntityHealthIssue) -> i18n.Msg | str:
            return i.friendly_name_msg or i.friendly_name

        def _detail(i: EntityHealthIssue) -> i18n.Msg | str:
            return i.detail_msg or i.detail

        if len(issues) == 1:
            issue = issues[0]
            message: i18n.Msg = i18n.Msg(
                "notify.entity_health_single",
                name=_name(issue),
                entity_id=issue.entity_id,
                consequence=_detail(issue) if issue.detail else i18n.Msg("notify.entity_generic_consequence_single"),
            )
        else:
            # The per-entity consequence sentences are listed one after another; they are rendered here, in the
            # language the notification will be sent in, because a variable-length list of sentences has no single
            # catalog message (Issue #1341). Everything else stays one message.
            lang = i18n.hass_language(self.hass)
            details = " ".join(
                i18n.render(
                    i18n.Msg("notify.entity_detail_line", name=_name(i), entity_id=i.entity_id, detail=_detail(i)),
                    lang,
                )
                for i in issues
                if i.detail
            )
            message = i18n.Msg(
                "notify.entity_health_multi",
                count=len(issues),
                names=i18n.ListOf(
                    [i18n.Msg("notify.entity_label", name=_name(i), entity_id=i.entity_id) for i in issues]
                ),
                details=details or i18n.render(i18n.Msg("notify.entity_generic_consequence_multi"), lang),
            )

        # Issue #1322: the title says what happened. "not found" only when every listed entity is really missing; an
        # entity that exists but reports unavailable (a weather service outage) is "unavailable".
        if all(i.status == "missing" for i in issues):
            title = i18n.Msg("notify.title.entity_not_found")
        elif all(i.status != "missing" for i in issues):
            title = i18n.Msg("notify.title.entity_unavailable")
        else:
            title = i18n.Msg("notify.title.entities_mixed")
        self._notify_in_background(title, message, "entity_health")

    def _should_run_untracked_fan_backstop(self, is_untracked: bool) -> bool:
        """Whether the periodic ``backstop_30min`` untracked-fan reconcile should fire now.

        Issue #627: previously this was an inline condition that checked only
        ``_fan_override_active``/``_grace_active`` — not ``_startup_coalesce_active``, unlike
        every sibling override-detection check in this file. That let the backstop fire on
        the very first ``_async_update_data()`` cycle after a restart, before
        ``restore_state()``'s Issue #263/#327 clean-slate settle window (300s) had elapsed,
        using a flag (``_fan_override_active``) that clean-slate had just wiped. It
        misclassified a whole-house fan still legitimately running under a pre-restart
        RF-remote timer as "unwarranted," turned it off, and released ``_pre_fan_hvac_mode``
        (the flag ``_whf_owns_hvac()`` depends on) — letting ``apply_classification()``
        commit the thermostat to Cool mode moments later with nothing left to stop it (a
        real AC/whole-house-fan mutex violation). Extracted to its own method so this exact
        predicate can be unit tested directly.
        """
        return (
            is_untracked
            and not self._startup_coalesce_active
            and not self.automation_engine._fan_override_active
            and not self.automation_engine._grace_active
            # Issue #1545: the running blower is Climate Advisor's own fireplace circulation (Issue #1587: or a blower
            # balancing test)
            and self.automation_engine._ca_circulation_owns_blower() is not True
        )

    def _should_run_regular_cycle_nat_vent_check(self) -> bool:
        """Whether the regular-cycle ``check_natural_vent_conditions()`` call should fire now.

        Issue #670: same bug class as #627 above, a different call site. This check can
        activate real hardware (the WHF) and had no ``_startup_coalesce_active`` gate at
        all — unlike every sibling override-detection check in this file. HA-restart-
        triggered extra coordinator refreshes (fan-state listener churn) gave this
        ungated call multiple chances to activate nat-vent for real before
        ``_do_startup_coalesce()``'s ``reconcile_fan_on_startup()`` — the single-shot,
        purpose-built startup-reconciliation mechanism (#321/#327) — had run, so the
        reconciliation's own decision arrived minutes late and against a fan state it
        never actually chose. Extracted to its own method so this exact predicate can be
        unit tested directly, matching ``_should_run_untracked_fan_backstop``'s pattern.
        """
        return self._any_sensor_open() and not self._suppress_during_startup_coalescing(
            "check_natural_vent_conditions (regular cycle)"
        )

    def _should_run_regular_cycle_window_cooling_check(self) -> bool:
        """Whether the regular-cycle ``check_window_cooling_opportunity()`` call should fire now.

        Issue #670: sibling gap to ``_should_run_regular_cycle_nat_vent_check`` above, same
        file, same missing gate, same fix. This check can command real AC and was never
        observed live only because it's independently gated to ``day_type == "hot"`` — the
        gap is real, just not yet triggered on a warm day.
        """
        return bool(self._today_record) and not self._suppress_during_startup_coalescing(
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

    def _derive_thermostat_fan_running_for_reconcile(self, *, fan_mode_attr: str, hvac_action_attr: str) -> bool:
        """Archetype-aware 'is a fan running' signal for reconcile_fan_on_startup() (Issue #423).

        Every caller of reconcile_fan_on_startup() previously derived this signal purely from
        the thermostat's own fan_mode/hvac_action attributes, regardless of configured fan_mode.
        That's correct for FAN_MODE_HVAC (the thermostat's own blower IS the fan), but wrong for
        FAN_MODE_WHOLE_HOUSE — a physically separate switch/relay whose real state the
        thermostat's attributes say nothing about. A thermostat-internal fan-schedule blip could
        (and did — Issue #423) cause reconcile to "adopt" a whole-house fan that was never
        actually turned on, permanently wedging _fan_active=True with no physical entity state
        ever changing to trigger the normal _async_fan_entity_changed() self-correction.

        FAN_MODE_HVAC: thermostat attributes ARE the fan — trust them, unchanged.
        FAN_MODE_WHOLE_HOUSE: use _get_fan_physical_state() (the real configured WHF entity)
            when fan_state_feedback is enabled. With no physical reading (command-only mode, or
            an unreadable entity) use Climate Advisor's own record of the fan (_fan_active), the
            only reading it has and the one the fan cards use (Issue #1500). The thermostat
            signal says nothing about a whole-house fan: under whole_house_fan the blower is the
            occupant's equipment, not CA's fan (#1197). Reading it here made every AC/heat cycle
            that ended with the blower "on" look like an unwarranted whole-house fan, so CA sent
            a needless turn-off, logged a nat-vent exit and armed the #790 lockout (and, in
            observe-only, left a stale "running" flag, Issue #1499).
        FAN_MODE_BOTH: ORs both signals. This is a strict superset of the old (wrong) behavior,
            not a true per-device model — the WHF and HVAC blower can genuinely be in different
            states and a single boolean can't represent that. Tracked as a known gap in a
            separate follow-up issue; do not treat this as a full BOTH-archetype fix.
        """
        fan_mode = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        thermostat_signal = is_thermostat_fan_physically_active(
            fan_mode_attr, hvac_action_attr, profile=self._fan_profile()
        )
        if fan_mode == FAN_MODE_HVAC:
            return thermostat_signal
        if fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            physical = self._get_fan_physical_state()
            if physical is not None:
                return physical if fan_mode == FAN_MODE_WHOLE_HOUSE else (physical or thermostat_signal)
            if fan_mode == FAN_MODE_WHOLE_HOUSE:
                # Issue #1500: CA's own record, never the blower -- a run CA started or the occupant's recorded run
                # (live, or persisted across a restart and waiting to be re-armed by this reconcile, #1045).
                ae = self.automation_engine
                return bool(ae._fan_active or ae._fan_override_active or ae._pending_override_rearm_end is not None)
            return thermostat_signal  # unsupported `both` (#1175): unchanged
        return thermostat_signal

    async def _initialize_hvac_session_from_current_state(
        self, climate_state: Any, *, entity: str | None = None
    ) -> None:
        """Late-start HVAC session when HA restarted mid-session (Issue #96).

        Sets session start from current time. The thermal observation covers only the
        post-restart portion, by design (Issue #1437): the part of the run before the
        restart is never learned from. In-flight observations are not persisted, and
        resuming one would fit a curve across the blind gap while HA was down, during
        which the thermostat kept running and CA cannot see whether the run stopped and
        restarted. A shorter clean observation beats a longer contaminated one.
        Called from _async_update_data() on first update if HVAC is already running.
        """
        action = climate_state.attributes.get("hvac_action", "").lower()
        # owner decision 2026-11-13: only a reported heating/cooling (or the fan_only session) is a session
        if action == "heating":
            session_mode = "heat"
        elif action == "cooling":
            session_mode = "cool"
        elif climate_state.state == "fan_only":
            session_mode = "fan_only"
        else:
            session_mode = None
        _LOGGER.warning(
            "Late-start HVAC session initialized: mode=%s (HVAC was running at HA startup — "
            "session duration will be shorter than actual)",
            session_mode,
        )
        # Issue #912: resolve session_mode before arming any timer so a restart mid
        # fan_only session reconciles into thermostat_fan_only_runtime_minutes, not
        # hvac_runtime_minutes — previously _hvac_on_since was set unconditionally here
        # regardless of mode.
        self._hvac_session_mode = session_mode
        _owner = entity if entity is not None else getattr(climate_state, "entity_id", None)
        self._hvac_session_entity = _owner if isinstance(_owner, str) else None  # Issue #1546
        if session_mode in self._RUNTIME_TRACKING:
            self._start_runtime_timer(session_mode)
        if session_mode in ("heat", "cool"):
            self.cycles.start_midrun(session_mode, climate_state)
            await self.observations.start_hvac(session_mode)

    def _read_thermostat_setpoint_f(self, state: Any, mode: str) -> float | None:
        """The thermostat's setpoint for ``mode`` ("heat"/"cool") in internal °F, or None.

        Single-setpoint ``temperature`` first, else the heat_cool low/high pair (Issue #1048:
        climate entities expose ``temperature``, not ``target_temperature``).
        """
        unit = self.config.get("temp_unit", "fahrenheit")
        setpoint: float | None = pick_setpoint(lambda attr: read_state_temp_f(state, attr, unit), mode)
        return setpoint

    # ------------------------------------------------------------------
    # Issue #1233 - coast overshoot (peak after heat-off / trough after cool-off)
    # ------------------------------------------------------------------

    def _away_exception_action(self) -> tuple[str, i18n.Msg] | None:
        """ "For you" while nobody is home and the house is not on its Away or Vacation temperatures, else None: every
        thermostat completely off (Issue #1985: it is not "holding steady"), or an arrival being prepared (#1981)."""
        if self._occupancy_mode not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            return None
        off = self.away_off.status_line()
        if (
            off is not None
            and off.msg is not None
            and off.code in ("away_full_off", "away_restart_off", "away_restart_on")
        ):
            return off.code, i18n.Msg("status.next_action.tou_hold", hold=off.msg)
        if off is not None and off.msg is not None and off.code == "away_full_off_outage":
            return off.code, off.msg  # not "nothing needs you": a thermostat stopped responding
        arrival = getattr(self, "arrival", None)
        ready = arrival.status_params() if arrival is not None else None
        if ready is None:
            return None
        return "arrival", i18n.Msg("status.next_action.tou_hold", hold=i18n.Msg(_AUTO_STATUS_KEYS["arrival"], **ready))

    def _compute_next_action(
        self,
        c: DayClassification | None,
        *,
        indoor_temp: float | None = None,
        outdoor_temp: float | None = None,
        windows_physically_open: bool = False,
        ae: AutomationEngine | None = None,
    ) -> CodedText:
        """Compute the next recommended human action for display (English text + ``code`` + ``msg``).

        Every window/fan cooling (or heating) suggestion is gated on ONE live direction
        rule, ``_outdoor_direction_ok()`` against the band the thermostat is armed with
        (Issues #428, #1211, #1276) -- the same rule the live windows gate uses -- so this
        display text can never recommend an action that would work against the occupant's
        actual comfort goal (e.g. "open windows" into a house at its floor with the heat on).
        """
        unit = self.config.get("temp_unit", "fahrenheit")
        comfort_cool = comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL)
        fan_mode = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        fan_enabled = fan_mode != FAN_MODE_DISABLED

        _LOGGER.info(
            "Next-action evaluation: zone=%s day_type=%s indoor=%s outdoor=%s windows_open=%s"
            " nat_vent=%s economizer=%s override=%s grace=%s paused_by_door=%s occupancy=%s",
            self.config.get("climate_entity"),
            c.day_type if c else "none",
            f"{indoor_temp:.1f}" if indoor_temp is not None else "?",
            f"{outdoor_temp:.1f}" if outdoor_temp is not None else "?",
            windows_physically_open,
            ae._natural_vent_active if ae else "?",
            ae.economizer_session_active if ae else "?",
            ae._manual_override_active if ae else "?",
            ae._grace_active if ae else "?",
            ae.is_paused_by_door if ae else "?",
            self._occupancy_mode,
        )

        # Issue #1692: while the humid-air guard blocks, no branch may invite the occupant to open the windows (the
        # same verdict the fan starts and the windows gate read); an open window is told to close (below).
        _humid = self._humid_blocks()
        _humid_dp = _humid.outdoor_dp_f if _humid is not None else None
        # Issue #1867: the same while the user's "Outdoor air not suitable" entity is on (worded first).
        _outdoor_air = self._outdoor_air_blocked()
        # Issue #1876: open windows would take the bedroom below the sleep floor before morning (bedtime advice).
        _bed = self.window_advice.bedtime_advice()
        _bed_wake_f = _bed.projected_wake_f if _bed is not None and _bed.close_before_bed else None
        _bed_room = self.window_advice.bedtime_room()

        def _decide(code: str, msg: i18n.Msg | str, *, warn: bool = False, **ctx: Any) -> CodedText:
            # ``msg`` is a catalog message, or plain text another module still produces (the timeline card).
            # A str subclass from another module (timeline_surfaces.CardText) carries its message on ``.msg``: keep it,
            # because the harness's advises_opening (Q6) and the ``_msg`` sibling read the card's message key.
            result = (
                CodedText(code, msg)
                if isinstance(msg, i18n.Msg)
                else CodedText(code, getattr(msg, "msg", None), text=msg)
            )
            if _outdoor_air and (advises_opening(result) or code == "outdoor_not_cooler"):
                # "isn't cooler yet" would blame the temperature; the user's own reason is the one that holds
                ctx = {**ctx, "withdrawn": code}
                code = "keep_closed_outdoor_air"
                result = CodedText(code, i18n.Msg("status.next_action.keep_closed_outdoor_air"))
            elif _bed_wake_f is not None and advises_opening(result):
                ctx = {**ctx, "withdrawn": code, "projected_wake": f"{_bed_wake_f:.2f}"}
                code = "keep_closed_tonight"
                result = CodedText(
                    code, i18n.Msg("status.next_action.keep_closed_tonight", room=_bed_room, temp=_tmp(_bed_wake_f))
                )
            elif _humid_dp is not None and advises_opening(result):
                ctx = {**ctx, "withdrawn": code, "outdoor_dp": f"{_humid_dp:.2f}"}
                code = "keep_closed_humid"
                result = CodedText(code, i18n.Msg("status.next_action.keep_closed_humid", dew_point=_tmp(_humid_dp)))
            ctx_str = " ".join(f"{k}={v}" for k, v in ctx.items())
            (_LOGGER.warning if warn else _LOGGER.info)("Next-action: %s (%s)", result, ctx_str)
            return result

        def _tmp(value: float) -> i18n.Temp:
            return i18n.Temp(value, unit)

        def _close_windows_msg(od: float, id_: float) -> i18n.Msg:
            return i18n.Msg("status.next_action.close_windows_not_helping", outdoor=_tmp(od), indoor=_tmp(id_))

        def _windows_helping_msg(od: float, id_: float) -> i18n.Msg:
            return i18n.Msg("status.next_action.windows_helping", outdoor=_tmp(od), indoor=_tmp(id_))

        if not c:
            return _decide("waiting_forecast", i18n.Msg("status.next_action.waiting_forecast"))

        # Issue #1404: while a time-of-use bank owns the thermostat the house is being pre-cooled / pre-heated on
        # purpose; the occupant's answer is "nothing", and the card says what the house is held to and until when
        # (the same sentence as Status). Judging "too warm / too cold" against the schedule band here would contradict
        # the thermostat. A bank something defers (door/window, override, nat-vent) is not claimed.
        _bank_hold = self.current_hold()
        _bank_msg = hold_sentence_msg(_bank_hold, unit, lowercase=True) if _bank_hold is not None else None
        if _bank_msg is not None:
            _code = "fireplace_hold" if getattr(_bank_hold, "fireplace", False) else "tou_hold"  # Issue #1545
            return _decide(_code, i18n.Msg("status.next_action.tou_hold", hold=_bank_msg))

        # Nobody home, but the house is not simply on its Away or Vacation temperatures: say what Status says.
        _not_steady = self._away_exception_action()
        if _not_steady is not None:
            return _decide(*_not_steady)

        # Occupancy guards (Issue #527): these answer "what should I do" with "nothing —
        # you're not here," which is legitimate comfort-relevant guidance, not automation
        # mechanism narration, so they stay ahead of the comfort-guidance branches below.
        if self._occupancy_mode == OCCUPANCY_VACATION:
            return _decide("vacation_line", _pick_daily_line(_VACATION_ACTION_MESSAGES, "vacation"))
        if self._occupancy_mode == OCCUPANCY_AWAY:
            return _decide("away_line", _pick_daily_line(_AWAY_ACTION_MESSAGES, "away"))

        # Issue #527: automation-mechanism state (override/grace/pause) used to be
        # narrated here directly, pre-empting the comfort guidance below and duplicating
        # what the Status card already says (_compute_automation_status()). That guard
        # block was removed — this card answers "what should I do for comfort," which is
        # true independent of whether the automation itself is currently paused/grace/
        # confirming. See docs/08-COMPUTATION-REFERENCE.md §9d for the prior (Issue #495)
        # instance of this exact duplication class, and CLAUDE.md's card-ontology table.

        now = dt_util.now().time()
        # Issue #1136: judge "too warm / too cold" against the band the thermostat is armed
        # with right now (sleep at night, setback away -- the engine's one resolver), not the
        # flat daytime comfort_heat/comfort_cool config values. Issue #1094: the resolver's awake
        # edges are awake_comfort_edges(), so the Prefer savings margin is already included.
        # With an engine the read goes through its _resolved_comfort_band() -- the same call (and the TOU
        # away/vacation expansion the thermostat is armed with, Issue #1080) the restore, override matching
        # and the status API use; without one, the bare resolver.
        if ae is not None:
            _armed = decide_sync(self, ae._resolved_comfort_band, c)
        else:
            _armed = resolve_active_band(
                c,
                self.config,
                occupancy_mode=self._occupancy_mode,
                now=dt_util.now(),
            )
        _armed_heat, _armed_cool = _armed.floor, _armed.ceiling
        # Issues #1211/#1276: ONE direction rule for every branch of this card (the windows-day evening branch
        # used the raw "outdoor cooler than indoor" test and told a house at its floor with the heat on to open
        # up). Stage B of the shared outside-air rule plus the thermostat's swing at a held edge, applied to the
        # band the thermostat is ARMED with (the gate uses the configured band and no held-edge margin, so the two
        # can differ when Prefer savings widens the band or the house sits within a swing of a held edge). The card
        # follows this live direction; the briefing follows the classifier's forecast answer, so the two can
        # legitimately differ for part of a day.
        direction_ok = self._outdoor_direction_ok(outdoor_temp, indoor_temp, _armed_heat, _armed_cool, humid=_humid)
        # Air going the wrong way: cooler air into a house the heat is holding (or warmer air into one the AC is).
        heat_side_veto = outdoor_temp is not None and indoor_temp is not None and outdoor_temp < indoor_temp
        if _outdoor_air and windows_physically_open:
            # Issue #1867: the user says the outdoor air is not suitable and it is coming in through the open windows.
            return _decide("close_windows_outdoor_air", i18n.Msg("status.next_action.close_windows_outdoor_air"))
        if _humid_dp is not None and windows_physically_open:
            # Issue #1692: humid air is coming in through the open windows; the thermostat stays off while they are
            # open, so closing them is the occupant's move (the close-the-windows notice says the same).
            return _decide(
                "close_windows_humid",
                i18n.Msg("status.next_action.close_windows_humid", dew_point=_tmp(_humid_dp)),
                outdoor_dp=f"{_humid_dp:.2f}",
            )

        if _bed_wake_f is not None and windows_physically_open and not _in_sleep_window(dt_util.now(), self.config):
            # Issue #1876: advice only -- Climate Advisor cannot close windows. One sentence with the notice; before
            # bed only (review A-F1: inside the night the card never says "before bed").
            return _decide(
                "close_windows_before_bed",
                i18n.Msg("status.next_action.close_windows_before_bed", room=_bed_room, temp=_tmp(_bed_wake_f)),
                projected_wake=f"{_bed_wake_f:.2f}",
            )

        # Issue #817: prefer the ODE-adjusted cutoff (self.window_advice.plan, the same
        # value the briefing/TLDR table and the Next Automation card read) over the
        # static classifier close time — this card previously always used the static
        # hour, which could disagree with what "Today's Strategy" told the occupant.
        # Falls back to c.window_close_time when no plan is cached (e.g. before the
        # first cycle) or it has no cutoff for today.
        _plan = self.window_advice.plan
        _effective_close_time = resolve_with_fallback(
            _plan.get("nat_vent_cutoff") if _plan else None, c.window_close_time
        )

        # Issue #1230 R3b: the operation timeline is the plan. A window step it holds for today IS the card (its time is
        # the step's; the live direction rule only turns "open now" into "keep closed" when the reading disagrees).
        # Without a window step the plan has no window advice today, so no branch below may invite the occupant to
        # open up. No timeline at all (a partially built coordinator, the first moments before a classification):
        # the previous computation stays as the degraded path.
        _tl = self.timeline.shown(live=False)
        timeline_mode = _tl is not None
        if _tl is not None:
            _got = window_card_text(
                _tl,
                dt_util.now(),
                CardLive(
                    unit=unit,
                    indoor=indoor_temp,
                    outdoor=outdoor_temp,
                    windows_open=bool(windows_physically_open),
                    direction_ok=bool(direction_ok),
                    heat_side_veto=bool(heat_side_veto),
                    armed_heat=_armed_heat,
                    armed_cool=_armed_cool,
                    humid_dp_f=_humid_dp,
                ),
            )
            if _got is not None:
                return _decide("window_card", _got[0], step=_got[1].id)

        if c.windows_recommended:
            if not timeline_mode and c.window_open_time and now < c.window_open_time:
                return _decide(
                    "open_windows_at", i18n.Msg("status.next_action.open_windows_at", t=_clock_time(c.window_open_time))
                )
            elif not timeline_mode and _effective_close_time and now < _effective_close_time:
                return _decide(
                    "close_windows_by",
                    i18n.Msg("status.next_action.close_windows_by", t=_clock_time(_effective_close_time)),
                )
            elif now >= time(ECONOMIZER_EVENING_START_HOUR, 0):
                if windows_physically_open:
                    if outdoor_temp is not None and indoor_temp is not None and not direction_ok:
                        if heat_side_veto:
                            return _decide(
                                "close_windows_hold_heat",
                                i18n.Msg(
                                    "status.next_action.close_windows_hold_heat",
                                    outdoor=_tmp(outdoor_temp),
                                    indoor=_tmp(indoor_temp),
                                ),
                                outdoor=outdoor_temp,
                                indoor=indoor_temp,
                            )
                        return _decide(
                            "close_windows_not_helping",
                            _close_windows_msg(outdoor_temp, indoor_temp),
                            outdoor=outdoor_temp,
                            indoor=indoor_temp,
                        )
                    return _decide("windows_open_all_set", i18n.Msg("status.next_action.windows_open_all_set"))
                if outdoor_temp is not None and indoor_temp is not None:
                    if direction_ok and outdoor_temp < indoor_temp and not timeline_mode:
                        return _decide(
                            "open_windows_cooler",
                            i18n.Msg(
                                "status.next_action.open_windows_cooler",
                                outdoor=_tmp(outdoor_temp),
                                indoor=_tmp(indoor_temp),
                            ),
                            outdoor=outdoor_temp,
                            indoor=indoor_temp,
                        )
                    if heat_side_veto:
                        return _decide(
                            "keep_closed_hold_heat",
                            i18n.Msg(
                                "status.next_action.keep_closed_hold_heat",
                                outdoor=_tmp(outdoor_temp),
                                floor=_tmp(_armed_heat),
                            ),
                            outdoor=outdoor_temp,
                            indoor=indoor_temp,
                        )
                    return _decide(
                        "keep_closed_not_cooler",
                        i18n.Msg(
                            "status.next_action.keep_closed_not_cooler",
                            outdoor=_tmp(outdoor_temp),
                            indoor=_tmp(indoor_temp),
                        ),
                        outdoor=outdoor_temp,
                        indoor=indoor_temp,
                    )
                if not timeline_mode:
                    return _decide("open_windows_maybe", i18n.Msg("status.next_action.open_windows_maybe"))

        if c.day_type == DAY_TYPE_HOT:
            # Issue #876: threshold formula and morning-close/evening-open times now
            # share the same nat_vent_plan-derived values the briefing renders
            # (self.window_advice.plan, the single per-cycle computation — see
            # window_advice.compute_plan()), routed through the same
            # resolve_with_fallback() helper, instead of this card independently
            # recomputing `comfort_cool + ECONOMIZER_TEMP_DELTA` and hardcoding the
            # static ECONOMIZER_MORNING_END_HOUR/ECONOMIZER_EVENING_START_HOUR hours a
            # third and fourth time.
            #
            # Issue #878: close/open are now resolved TOGETHER via resolve_window_pair()
            # rather than as two independent resolve_with_fallback() calls — this exact
            # card had the identical unguarded-pairing shape as the briefing incident
            # #878 fixed (a late dynamic close paired with an earlier static-fallback
            # open), just not yet observed live here. resolve_window_pair() drops the
            # open time rather than ever displaying one before the close it pairs with.
            threshold = comfort_cool + ECONOMIZER_TEMP_DELTA
            _hot_plan = self.window_advice.plan
            _close_dt = _hot_plan.get("nat_vent_cutoff") if _hot_plan else None
            _close_time, _evening_open_time = resolve_window_pair(
                _close_dt,
                c.window_opportunity_morning_end,
                _hot_plan.get("evening_open_time") if _hot_plan else None,
                c.window_opportunity_evening_start,
            )
            # Issue #878-followup: the ODE crossing scan is forward-only from "now", so
            # when the close condition is already true at compute time, nat_vent_cutoff
            # is just the nearest future grid point — not a real deadline. `now <
            # _close_time` would still read True for the next ~30 min and tell the
            # occupant windows are fine to keep open, when outdoor actually rose past
            # indoor hours earlier (the real, unrecoverable morning crossing). Treat an
            # already-reached cutoff as already past, regardless of the literal comparison.
            _already = _close_dt is not None and bool(_hot_plan and _hot_plan.get("nat_vent_cutoff_already_reached"))
            if (
                not timeline_mode
                and c.window_opportunity_morning
                and _close_time is not None
                and now < _close_time
                and not _already
            ):
                return _decide(
                    "hot_open_until",
                    i18n.Msg(
                        "status.next_action.hot_open_until", threshold=_tmp(threshold), t=_clock_time(_close_time)
                    ),
                )
            elif (
                not timeline_mode
                and c.window_opportunity_evening
                and _evening_open_time is not None
                and now >= _evening_open_time
            ):
                return _decide(
                    "hot_open_from",
                    i18n.Msg("status.next_action.hot_open_from", t=_clock_time(_evening_open_time)),
                )
            if ae is not None and (ae._natural_vent_active or ae.economizer_session_active):
                return _decide("nothing_to_do", "-")
            return _decide("keep_windows_blinds_closed", i18n.Msg("status.next_action.keep_windows_blinds_closed"))
        elif c.day_type == DAY_TYPE_COLD:
            if windows_physically_open:
                if not _zone_service_of(self).heat:
                    # Issue #1544 (mirror): no heater here (cool-only, a heat lockout, the season): keep the warmth in.
                    return _decide("close_up_keep_warmth", i18n.Msg("status.next_action.close_up_keep_warmth"))
                return _decide("close_doors_heater", i18n.Msg("status.next_action.close_doors_heater"))
            return _decide("keep_doors_closed", i18n.Msg("status.next_action.keep_doors_closed"))

        # WARM/MILD/COOL fallback: symmetric cooling-direction and heating-direction
        # checks, both gated on the one live direction rule above (Issues #428, #1211, #1276).
        cooling_needed = indoor_temp is not None and indoor_temp > _armed_cool
        heating_needed = indoor_temp is not None and indoor_temp < _armed_heat

        if cooling_needed:
            indoor_f = cast(float, indoor_temp)  # cooling_needed implies a reading
            if ae is not None and (ae._natural_vent_active or ae.economizer_session_active):
                return _decide("nothing_to_do", "-")
            if windows_physically_open:
                if outdoor_temp is not None and not direction_ok:
                    return _decide(
                        "close_windows_not_helping",
                        _close_windows_msg(outdoor_temp, indoor_f),
                        outdoor=outdoor_temp,
                        indoor=indoor_f,
                    )
                if outdoor_temp is not None:
                    return _decide("windows_helping", _windows_helping_msg(outdoor_temp, indoor_f))
                return _decide("windows_open_all_set", i18n.Msg("status.next_action.windows_open_all_set"))
            if outdoor_temp is None:
                return _decide(
                    "indoor_no_outdoor",
                    i18n.Msg("status.next_action.indoor_no_outdoor", indoor=_tmp(indoor_f)),
                    indoor=indoor_f,
                )
            if direction_ok and timeline_mode:
                # Issue #1230 R3b (owner redesign 2026-11-06): air that would help right now, but the plan holds no
                # window period. Say what the occupant can do AND that it is unplanned, never an invitation phrased as
                # plan advice ("Open windows ..." is reserved for a window step the timeline holds; the plan and the
                # briefing still say no window period today). What the AC does next is the Status and Next Automation
                # cards' job.
                return _decide(
                    "opening_would_help",
                    i18n.Msg(
                        "status.next_action.opening_would_help", outdoor=_tmp(outdoor_temp), indoor=_tmp(indoor_f)
                    ),
                    outdoor=outdoor_temp,
                    indoor=indoor_f,
                )
            if direction_ok:
                return _decide(
                    "open_windows_cooler_fan",
                    i18n.Msg(
                        "status.next_action.open_windows_cooler_fan",
                        fan="yes" if fan_enabled else "no",
                        outdoor=_tmp(outdoor_temp),
                        indoor=_tmp(indoor_f),
                    ),
                    outdoor=outdoor_temp,
                    indoor=indoor_f,
                )
            return _decide(
                "outdoor_not_cooler",
                i18n.Msg("status.next_action.outdoor_not_cooler", outdoor=_tmp(outdoor_temp), indoor=_tmp(indoor_f)),
                outdoor=outdoor_temp,
                indoor=indoor_f,
            )

        if heating_needed:
            indoor_f = cast(float, indoor_temp)  # heating_needed implies a reading
            if windows_physically_open:
                if not _zone_service_of(self).heat:
                    # Issue #1544 (mirror): there is no heater to enable; closing up keeps what warmth the house has.
                    return _decide("close_up_keep_warmth", i18n.Msg("status.next_action.close_up_keep_warmth"))
                return _decide("close_windows_heater", i18n.Msg("status.next_action.close_windows_heater"))
            if outdoor_temp is not None and direction_ok and not timeline_mode:
                return _decide(
                    "open_briefly_warmer",
                    i18n.Msg(
                        "status.next_action.open_briefly_warmer", outdoor=_tmp(outdoor_temp), indoor=_tmp(indoor_f)
                    ),
                    outdoor=outdoor_temp,
                    indoor=indoor_f,
                )
            return _decide(
                "keep_closed_hold_heat_indoor",
                i18n.Msg("status.next_action.keep_closed_hold_heat_indoor", indoor=_tmp(indoor_f)),
                indoor=indoor_f,
            )

        return _decide("comfortable", i18n.Msg("status.next_action.comfortable"))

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
            entry.setdefault("indoor_f", self._get_indoor_temp())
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

        # #437 follow-up: detect a genuine nat-vent True->False exit transition (any of
        # the 5 real exit paths — comfort-floor, away-ceiling,
        # outdoor-rise, reconcile, or all-sensors-closed — this deliberately does NOT
        # enumerate event-type strings, which would silently miss a future exit path)
        # and pull a pending pre-cool trigger earlier if it's still on the stale
        # classification-time schedule.
        _nat_vent_active_now = bool(self.automation_engine._natural_vent_active) if self.automation_engine else False
        if getattr(self, "_nat_vent_was_active", False) and not _nat_vent_active_now:
            self._maybe_reschedule_pre_cool_on_nat_vent_exit()
        self._nat_vent_was_active = _nat_vent_active_now

    def _resolve_active_comfort_band(self) -> tuple[float | None, float | None]:
        """Resolve the currently-active (comfort_heat, comfort_cool) band.

        Issue #481: incident detection previously compared indoor temp against the static
        daytime ``comfort_heat``/``comfort_cool`` config values, even during the sleep window
        (or away/vacation setback) — producing false-positive ``comfort_undertemp`` incidents
        when indoor was correctly within the active sleep band but below the (inapplicable)
        daytime floor. Routes through ``select_comfort_band()`` — the same resolver
        ``api.py``'s ``ca_target_heat``/``ca_target_cool`` fields and ``automation.py``'s
        setpoint-writing handlers already use (Issue #402/#462) — instead of a third
        independent inline implementation of this branch.

        Falls back to the same sleep/day-only heuristic ``api.py`` uses when no classification
        is available yet (e.g. right after HA restart, before the first classification cycle
        completes), matching that precedent rather than inventing a new fallback.
        """
        classification = self.current_classification
        if classification is not None:
            # Issue #1054/#1080: one resolver -- the engine's -- for every read-only surface (the
            # engine is built unconditionally in __init__, so there is no engine-less branch).
            band = decide_sync(self, self.automation_engine._resolved_comfort_band, classification)
            return band.floor, band.ceiling
        return fallback_edges_without_classification(dt_util.now(), self.config)

    def _compute_hvac_control_issues(self) -> list[dict[str, Any]]:
        """Open "thermostat is not following commands" episodes for the Status card (Issue #1049, change 7).

        Occupant outcome: Status used to read "active" while a thermostat that ignored the
        mode request left the house cold. Each entry mirrors the ``invariant_violations``
        shape (``{issue, detail}``); the detail is diagnostic, not an instruction. Entries
        exist only while the engine's episode is open, so they clear on recovery.
        """
        ae: AutomationEngine | None = self.automation_engine  # None on a partially built coordinator (tests)
        if ae is None:
            return []
        now = dt_util.now()

        def _minutes_since(since: Any) -> int | None:
            if isinstance(since, datetime):
                return max(0, int(seconds_since(since, now=now) // 60))
            return None

        def _entry(issue: str, msg: i18n.Msg) -> dict[str, Any]:
            # ``detail`` is the English record text; ``detail_msg`` is the translatable form (Issue #1341).
            return {"issue": issue, "detail": i18n.render_en(msg), "detail_msg": msg.to_wire()}

        issues: list[dict[str, Any]] = []
        rec = getattr(ae, "_hvac_write_record", None)
        requested = getattr(rec, "episode_reason", None)
        state = self.hass.states.get(ae.climate_entity)
        live = getattr(state, "state", None)
        # Never show a self-contradicting entry: hidden while the occupant owns the thermostat
        # and whenever the thermostat already reports the mode the entry is about. Shared by
        # mode_not_obeyed and (Issue #1121) command_failing.
        user_owns = bool(ae._manual_change_protected())

        def _contradicted(mode: str) -> bool:
            # Issue #1756: a heat-only "auto" that holds the setpoint CA sent is not a contradiction either
            return user_owns or live == mode or ae.live_mode_aligned_via_setpoint(mode) is True

        if isinstance(requested, str) and requested and not _contradicted(requested):
            mins = _minutes_since(getattr(rec, "mismatch_since", None))
            if mins is not None:
                msg = i18n.Msg(
                    "notify.control_mode_not_obeyed_for",
                    requested=hvac_mode_word(requested),
                    live=hvac_mode_word(live),
                    minutes=mins,
                )
            else:
                msg = i18n.Msg(
                    "notify.control_mode_not_obeyed", requested=hvac_mode_word(requested), live=hvac_mode_word(live)
                )
            issues.append(_entry("mode_not_obeyed", msg))
        failed_mode = getattr(ae, "_hvac_cmd_fail_mode", None)
        if getattr(ae, "_hvac_cmd_fail_announced", None) and isinstance(failed_mode, str) and failed_mode:
            # Issue #1121: held until the episode is >= HVAC_CMD_FAIL_BANNER_MIN_AGE_MIN old
            # (one brief error the next command fixes never shows), and hidden when it would
            # contradict the thermostat. The ERROR log and the incident are not held.
            mins = _minutes_since(getattr(ae, "_hvac_cmd_fail_since", None))
            if mins is not None and mins >= HVAC_CMD_FAIL_BANNER_MIN_AGE_MIN and not _contradicted(failed_mode):
                issues.append(
                    _entry(
                        "command_failing",
                        i18n.Msg("notify.control_command_failing", mode=hvac_mode_word(failed_mode), minutes=mins),
                    )
                )
        # Issue #1048 change 9: the comfort stall entry. Hidden while a mode-not-obeyed
        # episode is open -- that entry already says why the equipment is not running.
        stall = self.comfort_stall.status
        if isinstance(stall, dict) and stall and not any(i["issue"] == "mode_not_obeyed" for i in issues):
            issues.append(dict(stall))
        return issues

    def _note_equipment_activity(self, *actions: Any, now: datetime | None = None) -> None:
        """Stamp "heating/cooling equipment was active" for the direction(s) in ``actions``.

        The per-direction runtime signal the comfort stall alert needs (Issue #1048 change 9).
        ``hvac_runtime_minutes`` sums heat and cool and is only flushed at session end, so it
        cannot answer "has heating run recently?"; this records the last equipment-active
        ``hvac_action`` per direction instead. Only ``hvac_action`` counts (a thermostat
        mode of heat/cool says nothing about the equipment).
        """
        for action in actions:
            direction = {"heating": "heat", "cooling": "cool"}.get(action.lower()) if isinstance(action, str) else None
            if direction is None:
                continue
            if self._equipment_last_active is None:
                self._equipment_last_active = {}
            stamp = now or dt_util.now()
            self._equipment_last_active[direction] = stamp
            # Issue #1073 (S4): ONE "last ran" source. This event-driven stamp (every thermostat
            # hvac_action event) also feeds the engine's persisted ISO fields, which the 30-min
            # cycle writer in _async_update_data() otherwise only refreshes at cycle grain. The
            # engine's minutes_since_equipment_ran() reads those fields (restored after restart).
            ae = getattr(self, "automation_engine", None)
            if ae is not None:
                ae.note_equipment_ran(direction, stamp)
                # Issue #1194 (a): the thermostat starting after an offset raise is the loop's actuation feedback.
                ae.note_remote_offset_actuation(direction, stamp)
        # Issue #1872 (review B#5): the heating-run record (recent-heating start guard) is fed from this hook, for the
        # whole zone: with two sources what any of them does (zone_hvac_action), else the reported action (the first
        # argument is the new one). Only hvac_action counts.
        ae = getattr(self, "automation_engine", None)
        if ae is not None and actions:
            zone = ae.zone_hvac_action() if self.sources.router is not None else actions[0]
            if isinstance(zone, str) and zone:
                ae.note_heating_state(zone.lower() == "heating", now or dt_util.now())

    def _comfort_score_band_now(self) -> tuple[float, float]:
        """The (low, high) range the Comfort Score judges indoor against right now (Issue #1107).

        Occupant outcome: a planned sleep/away setback the person configured is not counted
        as discomfort. Uses this cycle's resolved target band (``_target_band_lower_upper_now()``
        -- the same band the chart draws, Issue #514), so a minute only counts as a
        violation when indoor is outside the range Climate Advisor is actually holding.
        Falls back to the static ``comfort_heat``/``comfort_cool`` while no band has been
        resolved (``(None, None)``: before the first cycle's band, or a weather source with
        no hourly forecast) -- i.e. exactly the pre-#1107 behaviour, never a guess.
        """
        lower, upper = self._target_band_lower_upper_now()
        if lower is None or upper is None:
            return (
                float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT)),
                float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
            )
        return float(lower), float(upper)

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
        deferred bank included) or on any fault: the caller keeps ``_comfort_score_band_now()``. Score only.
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

    def _is_nat_vent_tolerated_deviation(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """True if this comfort-band deviation is expected nat-vent cycling tolerance, not a violation.

        WHF nat-vent cycling (see automation.py's nat_vent_temperature_check()) is designed to
        let indoor oscillate slightly past the comfort_heat/comfort_cool band edges — the fan
        cycles on/off around a midpoint using the same CONF_NAT_VENT_HYSTERESIS_F hysteresis band.
        A momentary deviation within that hysteresis tolerance, while a nat-vent session is
        actively running, is the system successfully exercising control (CLAUDE.md
        "Goal-Oriented Comfort Model", Issue #74) — not a comfort failure. Only used to gate
        false-positive detection (incident emission, violation-minute accumulation); it does not
        change the underlying >0.5°F trigger threshold or any other decision logic.
        """
        if not (self.automation_engine and self.automation_engine._natural_vent_active):
            return False
        hysteresis = float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
        return (comfort_heat - hysteresis) <= indoor <= (comfort_cool + hysteresis)

    def _learned_swings(self) -> tuple[float | None, float | None]:
        """The learned ``(swing_heat_f, swing_cool_f)`` in degF; ``None`` for a direction not learned yet (#1258)."""
        learning = getattr(self, "learning", None)
        if learning is None:
            return None, None
        try:
            model = learning.get_thermal_model() or {}
        except Exception:
            return None, None

        def _num(value: Any) -> float | None:
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        return _num(model.get("swing_heat_f")), _num(model.get("swing_cool_f"))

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
        swing_heat, swing_cool = self._learned_swings()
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
        if ok and (self._humid_blocks() if humid is _READ_HUMID else humid) is not None:
            return False
        if ok and self._outdoor_air_blocked():
            return False  # Issue #1867: outdoor air the user marked not suitable never helps either
        return ok

    def _is_within_thermostat_hysteresis(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """True if indoor is out of band only by the thermostat's own learned swing (Issue #1258).

        Occupant outcome: the thermostat is deliberately letting the room drift about its swing past the setpoint
        before it starts the equipment - a configured state, not a comfort failure - so it must not raise an
        incident or count violation minutes. Only while the thermostat mode matches the direction (owner rule).
        The rule itself lives in ``swing.within_thermostat_hysteresis``.
        """
        swing_heat, swing_cool = self._learned_swings()
        return within_thermostat_hysteresis(
            indoor, comfort_heat, comfort_cool, swing_heat, swing_cool, self._thermostat_hvac_mode()
        )

    def _remote_loop_view(self) -> RemoteLoopComfortView | None:
        """The engine's view of the remote-sensor outer loop for the comfort detectors (Issue #1678), or None."""
        getter = getattr(getattr(self, "automation_engine", None), "remote_loop_comfort_view", None)
        if not callable(getter):
            return None
        try:
            view = getter()
        except Exception:  # noqa: BLE001 - a comfort-gate read must never break the update cycle
            return None
        return view if isinstance(view, RemoteLoopComfortView) else None

    def _is_loop_tolerated_deviation(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """True if the remote-sensor outer loop is cycling or correcting this reading (Issue #1678).

        Occupant outcome: the bedroom loop lets the room drift one measured swing past the sleep edge before it
        raises the thermostat (its trigger reading is up to one sensor step further out), and the room then needs the
        minutes the equipment runs. That is the loop holding the band, not failing to. ``remote_offset.
        loop_tolerates_deviation`` is the rule (at the cap, gated, stale, Off, or a furnace that never starts: False).
        """
        return loop_tolerates_deviation(
            indoor, comfort_heat, comfort_cool, self._thermostat_hvac_mode(), self._remote_loop_view()
        )

    def _thermostat_setpoint_f(self) -> float | None:
        """The thermostat's single live setpoint (internal degF), or None when unreadable."""
        ae = getattr(self, "automation_engine", None)
        if ae is None:
            return None
        state = self.hass.states.get(ae.climate_entity)
        if state is None:
            return None
        value = read_state_temp_f(state, "temperature", self.config.get("temp_unit", "fahrenheit"))
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    def _is_wake_step_recovery(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """True while the room is only recovering from the band's step at wake time (Issue #1678).

        Occupant outcome: at wake the band steps from the sleep floor to the awake floor while the house is still at
        the sleep floor; the thermostat, set to the new edge, closes that planned gap in minutes. For at most
        ``WAKE_STEP_GRACE_S`` (rule: ``swing.within_band_step_recovery``; it does not need the equipment running at
        the wake instant itself). The cool side mirrors.
        """
        getter = getattr(getattr(self, "automation_engine", None), "wake_band_step", None)
        if not callable(getter):
            return False
        try:
            step = getter()
        except Exception:  # noqa: BLE001 - a comfort-gate read must never break the update cycle
            return False
        if not (isinstance(step, tuple) and len(step) == 3 and isinstance(step[0], ComfortBand)):
            return False
        before, _after, since = step
        swing_heat, swing_cool = self._learned_swings()
        return within_band_step_recovery(
            indoor,
            comfort_heat,
            comfort_cool,
            prev_floor_f=before.floor,
            prev_ceiling_f=before.ceiling,
            seconds_since_step=since,
            max_s=WAKE_STEP_GRACE_S,
            thermostat_mode=self._thermostat_hvac_mode(),
            setpoint_f=self._thermostat_setpoint_f(),
            swing_heat_f=swing_heat,
            swing_cool_f=swing_cool,
        )

    def _is_expected_control_deviation(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """The control tolerances of the comfort gate (everything but nat-vent): the thermostat's own swing
        (Issue #1258), the remote-sensor loop's cycle and correction, and the wake-step recovery (Issue #1678)."""
        return (
            self._is_within_thermostat_hysteresis(indoor, comfort_heat, comfort_cool)
            or self._is_loop_tolerated_deviation(indoor, comfort_heat, comfort_cool)
            or self._is_wake_step_recovery(indoor, comfort_heat, comfort_cool)
        )

    def _is_tolerated_comfort_deviation(self, indoor: float, comfort_heat: float, comfort_cool: float) -> bool:
        """True if this out-of-band reading is expected behaviour, not a comfort failure.

        THE one gate for the incident scan, the ``comfort_violations_minutes`` accumulation and the stall alert:
        nat-vent cycling tolerance (Issue #411) OR the thermostat's own swing (Issue #1258) OR the remote-sensor
        loop's cycle/correction OR the wake-step recovery (Issue #1678) OR an edge the zone does not serve (#1544).
        """
        # Issue #1544: past an edge this zone does not serve (above the ceiling with no cooling, below the floor with
        # no heating: missing equipment, an outdoor lockout or the season). That edge is advisory: the breach is outside
        # what the equipment (or the lockout) allows, never a Climate Advisor failure -- no incident, no Comfort Score
        # minutes, no stall alert.
        # Judged on the DEFENDED view: a side the safety release is running now is judged like any other.
        service = _zone_service_of(self)
        if (indoor > comfort_cool and not service.defends("cool")) or (
            indoor < comfort_heat and not service.defends("heat")
        ):
            return True
        return self._is_nat_vent_tolerated_deviation(
            indoor, comfort_heat, comfort_cool
        ) or self._is_expected_control_deviation(indoor, comfort_heat, comfort_cool)

    def _compute_automation_status(self) -> CodedText:
        """Compute the current automation status (English text + stable ``code`` + translatable ``msg``).

        Issue #1205: the occupant's fan requests that outlive the running grace (the fan-off hold, a fan run) are
        named on the card even when no grace runs at all (the grace branch already adds them via
        ``_grace_status_detail()``).
        """
        core_status: object = self._compute_automation_status_core()  # object: a test double may return a plain string
        if not isinstance(core_status, CodedText):  # a plain string (a test double): no code, no message
            status = CodedText("unknown", None, text=str(core_status))
            if status == "disabled" or status.startswith("starting"):
                return status
        else:
            status = core_status
            if status.code == "disabled" or status.code.startswith("starting"):
                return status
        ae = self.automation_engine
        trigger = getattr(ae, "_last_grace_trigger", None) if getattr(ae, "_grace_active", False) is True else ""
        extra = self._separate_fan_request_detail(ae, trigger if isinstance(trigger, str) else "")
        # The grace branches already carry the fan-request detail (``_grace_status_detail``); never name it twice.
        if not extra or status.fan_detail_included:
            return status
        if status.msg is None:
            return CodedText(status.code, None, text=f"{status}{extra}")
        return CodedText(
            status.code,
            # a non-empty detail is the CodedText ``_separate_fan_request_detail`` builds (its other result is "")
            i18n.Msg("status.auto.with_fan_requests", base=status.msg, requests=cast(CodedText, extra).msg or ""),
        )

    def _compute_automation_status_core(self) -> CodedText:
        """The status before the separate-fan-request detail is added (a ``CodedText``; codes in ``status.auto.*``)."""

        def _status(code: str, **params: Any) -> CodedText:
            return CodedText(code, i18n.Msg(_AUTO_STATUS_KEYS[code], **params))

        if not self._automation_enabled:
            return _status("disabled")
        # Bug 1 (Issue #321): Surface startup coalescing window in status
        if self._startup_coalesce_active:
            # Issue #396: the coalesce check only runs once weather data is available
            # (it lives inside `if forecast:` in _async_update_data()) — if the 5-min
            # timer has already fired but classification still isn't set, the real
            # blocker is the weather entity, not coalescing itself. Without this
            # distinction the status card says "waiting for coalescing" indefinitely
            # with no clue that the actual cause is a weather integration that hasn't
            # come back after restart.
            if self._startup_timer_fired and self._current_classification is None:
                return _status("starting_weather")
            return _status("starting_init")
        # Check if windows are open during a planned window period (not a pause)
        if self.automation_engine._is_within_planned_window_period() and self._any_sensor_open():
            return _status("windows_planned")
        if self.automation_engine.natural_vent_active:
            # Issue #415: no numeric target here. This string is cached for up to
            # update_interval (30 min), but api.py recomputes compute_nat_vent_cycling_band()
            # live on every dashboard poll for the cycling-band line — so a number embedded
            # here can silently drift from the live band across a sleep-window boundary
            # (e.g. cached "71°F" vs. live "64°F–66°F"). The live band is the only place
            # this temperature is shown now; don't reintroduce it here.
            # Issue #540: soft-start is a distinct sub-mode (purge/comfort at parity, not
            # bulk free-cooling) — surfaced here per the Status Card Ontology, since this
            # is the one card where mechanism state belongs.
            if self.automation_engine._nat_vent_soft_start:
                return _status("nat_vent_soft_start")
            return _status("nat_vent")
        if self.automation_engine.is_paused_by_door:
            # Issue #1095: a grace period can be active while door/window-paused (e.g. a
            # fan-off grace holding nat-vent back). This branch used to return first and
            # never mention it, so the one thing blocking free cooling was invisible on the
            # Status card. Same compact "label — duration (ends HH:MM)" shape as the grace
            # branch below; `is True` because tests stub the engine as a bare MagicMock.
            _pae = self.automation_engine
            _grace_on = _pae._grace_active is True
            _grace_note: i18n.Msg | str = (
                i18n.Msg(
                    "status.auto.grace_note",
                    source=str(_pae._last_resume_source or "automation"),
                    detail=msg_of(self._grace_status_detail(_pae)) or "",
                )
                if _grace_on
                else ""
            )
            if self._occupancy_mode == OCCUPANCY_AWAY:
                _paused = _status("paused_away", grace=_grace_note)
            elif self._occupancy_mode == OCCUPANCY_VACATION:
                _paused = _status("paused_vacation", grace=_grace_note)
            else:
                _paused = _status("paused_door_window", grace=_grace_note)
            _paused.fan_detail_included = _grace_on
            return _paused
        # Issue #1985: a thermostat completely off while nobody is home never starts, so it outranks the outage lines
        if self.automation_engine.full_off_now():
            _full_off = self.away_off.status_line()
            if _full_off is not None:
                return _full_off
        # Issue #1983: the thermostat in use stopped responding and the other one is held (the wait, or the choice)
        _outage = self.sources.outage_status()
        if _outage is not None:
            return _outage
        # Issue #1985: a thermostat set to Off while nobody is home (held at a safe temperature, or off)
        if self._occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            _away_off = self.away_off.status_line()
            if _away_off is not None:
                return _away_off
        if self.automation_engine._override_confirm_pending:
            return _status("override_pending")
        # Bug 2 (Issue #321): detect stuck grace before the normal grace-active path
        _ae2 = self.automation_engine
        if _ae2._manual_override_active and not _ae2._grace_active and _ae2._grace_end_time is not None:
            _se = dt_util.parse_datetime(_ae2._grace_end_time)
            if _se is not None and dt_util.now() > _se:
                return _status("override_stuck")
        if self.automation_engine._grace_active:
            if self.automation_engine._resumed_from_pause:
                # Issue #1095: was a bare string with no timing; the resume starts a real
                # grace whose end time the occupant needs. The cause is already in the
                # wording, so only the duration/end clause is appended (same #860 rule).
                if self.automation_engine._fan_remote_timer_hours is not None:
                    return _status("resumed_door_window", remaining="")
                return _status(
                    "resumed_door_window",
                    remaining=msg_of(self._format_grace_remaining(self.automation_engine)) or "",
                )
            source = str(self.automation_engine._last_resume_source or "automation")
            # Issue #625: previously appended the full _last_action_reason sentence here
            # (Issue #620) — for fan-triggered grace periods that duplicated what the Fan
            # (WHF) card already says, and for manual thermostat overrides
            # (_confirm_override() never calls _record_action()) it was blank or a stale
            # leftover from an unrelated earlier action. Use the short _GRACE_TRIGGER_LABELS
            # lookup instead — same compact "cause — duration (ends HH:MM)" shape the Fan
            # (WHF) card already uses. Full detail remains on the Debug tab
            # (_last_action_reason), unaffected by this change.
            # Issue #1095: the label + #860 duration rule below now live in
            # _grace_status_detail() so the door/window-paused branch above shares them.
            # Issue #860: when a Fan (WHF)/(HVAC) remote timer is active
            # (_fan_remote_timer_hours is not None), that card already displays this
            # grace's original duration + expiry ("remote timer: Xh (ends HH:MM)") —
            # sourced from the original RF-remote token. Status's own duration clause is
            # derived from a DIFFERENT field (_grace_duration_seconds, the
            # remaining-from-arm value), which legitimately diverges from the remote-timer
            # token after an HA-restart re-arm (Issue #677: the restart reconcile sets
            # remaining-time into _grace_duration_seconds for real timer scheduling but
            # leaves _fan_remote_timer_hours as the original token for session-identity
            # matching, per Issue #530) — showing both produced two different numbers for
            # what the occupant understands as one timer. Omit Status's clause entirely
            # whenever the Fan card already owns this information; the Fan card becomes
            # the sole source for original setting + expiry in that case. This is a
            # data-driven condition (not a hardcoded trigger-name allowlist) so any future
            # grace-trigger cause that happens to co-occur with an active remote timer is
            # automatically handled correctly with no further maintenance.
            _grace = _status(
                "grace_period",
                source=source,
                detail=msg_of(self._grace_status_detail(self.automation_engine)) or "",
            )
            _grace.fan_detail_included = True
            return _grace
        # Issue #1545: a fireplace burns — heating is held at the Away range (the same sentence every surface quotes);
        # nobody home: the setback applies and cooling and the fans stay off while it burns.
        if self.fireplace.burning:
            _fire_hold = self.current_hold()
            if _fire_hold is not None and _fire_hold.fireplace:
                _fire_msg = hold_sentence_msg(_fire_hold, self.config.get("temp_unit", "fahrenheit"), lowercase=True)
                if _fire_msg is not None:
                    return CodedText("fireplace_hold", _fire_msg)
            elif self._occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
                return _status("fireplace_away")
        # Issue #786: TOU scheduler pre-conditioning — a mechanism reason, per the Status
        # Card Ontology this is the one card it belongs on. Same compact "short label —
        # duration (ends HH:MM)" shape _format_grace_remaining() already established.
        # Issue #1544: a bank the zone cannot run (a lockout, the season, missing equipment) is suppressed (phase 1),
        # so Status never says "pre-cooling" / "pre-heating" for it; the band in force is what the branches below say.
        if self.tou.bank_owns_setpoint():
            # Issue #1404: the same sentence every surface quotes (current_hold()): what the house is pre-cooled /
            # pre-heated to, until when, and the band it goes back to. A bank that something defers (an unconfirmed
            # change, the whole-house fan) is not claimed: the branches below say what is in force. When the hold
            # cannot be resolved the earlier short wording stays.
            _hold = self.current_hold()
            if _hold is not None:
                _sentence = hold_sentence_msg(_hold, self.config.get("temp_unit", "fahrenheit"), lowercase=True)
                if _sentence is not None:
                    return CodedText("tou_hold", _sentence)
            else:
                return _status("tou_precondition", **self.tou.bank_status_params())
        _linked = self._linked_status()
        if _linked is not None:
            return _linked
        if (_early := self.early.status_params()) is not None:
            return _status("early_start", **_early)
        if (_arrival := self.arrival.status_params()) is not None:
            return _status("arrival", **_arrival)
        # Investigation D / Phase 3d: the high-cost period itself (not just the lead time before it), also when the
        # day's plan neither heats nor cools: it says that the schedule was looked at and does not apply.
        if (_high_cost := self.tou.high_cost_status()) is not None:
            return _status(_high_cost[0], **_high_cost[1])
        if self._occupancy_mode == OCCUPANCY_VACATION:
            return _status("active_vacation")
        if self._occupancy_mode == OCCUPANCY_AWAY:
            return _status("active_away")
        if self._occupancy_mode == OCCUPANCY_GUEST:
            return _status("active_guest")
        # Issues #1558/#1565 (lowest priority): a high-cost window whose schedules were all skipped, and why.
        if (_skipped := self.tou.skipped_status_params()) is not None:
            return _status("tou_skipped", **_skipped)
        return _status("active")

    @staticmethod
    def _pred_archive_key(dt: datetime) -> int:
        """Return Unix timestamp floored to nearest 30-min boundary (UTC-safe)."""
        ts = int(dt.timestamp())
        return ts - (ts % 1800)

    def _lookup_pred_archive(self, now_dt: datetime) -> float | None:
        """Return first-written ODE prediction for this 30-min slot (None on cache miss)."""
        return self._pred_archive.get(self._pred_archive_key(now_dt))

    def _select_pred_indoor(self, now_dt: datetime) -> tuple[float | None, str]:
        """Select the pred_indoor value for the chart-log 30-min poll plus its source label.

        First-write-wins archive: pred_indoor reflects the ODE made ~4h ago ("archive").
        Falls back to current ODE[0] only during warmup, the first 4h after restart/install
        ("ode-warmup"). Returns (None, "none") when neither is available. Independent of
        the current indoor reading (Issue #1039).
        """
        archived = self._lookup_pred_archive(now_dt)
        if archived is not None:
            return archived, "archive"
        if self._last_predicted_indoor:
            return self._last_predicted_indoor[0].get("temp"), "ode-warmup"
        return None, "none"

    def _setpoint_of(self, climate_id: str | None) -> float | None:
        """``climate_id``'s live single setpoint in F while it is in heat or cool, else None."""
        unit = self.config.get("temp_unit", "fahrenheit")
        cs = self.hass.states.get(climate_id) if climate_id else None
        if cs is None or cs.state not in ("heat", "cool"):
            return None
        raw_sp = cs.attributes.get("temperature")
        if raw_sp is None:
            return None
        return to_fahrenheit(float(raw_sp), unit)

    def _fan_is_running(self, _status: str | None = None) -> bool:
        """Return True if the fan is running for any reason.

        Covers CA-activated, manual override, and untracked states so that
        chart_log entries correctly reflect fan activity even when CA's own
        _fan_active flag is False (e.g. post-heat blowdown still in progress).

        Issue #510 0.4: accepts an optional pre-computed status string so a caller that
        already invoked ``_compute_fan_status()`` this cycle (e.g. ``_async_update_data_impl``,
        which calls it repeatedly and was producing duplicate WARNING log lines) can pass it
        through instead of triggering another full recomputation. Defaults to None (computes
        fresh, exactly as before) — every other caller is unaffected.
        """
        status = _status if _status is not None else self._compute_fan_status()
        return status not in {"inactive", "disabled"}

    def _fan_physically_running(self, _status: str | None = None) -> bool:
        """Return True iff the fan is physically spinning right now.

        Differs from _fan_is_running() by excluding the
        'nat-vent (session active, fan idle)' state — nat-vent armed but
        between cycles means the session is active but the blower is not on.

        Used for the chart_log ``fan_running`` field so the frontend can
        distinguish a spinning fan from a merely armed nat-vent session.

        Issue #510 0.4: see _fan_is_running()'s docstring — same optional-cache pattern.
        """
        status = _status if _status is not None else self._compute_fan_status()
        return status in {
            "active",
            "running (manual override)",
            "running (untracked)",
            FAN_STATUS_THERMOSTAT,
        }

    @_fan_status_coded
    def _compute_fan_status(self) -> str:
        """Compute the current fan status string (returned as a ``CodedText``: the token, its code and its message).

        Priority order:
        1. CA-activated fan (_fan_active=True) → "active" (or "active (unconfirmed)" briefly,
           see Issue #510 0.1c below)
        2. Manual override → "running (manual override)" / "off (manual override)"
        3. Ground-truth fallback: physical WHF entity, then thermostat fan_mode/hvac_action —
           catches post-restart state, user/Ecobee-initiated fan runs that CA didn't command.
        4. "inactive"

        Issue #510: ground truth (the physical WHF entity, when configured with
        fan_state_feedback) now wins over CA's own internal session flags wherever it's
        available, rather than being consulted only as a last resort — see 0.1b (nat-vent
        branch) and 0.1c (active-unconfirmed settling) below.

        Issue #571: the ground-truth fallbacks (WHF and HVAC/BOTH) route through
        ``resolve_untracked_fan_status()`` — the OFF-direction mirror of 0.1c's ON-direction
        guard. When CA has just cleared its own ownership flags and commanded the fan off,
        the physical/thermostat signal may not have caught up yet; without this guard that
        brief propagation window was misread as an externally-owned fan and force-corrected
        by the ``backstop_30min`` reconcile (see that block's comment below).

        Issue #955: the nat-vent branch (0.1b) gained the identical OFF-direction guard —
        it was left out of #571's scope even though a mid-session nat-vent cycle-off
        (``_natural_vent_active`` stays True) hits that branch, not the ground-truth
        fallback, and needs the same propagation grace window.
        """
        ae = self.automation_engine
        fan_mode = ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode == FAN_MODE_DISABLED:
            return "disabled"
        # Issue #510 0.1b: read ground truth at most once, reused by every branch below that
        # needs it (including the nat-vent session-flag branch, which previously never
        # consulted it at all) — but still lazily, exactly like the pre-#510 code: the
        # override_active+fan_active=True fast path below must NOT trigger a physical-state
        # read at all (an existing, deliberate property this codebase already tests for).
        _physical_on_cache: list[bool | None] = []

        def _physical_on() -> bool | None:
            if not _physical_on_cache:
                _physical_on_cache.append(
                    self._get_fan_physical_state() if fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH) else None
                )
            return _physical_on_cache[0]

        if ae._fan_override_active:
            if ae._fan_active:
                return "running (manual override)"
            # _fan_active=False: check physical state to distinguish
            # "user is running it" from "user turned it on then off"
            if _physical_on() is True:
                return "running (manual override)"
            return "off (manual override)"
        if ae._fan_active:
            if _physical_on() is False:
                # Issue #510 0.1c: a brand-new CA command hasn't had time to propagate to the
                # physical entity yet — that's expected and NOT the bug; only treat this as a
                # stale flag once enough time has passed that ground truth should be trusted.
                if self._is_recent_fan_command(threshold_seconds=30.0):
                    return "active (unconfirmed)"
                _stale_now = dt_util.now()
                _stale_last = getattr(self, "_whf_stale_flag_warned_at", None)
                if _stale_last is None or (_stale_now - _stale_last).total_seconds() >= 60:
                    _LOGGER.warning(
                        "WHF _fan_active=True but physical state=off — possible stale flag after manual stop"
                    )
                    self._whf_stale_flag_warned_at = _stale_now
                return "inactive"
            return "active"
        # Issue #510 0.1b: nat-vent session flag can go stale (still "active" between cycles,
        # or after an external change CA hasn't reconciled) while the fan is genuinely running
        # for an unrelated reason — trust confirmed ground truth over the session flag.
        # Issue #955: also gate this through the same OFF-direction recency guard Issue #571
        # added to the ground-truth-fallback branch below — a mid-session nat-vent cycle-off
        # (_natural_vent_active stays True) hits THIS branch, not that one, and a very recent
        # CA-issued off-command needs the identical propagation grace window here too.
        if ae._natural_vent_active:
            if _physical_on() is True:
                _nv_status = resolve_untracked_fan_status(
                    recent_fan_command=self._is_recent_fan_command(threshold_seconds=30.0),
                    idle_status="nat-vent (session active, fan idle)",
                )
                if _nv_status == "running (untracked)":
                    _LOGGER.info(
                        "WHF nat-vent session flag stale but physical state confirms running — "
                        "displaying running (untracked) instead of trusting the session flag"
                    )
                return _nv_status
            return "nat-vent (session active, fan idle)"
        # WHF ground-truth fallback: reads fan_state_entity (Type 2) or fan_entity (Type 1).
        # Catches post-restart and externally-run WHF when CA's internal flags are all clear.
        if _physical_on() is True:
            return resolve_untracked_fan_status(recent_fan_command=self._is_recent_fan_command(threshold_seconds=30.0))
        # Ground-truth fallback: CA's flag says inactive, but check what the
        # thermostat is actually doing. Catches post-restart and externally-run fan.
        if fan_mode in (FAN_MODE_HVAC, FAN_MODE_BOTH):
            climate_entity_id = self._control_climate_entity()
            cs = self.hass.states.get(climate_entity_id) if climate_entity_id else None
            if cs is not None:
                thermostat_fan_mode = cs.attributes.get("fan_mode", "")
                thermostat_hvac_action = str(cs.attributes.get("hvac_action", "")).lower()
                if is_thermostat_fan_physically_active(
                    thermostat_fan_mode, thermostat_hvac_action, profile=self._fan_profile()
                ):
                    if self.blower_balance_trial_running():
                        return "active"  # Issue #1587: Climate Advisor's blower balancing test or run
                    if ae.is_thermostat_schedule_blower():
                        return FAN_STATUS_THERMOSTAT
                    return resolve_untracked_fan_status(
                        recent_fan_command=self._is_recent_fan_command(threshold_seconds=30.0)
                    )
        return "inactive"

    def _compute_whf_status(self) -> CodedText | None:
        """The WHF status (token + any rate-limit note) as a ``CodedText``, or None when WHF is not configured."""
        token, rate = self._compute_whf_status_parts()
        if token is None:
            return None
        return _fan_status_compound(fan_status_text(token), rate=rate)

    def _compute_whf_status_parts(self) -> tuple[str | None, str | CodedText]:
        """Return WHF-specific status, or None when WHF is not configured.

        Issue #510: same ground-truth-first priority as _compute_fan_status() — see that
        method's docstring and 0.1b/0.1c below for the rationale.

        Issue #874: the stale-flag WARNING below is deduped with a short windowed check
        (same shape as the WINDOWED — not permanent — content-keyed dedup used elsewhere
        in this codebase, e.g. AutomationEngine._recent_duplicate()/Issue #591) so that
        repeated reads of this same real condition within one update cycle (multiple
        consumers reading ATTR_WHF_STATUS, or this function being called more than once
        for the same instant) log the warning once, not once per read.
        """
        ae = self.automation_engine
        fan_mode = ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return None, ""
        physical_on = self._get_fan_physical_state()
        if ae._fan_override_active:
            status = "running (manual override)" if ae._fan_active or physical_on is True else "off (manual override)"
        elif ae._fan_active:
            if physical_on is False:
                if self._is_recent_fan_command(threshold_seconds=30.0):
                    status = "active (unconfirmed)"
                else:
                    _whf_stale_now = dt_util.now()
                    _whf_stale_last = getattr(self, "_whf_stale_flag_warned_at", None)
                    if _whf_stale_last is None or (_whf_stale_now - _whf_stale_last).total_seconds() >= 60:
                        _LOGGER.warning(
                            "WHF _fan_active=True but physical state=off — possible stale flag after manual stop"
                        )
                        self._whf_stale_flag_warned_at = _whf_stale_now
                    status = "inactive"
            else:
                status = "active"
        elif ae._natural_vent_active:
            # Issue #955: same OFF-direction recency guard as _compute_fan_status()'s
            # mirror branch above — a mid-session nat-vent cycle-off stays in this
            # branch (not the ground-truth fallback below) and needs the identical
            # propagation grace window.
            if physical_on is True:
                status = resolve_untracked_fan_status(
                    recent_fan_command=self._is_recent_fan_command(threshold_seconds=30.0),
                    idle_status="nat-vent (session active, fan idle)",
                )
                if status == "running (untracked)":
                    _LOGGER.info(
                        "WHF nat-vent session flag stale but physical state confirms running — "
                        "displaying running (untracked) instead of trusting the session flag"
                    )
            else:
                status = "nat-vent (session active, fan idle)"
        elif physical_on is True:
            status = resolve_untracked_fan_status(
                recent_fan_command=self._is_recent_fan_command(threshold_seconds=30.0)
            )
        else:
            status = "inactive"
        return status, self._whf_rate_limit_suffix(ae)

    def _whf_rate_limit_suffix(self, ae: AutomationEngine) -> str | CodedText:
        """Append '(<direction> pending — 5-min floor, applies at HH:MM:SS)' to the WHF
        status while a toggle is still deferred by the Issue #641 cooldown — Status Card
        Ontology rule: extend the existing card's value string, don't add a new one.
        Returns "" once the cooldown has elapsed; never raises on a mocked/partial engine
        (isinstance guard, matching _format_grace_remaining()'s existing defensive pattern
        for the same reason).

        Issue #649: reworded from the original "(rate-limited Xs ago)", which didn't say
        what was pending or when it would resolve — this names the direction (using the
        same "activate"/"deactivate" strings the fan FSM path already tracks)
        and the exact clock time the deferred toggle will apply.
        """
        until = getattr(ae, "_fan_rate_limited_until", None)
        if not isinstance(until, datetime):
            return ""
        remaining = (until - dt_util.now()).total_seconds()
        if remaining <= 0:
            return ""
        direction = getattr(ae, "_fan_rate_limited_direction", None)
        pending = "on" if direction == "activate" else "off"
        return CodedText("rate_limit", i18n.Msg("status.part.rate_limit", pending=pending, t=_clock_time(until)))

    def _append_indoor_blind_suffix(self, status: str | None, *, card: str) -> str | None:
        """Append the blind-fan note to a Fan (WHF)/(HVAC) card value (Issue #1037).

        Status Card Ontology: extends the existing fan card's value string (no new card), and
        the Status card says nothing about it. Reads the engine's single authoritative
        ``indoor_blind_info`` — never recomputes a deadline (Issues #625/#860/#677). Returns the
        status unchanged for None, for no live episode, and for a mocked/partial engine
        (non-dict ``indoor_blind_info``), matching _whf_rate_limit_suffix()'s defensive shape.

        ``card`` is ``"whf"`` or ``"hvac"``. In FAN_MODE_BOTH one session narrated on both cards
        would be the same fact twice (Status Card Ontology), so only the WHF card carries it.
        """
        if status is None:
            return None
        if card == "hvac" and self.automation_engine.config.get(CONF_FAN_MODE) == FAN_MODE_BOTH:
            return status
        info = getattr(self.automation_engine, "indoor_blind_info", None)
        if not isinstance(info, dict):
            return status
        stop_at = info.get("stop_at")
        if isinstance(stop_at, datetime):
            now = dt_util.now()
            if isinstance(now, datetime) and stop_at <= now:
                # Deadline passed but the stop has not landed (e.g. the Issue #641 rate limiter
                # deferred the fan-off): never advertise a time that is already in the past.
                note = i18n.Msg("status.part.blind_stop_pending")
            else:
                note = i18n.Msg("status.part.blind_stops", t=_clock_time(stop_at))
        else:
            note = i18n.Msg("status.part.blind_no_stop")
        return _fan_status_compound(status, blind=note)

    @_fan_status_coded
    def _compute_hvac_fan_status(self) -> str | None:
        """Return HVAC-fan-blower-specific status (a ``CodedText``), or None when HVAC fan is not configured.

        Issue #571: mirrors _compute_whf_status()'s ground-truth-first shape — including
        the ON-direction "active (unconfirmed)"/stale-flag guard, which this function never
        had until now (unlike its two siblings, which gained it under Issue #510). Reads the
        thermostat fan_mode/hvac_action ground truth via a memoized closure so it's computed
        at most once per call, shared between the ON-direction guard and the OFF-direction
        fallback below.

        Issue #988: brought three more siblings-had-it-first gaps into parity with
        _compute_whf_status()/_compute_fan_status() — the stale-flag WARNING now dedupes on
        the same 60s window as Issue #874's WHF fix (own field, not shared, since FAN_MODE_BOTH
        can have both conditions live at once), and the override-active/nat-vent-idle branches
        now consult _thermostat_fan_on() the same way their WHF counterparts consult
        _physical_on() (Issue #510), instead of trusting a possibly-stale flag unconditionally.
        """
        ae = self.automation_engine
        fan_mode = ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode not in (FAN_MODE_HVAC, FAN_MODE_BOTH):
            return None

        _thermostat_on_cache: list[bool | None] = []

        def _thermostat_fan_on() -> bool | None:
            if not _thermostat_on_cache:
                climate_entity_id = self._control_climate_entity()
                cs = self.hass.states.get(climate_entity_id) if climate_entity_id else None
                if cs is None:
                    _thermostat_on_cache.append(None)
                else:
                    thermostat_fan_mode = cs.attributes.get("fan_mode", "")
                    thermostat_hvac_action = str(cs.attributes.get("hvac_action", "")).lower()
                    _thermostat_on_cache.append(
                        is_thermostat_fan_physically_active(
                            thermostat_fan_mode, thermostat_hvac_action, profile=self._fan_profile()
                        )
                    )
            return _thermostat_on_cache[0]

        if ae._fan_override_active:
            if ae._fan_active:
                return "running (manual override)"
            # _fan_active=False: check ground truth to distinguish
            # "user is running it" from "user turned it on then off" (Issue #988,
            # mirroring _compute_whf_status()'s equivalent branch).
            if _thermostat_fan_on() is True:
                return "running (manual override)"
            return "off (manual override)"
        if ae._fan_active:
            if _thermostat_fan_on() is False:
                if self._is_recent_fan_command(threshold_seconds=30.0):
                    return "active (unconfirmed)"
                _hvac_stale_now = dt_util.now()
                _hvac_stale_last = getattr(self, "_hvac_fan_stale_flag_warned_at", None)
                if _hvac_stale_last is None or (_hvac_stale_now - _hvac_stale_last).total_seconds() >= 60:
                    _LOGGER.warning(
                        "HVAC fan _fan_active=True but thermostat reports fan off — possible"
                        " stale flag after manual stop"
                    )
                    self._hvac_fan_stale_flag_warned_at = _hvac_stale_now
                return "inactive"
            return "active"
        # Issue #988: nat-vent session flag can go stale the same way WHF's can (Issue #510
        # 0.1b) — trust confirmed ground truth over the session flag here too.
        if ae._natural_vent_active:
            if _thermostat_fan_on() is True:
                _nv_status = resolve_untracked_fan_status(
                    recent_fan_command=self._is_recent_fan_command(threshold_seconds=30.0),
                    idle_status="nat-vent (session active, fan idle)",
                )
                if _nv_status == "running (untracked)":
                    _LOGGER.info(
                        "HVAC fan nat-vent session flag stale but thermostat confirms running — "
                        "displaying running (untracked) instead of trusting the session flag"
                    )
                return _nv_status
            return "nat-vent (session active, fan idle)"
        if _thermostat_fan_on() is True:
            if self.fireplace.circulating:
                return FAN_STATUS_FIREPLACE  # Issue #1545: Climate Advisor's fireplace circulation
            if self.blower_balance_trial_running():
                return "active"  # Issue #1587: Climate Advisor's blower balancing test or run
            if ae.is_thermostat_schedule_blower():
                return FAN_STATUS_THERMOSTAT
            return resolve_untracked_fan_status(recent_fan_command=self._is_recent_fan_command(threshold_seconds=30.0))
        return "inactive"

    def _compute_contact_status(self) -> CodedText:
        """Compute the contact sensor summary (English text + ``code`` + ``msg``).

        Issue #1181: a sensor that cannot be read is never summarised as closed -- it is called out with
        what Climate Advisor is doing about it ("held open" when its last real reading was open).
        Codes: ``no_sensors``, ``all_closed``, ``counts`` (open and/or not-responding counts in the message).
        """
        if not self._resolved_sensors:
            return CodedText("no_sensors", i18n.Msg("status.contact.no_sensors"))
        open_count = sum(1 for s in self._resolved_sensors if self._is_sensor_open(s))
        dark = [s for s in self._resolved_sensors if self._sensor_real_reading(self.hass.states.get(s)) is None]
        if open_count == 0 and not dark:
            return CodedText("all_closed", i18n.Msg("status.contact.all_closed"))
        parts: list[i18n.Msg] = [i18n.Msg("status.contact.open", n=open_count)] if open_count else []
        if dark:
            held = sum(1 for s in dark if self._sensor_holds_open(s))
            if held:
                parts.append(i18n.Msg("status.contact.dark_held", n=len(dark), held=held))
            else:
                parts.append(i18n.Msg("status.contact.dark", n=len(dark)))
        msg = parts[0] if len(parts) == 1 else i18n.Msg("status.contact.join", a=parts[0], b=parts[1])
        return CodedText("counts", msg)

    def _compute_contact_details(self) -> list[dict[str, Any]]:
        """Return per-sensor details for contact status attributes.

        Issue #1181: ``unreadable`` / ``last_reading`` / ``treated_as`` say what a dark sensor reads as.
        """
        details = []
        for sensor_id in self._resolved_sensors:
            friendly = sensor_id.split(".")[-1].replace("_", " ").title()
            unreadable = self._sensor_real_reading(self.hass.states.get(sensor_id)) is None
            details.append(
                {
                    "entity_id": sensor_id,
                    "friendly_name": friendly,
                    "open": self._is_sensor_open(sensor_id),
                    "unreadable": unreadable,
                    "last_reading": self._sensor_last_readings().get(sensor_id),
                    "treated_as": "open" if self._sensor_holds_open(sensor_id) else "closed",
                }
            )
        return details

    def _grace_status_detail(self, ae: AutomationEngine) -> str | CodedText:
        """Status-card grace detail: ' — <cause>' plus ' — <duration> (ends HH:MM)' (Issues #625/#860/#1095).

        Single definition used by every Status string that mentions a grace period.
        Issue #860: when a Fan remote timer is active (`_fan_remote_timer_hours` set) the
        Fan card owns the duration/expiry, so only the cause label is returned here.
        """
        _trigger = getattr(ae, "_last_grace_trigger", None) or ""
        _label_key = _GRACE_TRIGGER_LABELS.get(_trigger, "")
        _cause = i18n.Msg("status.part.cause", cause=i18n.Msg(_label_key)) if _label_key else ""
        _fan = msg_of(self._separate_fan_request_detail(ae, _trigger))
        _remaining = "" if ae._fan_remote_timer_hours is not None else msg_of(self._format_grace_remaining(ae))
        if not _cause and _fan is None and not _remaining:
            return ""
        return CodedText(
            "grace_detail",
            i18n.Msg(
                "status.part.grace_detail",
                cause=_cause,
                fan=_fan if _fan is not None else "",
                remaining=_remaining or "",
            ),
        )

    def _separate_fan_request_detail(self, ae: AutomationEngine, trigger: str) -> str | CodedText:
        """Issue #1205: name the occupant's fan request that outlives the running grace (owner decision 2026-11-01).

        "Fan off" and "fan on" are separate requests from a thermostat change; once the thermostat override's grace
        replaces the grace that carried them, the card would otherwise show only the override while CA still keeps
        the fan off (or leaves the occupant's fan running) until the request's own deadline. isinstance guards: tests
        stub the engine as a bare MagicMock.
        """
        now_raw: object = dt_util.now()  # object: tests stub the clock
        if not isinstance(now_raw, datetime):
            return ""
        now = now_raw

        def _at(value: Any) -> i18n.Time | None:
            if not isinstance(value, datetime):
                return None
            try:
                if value <= now:
                    return None
            except TypeError:
                return None
            return _clock_time(value)

        hold_msg: i18n.Msg | str = ""
        run_msg: i18n.Msg | str = ""
        hold_at = _at(getattr(ae, "_fan_off_hold_until", None))
        if hold_at is not None and trigger != "fan_off":
            hold_msg = i18n.Msg("status.part.fan_hold", t=hold_at)
        run_at = _at(getattr(ae, "_fan_override_until", None))
        if (
            run_at is not None
            and trigger != "fan_manual_override"
            and getattr(ae, "_fan_override_active", False) is True
        ):
            run_msg = i18n.Msg("status.part.fan_run", t=run_at)
        if not hold_msg and not run_msg:
            return ""
        return CodedText("fan_requests", i18n.Msg("status.part.fan_requests", hold=hold_msg, run=run_msg))

    def _format_grace_remaining(self, ae: AutomationEngine) -> str | CodedText:
        """Format grace duration + end time as ' — 30 min (ends H:MM AM)', matching the
        Fan (WHF) card's 'remote timer: Xh (ends HH:MM)' style (Issue #625).

        Returns "" if the timestamp/duration is missing, unparseable, or already in the
        past — never raises (Issue #498: dashboard showed grace was active but never said
        when it would end, the single most useful piece of information during an override).

        Issue #860: as of the caller's fan-remote-timer check in `_compute_automation_status()`,
        this is only invoked when `ae._fan_remote_timer_hours is None` — whenever a Fan
        (WHF)/(HVAC) remote timer is active, that card already owns and displays the
        duration + expiry (from the original RF-remote token), and Status's own duration
        source (`_grace_duration_seconds`, a remaining-from-arm value) can legitimately
        diverge from it after an HA-restart re-arm (Issue #677/#530), producing two
        different numbers for what the occupant understands as one timer.
        """
        end_iso = getattr(ae, "_grace_end_time", None)
        duration_s = getattr(ae, "_grace_duration_seconds", None)
        # isinstance guards: tests frequently stub the automation engine as a bare
        # MagicMock() without setting these attributes — an unset MagicMock attribute is
        # truthy, so `if not end_iso` alone wouldn't catch it. Treat anything that isn't a
        # real string/number as "no data", matching the existing defensive pattern used for
        # mocked dt_util elsewhere in this codebase (never raise on test doubles).
        if not isinstance(end_iso, str) or not end_iso:
            return ""
        if not isinstance(duration_s, (int, float)) or isinstance(duration_s, bool):
            return ""
        end_dt = dt_util.parse_datetime(end_iso)
        if not isinstance(end_dt, datetime):
            return ""
        now_raw: object = dt_util.now()  # object: tests stub the clock
        if not isinstance(now_raw, datetime):
            return ""
        now = now_raw
        remaining_s = (end_dt - now).total_seconds()
        if remaining_s <= 0:
            return ""
        return CodedText(
            "grace_remaining",
            i18n.Msg("status.part.remaining", dur=i18n.Duration(duration_s), t=_clock_time(end_dt)),
        )

    def _compute_next_automation_action(self, c: DayClassification | None) -> tuple[CodedText, CodedText]:
        """Compute the next scheduled automation action and its time.

        Returns:
            Tuple of (action_description, execution_time_str), each a ``CodedText`` (English text, ``code``, ``msg``).
        """
        # Bug 1 (Issue #321): Surface coalescing as the next imminent action
        if self._startup_coalesce_active and self._startup_coalesce_expiry:
            # Format as a local-time label like the other branches below; the field's
            # contract is a display-ready label, never a raw ISO timestamp (Issue #324).
            coalesce_dt = dt_util.parse_datetime(self._startup_coalesce_expiry)
            time_text = _clock_text(coalesce_dt) if coalesce_dt else CodedText("none", None, text="")
            return (CodedText("startup_coalescing", i18n.Msg("status.next_automation.startup_coalescing")), time_text)

        if not c:
            return (
                CodedText("waiting_classification", i18n.Msg("status.next_automation.waiting_classification")),
                CodedText("none", None, text=""),
            )

        now = dt_util.now()
        today = now.date()

        # Issue #527: this function used to short-circuit here whenever automation was
        # paused by an open door/window, in a debounce window, or in a grace period,
        # returning mechanism text ("Waiting — HVAC paused...", "Grace period active...")
        # instead of the real next plan step. That duplicated what the Status card
        # already says (_compute_automation_status()) and hid the actual answer to "what
        # will the automation do next" — which is unaffected by those mechanism states;
        # it's simply deferred until they clear. Always fall through to the real
        # schedule-candidate list below. See docs/08-COMPUTATION-REFERENCE.md §9d and
        # CLAUDE.md's card-ontology table.
        ae = self.automation_engine
        _LOGGER.info(
            "Next-automation evaluation: day_type=%s hvac_mode=%s paused_by_door=%s grace_active=%s"
            " debounce_pending=%s startup_coalesce_active=%s",
            c.day_type,
            c.hvac_mode,
            ae.is_paused_by_door,
            ae._grace_active,
            bool(self._door_open_timers),
            self._startup_coalesce_active,
        )

        # Issue #1230 R3b: the operation timeline holds every automation-executed step (wake/bedtime band, briefing,
        # pre-cool / TOU, ceiling-guard AC start, the nat-vent start prediction). The card is its earliest one still
        # ahead; the label wording and the ontology guard live in timeline_surfaces. No timeline (a partially built
        # coordinator, before the first classification): the previous computation below stays as the degraded path.
        # Issue #1404: while a time-of-use bank owns the thermostat, the next thing CA does is end it at the high-cost
        # period's start and go back to the schedule band (current_hold(), the same answer as Status). Not a timeline
        # step (the plan's step list is unchanged); a card candidate like the timeline's own.
        _bank_cand: list[tuple[datetime, i18n.Msg | str]] = []
        _bank_hold = self.current_hold(now)
        if _bank_hold is not None and _bank_hold.bank is not None and _bank_hold.bank.ends > now:
            _bank_cand.append(
                (
                    _bank_hold.bank.ends,
                    # the message itself (not its English text), so the card renders in the viewer's language
                    tou_bank_end_label(hold_after_msg(_bank_hold, self.config.get("temp_unit", "fahrenheit")) or ""),
                )
            )

        # Issue #1983: the thermostat in use stopped responding; under Right away the other one takes over when the
        # wait ends (a real step Climate Advisor takes; the deadline is the wait's own timer, not a literal time).
        _takeover = self.sources.takeover_at(now)
        if _takeover is not None:
            _bank_cand.append(
                (_takeover[0], i18n.Msg("status.next_automation.heat_source_takeover", other=_takeover[1]))
            )

        _tl = self.timeline.shown()
        if _tl is not None:
            timeline_candidates: list[tuple[datetime, i18n.Msg | str]] = list(_bank_cand)
            _unit_na = self.config.get("temp_unit", "fahrenheit")
            for _step_dt, _step_label, _step in next_automation_candidates(_tl, now, _unit_na):
                timeline_candidates.append((_step_dt, _step_label))
            timeline_candidates.sort(key=lambda e: e[0])
            if not timeline_candidates:
                _LOGGER.info("Next-automation: No more actions today")
                return (
                    CodedText("no_more_actions", i18n.Msg("status.next_automation.no_more_actions")),
                    CodedText("none", None, text=""),
                )
            _next_dt, _next_desc = timeline_candidates[0]
            _next_time = _clock_text(_next_dt)
            _LOGGER.info("Next-automation (timeline): %s at %s", _label_text(_next_desc), _next_time)
            return (_label_text(_next_desc), _next_time)

        # Issue #1544 (degraded path): name only the families the zone serves -- the day mode as the zone runs it,
        # no pre-cool or "AC holds the ceiling" without cooling (the timeline path above is masked the same way).
        _svc = _zone_service_of(self)
        if not _svc.full:
            c = _with_hvac_mode(c, _svc.shown_mode(c.hvac_mode) or c.hvac_mode)

        # Build list of upcoming scheduled events as (datetime, description).
        # Using full datetimes (not time objects) so cross-midnight events like
        # pre-cool (e.g. 2:30 AM tomorrow) compare correctly against now.
        wake_time = schedule_time(self.config, CONF_WAKE_TIME, "06:30:00")
        sleep_time = schedule_time(self.config, CONF_SLEEP_TIME, "22:30:00")
        briefing_time = self.config.get("briefing_time", "06:00:00")

        def _parse_time(t: str) -> time:
            parts = t.split(":")
            return time(int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 0)

        def _to_dt(t: time) -> datetime:
            return datetime.combine(today, t, tzinfo=now.tzinfo)

        candidates: list[tuple[datetime, i18n.Msg | str]] = list(_bank_cand)

        bt_dt = _to_dt(_parse_time(briefing_time))
        if bt_dt > now:
            candidates.append((bt_dt, i18n.Msg("status.next_automation.send_briefing")))

        dated = sleep_plan(self.config) is not None  # Issue #2008: the coming times may be on another day
        wt_dt = _to_dt(_parse_time(wake_time))
        if dated:
            wt_dt = next_schedule_event(self.config, CONF_WAKE_TIME, now) or now
        if wt_dt > now:
            if c.hvac_mode in ("heat", "cool"):
                candidates.append((wt_dt, i18n.Msg("status.next_automation.wake_restore", mode=c.hvac_mode)))
            else:
                candidates.append((wt_dt, i18n.Msg("status.next_automation.wake_check")))

        st_dt = _to_dt(_parse_time(sleep_time))
        if dated:
            st_dt = next_schedule_event(self.config, CONF_SLEEP_TIME, now) or now
        if st_dt > now:
            unit = self.config.get("temp_unit", "fahrenheit")
            if c.hvac_mode in ("heat", "cool"):
                # Use the raw configured sleep temp — matches what handle_bedtime() actually
                # sends to the thermostat via select_comfort_band(in_sleep_window=True).
                # The warming-trend modifier surfaces separately as the Pre-cool candidate below.
                from .const import CONF_SLEEP_COOL, CONF_SLEEP_HEAT, DEFAULT_SLEEP_COOL, DEFAULT_SLEEP_HEAT

                bedtime_target = float(
                    self.config.get(CONF_SLEEP_HEAT, DEFAULT_SLEEP_HEAT)
                    if c.hvac_mode == "heat"
                    else self.config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL)
                )
                mode_label = "heat" if c.hvac_mode == "heat" else "cool"
                candidates.append(
                    (
                        st_dt,
                        i18n.Msg(
                            "status.next_automation.bedtime_setback",
                            mode=mode_label,
                            target=i18n.Temp(bedtime_target, unit),
                        ),
                    )
                )
            else:
                candidates.append((st_dt, i18n.Msg("status.next_automation.bedtime_check")))

        # Pre-cool is scheduled for early tomorrow morning — its trigger_dt crosses
        # midnight, so only full-datetime comparison handles it correctly.
        if (
            _svc.cool
            and self._pre_cool_trigger_dt
            and self._pre_cool_trigger_dt > now
            and self._pre_cool_target is not None
        ):
            unit = self.config.get("temp_unit", "fahrenheit")
            pc_desc = i18n.Msg("status.next_automation.pre_cool_ceiling", target=i18n.Temp(self._pre_cool_target, unit))
            candidates.append((self._pre_cool_trigger_dt, pc_desc))

        # Issue #528: self._last_predicted_indoor is always set in __init__() in
        # production, but several test files build a coordinator via object.__new__()
        # without running __init__() — getattr() keeps those minimal stubs working
        # rather than requiring every one of them to know about this new attribute.
        # Only needed by the nat-vent-start-prediction block below now (Issue #817
        # moved the WARM/MILD-day events block off this and onto self.window_advice.plan).
        _predicted_indoor = self.control_predicted_indoor()

        # WARM/MILD-day forecast-derived events (Issue #528) — the same nat_vent_plan
        # already computed for the briefing. Issue #817: this used to independently
        # re-derive its own copy via a second compute_nat_vent_plan() call with its own
        # locally-rebuilt inputs — now reads the coordinator's single per-cycle
        # self.window_advice.plan (window_advice.compute_plan()) instead, so this card
        # can never disagree with the briefing or TLDR table about the same numbers.
        # Issue #849: nat_vent_cutoff and recovery_time candidates were removed — both
        # told the occupant to close/reopen windows, an action CA cannot execute (no
        # window actuator). ceiling_breach_time is the only automation-executed action
        # in this plan (the AC actually turns on) and is kept.
        _warm_events = self.window_advice.plan
        if (
            _svc.cool
            and c.windows_recommended
            and _warm_events
            and _warm_events["ceiling_breach_time"]
            and _warm_events["ceiling_breach_time"] > now
        ):
            candidates.append(
                (_warm_events["ceiling_breach_time"], i18n.Msg("status.next_automation.ac_holds_ceiling"))
            )

        # Nat-vent/WHF start prediction (Issue #528). Uses the real activation gate
        # (decide_nat_vent_gate(), the same pure function automation.py's
        # check_natural_vent_conditions() calls) — not compute_nat_vent_cycling_band(),
        # which describes the fan's cycling band once ALREADY active, a different
        # threshold entirely (see docs/08-COMPUTATION-REFERENCE.md's #528 note).
        # Gated on a door/window already being open, mirroring
        # check_natural_vent_conditions()'s own precondition — nat-vent cannot start
        # with everything closed, so this never promises a time that depends on the
        # occupant opening a window first.
        #
        # Issue #1095: an active grace period blocks that engine precondition's idle-open
        # re-entry (Issue #620), so the scan starts at the grace END time rather than now —
        # the card defers the prediction instead of announcing a start the engine will not
        # honour (it used to keep rolling forward each cycle). Per the Status Card Ontology
        # mechanism state is "deferred, not different"; the grace itself is on the Status
        # card. If the end time is unknowable the candidate is withheld. `is True`: tests stub
        # the engine as a bare MagicMock whose unset attributes are truthy.
        # Issue #1876: _idle_on = fan_starts_at
        _nat_vent_dt, _idle_on = self.window_advice.predict_nat_vent_start(now, c)
        if _nat_vent_dt:
            candidates.append(
                (
                    _nat_vent_dt,
                    i18n.Msg("status.next_automation.natural_ventilation")
                    if _idle_on is None
                    else i18n.Msg(
                        "status.next_automation.natural_ventilation_idle",
                        temp=i18n.Temp(float(_idle_on), self.config.get("temp_unit", "fahrenheit")),
                    ),
                )
            )

        # Phase 3e (Issue #786 follow-up): TOU pre-conditioning start. Per CLAUDE.md's
        # Status Card Ontology, "Next Automation" answers "what will the automation do
        # next" — TOU pre-conditioning is exactly that shape and was previously entirely
        # absent here (confirmed zero references). Guarded the same way the existing
        # pre-cool-ceiling candidate is (precondition_start is not None and
        # precondition_start > now) — this alone correctly excludes the case where
        # pre-conditioning has already started (once phase == PRECONDITIONING,
        # precondition_start <= now by the resolver's own definition), so no separate
        # phase check is needed. Pure consumer of Phase 2's already-cached
        # self.tou.phase — zero new resolution logic, same DRY shape as the
        # Status-card wiring above.
        _tou_next = self.tou.phase
        if (
            _tou_next is not None
            and _svc.serves(getattr(_tou_next, "mode", None))
            and _tou_next.precondition_start is not None
            and _tou_next.precondition_start > now
            and _tou_next.target is not None
        ):
            _tou_unit = self.config.get("temp_unit", "fahrenheit")
            candidates.append(
                (
                    _tou_next.precondition_start,
                    i18n.Msg(
                        "status.next_automation.tou_precondition",
                        mode=_tou_next.mode,
                        target=i18n.Temp(_tou_next.target, _tou_unit),
                    ),
                )
            )

        if not candidates:
            _LOGGER.info("Next-automation: No more actions today")
            return (
                CodedText("no_more_actions", i18n.Msg("status.next_automation.no_more_actions")),
                CodedText("none", None, text=""),
            )

        candidates.sort(key=lambda e: e[0])
        next_dt, next_desc = candidates[0]
        time_text = _clock_text(next_dt)
        _LOGGER.info("Next-automation: %s at %s", _label_text(next_desc), time_text)
        return (_label_text(next_desc), time_text)

    @property
    def current_classification(self) -> DayClassification | None:
        """Return the current day classification."""
        return self._current_classification

    @property
    def today_record(self) -> DailyRecord | None:
        """Return today's learning record."""
        return self._today_record

    def get_hvac_runtime_today(self) -> float:
        """Return today's heat/cool HVAC runtime in minutes, computed live (Issue #464).

        `coordinator.data[ATTR_HVAC_RUNTIME_TODAY]` is only refreshed once per
        update cycle (up to ~30 min stale) — this method is the single source of
        truth for consumers that need the current value right now (AI context
        builders previously hand-copied this exact formula for that reason).
        Adds the accumulated base runtime from today's record to the elapsed
        time of any HVAC session currently in progress. Thin wrapper over
        ``_runtime_today_for_mode()`` (Issue #912) — "heat" and "cool" share the
        same tracked tuple, so either key returns the identical value.
        """
        return self._runtime_today_for_mode("heat")

    def get_thermostat_fan_only_runtime_today(self) -> float:
        """Return today's thermostat fan_only runtime in minutes, computed live.

        Issue #912: mirrors ``get_hvac_runtime_today()`` but for fan_only
        sessions — kept as a physically distinct counter from both
        ``hvac_runtime_minutes`` (true compressor/burner runtime) and
        ``automation.py``'s unrelated WHF ``_get_fan_runtime_minutes()``.
        """
        return self._runtime_today_for_mode("fan_only")

    @property
    def yesterday_record(self) -> dict | None:
        """Return yesterday's learning record, if available."""
        yesterday_str = (dt_util.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        return self.learning.get_record_by_date(yesterday_str)

    def analysis_today_live(self) -> dict[str, Any]:
        """Today so far, for the Analysis "Today" column (internal degrees F, like the daily records).

        The record's ``windows_recommended`` latches "recommended at any point today" (compliance credit, #1211 O5)
        and its high/low, average and observed extremes fill only at end of day; this says what holds NOW: the live
        window answer, the forecast's own answer, the window periods the plan still holds for today, and the outdoor
        extremes and indoor average seen so far. Never raises (a failure drops the block)."""
        try:
            c = self._current_classification
            out: dict[str, Any] = {
                "windows_recommended_now": bool(c.windows_recommended) if c else None,
                "forecast_windows_recommended": bool(c.forecast_windows_recommended) if c else None,
                "day_type": c.day_type if c else None,
            }
            tl = self.timeline.shown()
            today = dt_util.now().date()
            periods = (
                [(a, b) for a, b in timeline_windows(tl, today).periods if a is not None] if tl is not None else []
            )
            out["plan_windows"] = [[a.time().isoformat(), b.time().isoformat() if b else None] for a, b in periods]
            outs = [t for _, t in (self._outdoor_temp_history or [])]
            ins = [t for _, t in (self._indoor_temp_history or [])]
            out["observed_high_f"] = round(max(outs), 1) if outs else None
            out["observed_low_f"] = round(min(outs), 1) if outs else None
            out["avg_indoor_f"] = round(sum(ins) / len(ins), 1) if ins else None
            return out
        except Exception:  # noqa: BLE001 - display only
            _LOGGER.debug("analysis_today_live failed", exc_info=True)
            return {}

    @property
    def tomorrow_plan(self) -> dict | None:
        """Tomorrow's plan for the Analysis "Tomorrow (plan)" column (Issue #1230 R3b: read from the timeline).

        Day type, trend, mode, pre-condition and the expected range are the classification facts the timeline was built
        from (``detail.days``); the window times are the timeline's own window steps for tomorrow, so the column shows
        exactly the periods the plan holds (none when the plan rejected them). Without a timeline the previous
        classification-only projection answers.
        """
        base = self._tomorrow_classification_plan()
        if base is None:
            return None
        tl = self.timeline.shown()
        if tl is None:
            return base
        tomorrow = (dt_util.now() + timedelta(days=1)).date()
        day = next((d for d in getattr(tl, "days", ()) if d.get("date") == tomorrow), None)
        periods = [(a, b) for a, b in timeline_windows(tl, tomorrow).periods if a is not None]
        out = dict(base)
        if day is not None:
            for key in ("day_type", "trend_direction", "hvac_mode", "pre_condition", "expected_high", "expected_low"):
                if key in day:
                    out[key] = day[key]
        out["windows_recommended"] = bool(periods)
        out["window_open_time"] = periods[0][0].time().isoformat() if periods else None
        out["window_close_time"] = periods[-1][1].time().isoformat() if periods else None
        return out

    def _tomorrow_classification_plan(self) -> dict | None:
        """Return a projected plan for tomorrow based on current classification (the timeline's input)."""
        c = self._current_classification
        if not c:
            return None

        tomorrow_str = (dt_util.now() + timedelta(days=1)).strftime("%Y-%m-%d")

        # Classify tomorrow by swapping tomorrow's temps into "today" position.
        # Trend will show as "stable" since we lack the day-after-tomorrow forecast.
        tomorrow_forecast = ForecastSnapshot(
            today_high=c.tomorrow_high,
            today_low=c.tomorrow_low,
            tomorrow_high=c.tomorrow_high,
            tomorrow_low=c.tomorrow_low,
            current_outdoor_temp=c.today_low,
            low_is_estimated=c.tomorrow_low_is_estimated,
            tomorrow_low_is_estimated=c.tomorrow_low_is_estimated,
        )
        tomorrow_class = classify_day(tomorrow_forecast, **self._classify_kwargs(seed_hysteresis=False))

        return {
            "date": tomorrow_str,
            "day_type": tomorrow_class.day_type,
            "trend_direction": tomorrow_class.trend_direction,
            "hvac_mode": tomorrow_class.hvac_mode,
            "windows_recommended": tomorrow_class.windows_recommended,
            "window_open_time": (
                tomorrow_class.window_open_time.isoformat() if tomorrow_class.window_open_time else None
            ),
            "window_close_time": (
                tomorrow_class.window_close_time.isoformat() if tomorrow_class.window_close_time else None
            ),
            "pre_condition": tomorrow_class.pre_condition,
            "expected_high": c.tomorrow_high,
            "expected_low": c.tomorrow_low,
        }

    def compute_nat_vent_cycling_band(self) -> dict[str, float | None]:
        """Return the WHF fan's on/off cycling band (Issue #400/#402).

        Mirrors automation.py's nat_vent_temperature_check() sleep-window branch exactly,
        so the dashboard always matches the fan's actual cycling behavior. This is the
        single source of truth for the cycling target/on_threshold/off_threshold — extracted
        (Issue #402 follow-up) so get_debug_state() and the main status endpoint both call
        this instead of each recomputing the formula, which is exactly the "fix one
        duplicate implementation, miss the sibling" pattern that caused #400 and part of
        #402 in the first place.

        NOTE: despite the "target" name, these describe the WHF fan's on/off CYCLING
        midpoint — the range the fan hunts within while a nat-vent session is active. This
        is NOT a thermostat setpoint and is never written to the climate entity; do not
        confuse it with comfort_heat/comfort_cool or the armed comfort-band ceiling/floor.
        """
        # Issue #1872: target, on and off all read the one nat_vent_band() the live cycling uses (Phase 3a-pre had
        # routed only the target through the shared formula; the on/off points were still re-derived here).
        if self._nat_vent_target_now() is None:
            return {"nat_vent_target": None, "nat_vent_on_threshold": None, "nat_vent_off_threshold": None}
        band = self._fan_cycling_band_now()
        return {
            "nat_vent_target": band.target,
            "nat_vent_on_threshold": band.on,
            "nat_vent_off_threshold": band.off,
        }

    def nat_vent_fan_held(self) -> str | None:
        """Why a live window-cooling session's fan is off although the room is at or above the cycling on-point, or
        None when the cycling rule itself is what keeps it off (Issue #1876 review A-F4). Pure read, never raises.

        The Status fan line says "window cooling ready, fan starts at X" only when that is true (None); otherwise it
        names the block: ``humid_air`` (#1691), ``outdoor_air`` (#1867), ``fireplace`` (#1545), ``fan_off_hold``
        (#1205), ``outdoor_warmer`` (outdoor at or above indoor), ``toggle_floor`` (the 5-minute switch floor), or
        ``other``.
        """
        try:
            ae = self.automation_engine
            if ae is None or not ae._natural_vent_active or ae._fan_active:
                return None
            indoor = ae._get_indoor_temp_f()
            if indoor is None or indoor < ae._nat_vent_band_now().on:
                return None
            if getattr(ae, "_fireplace_lock", False):
                return "fireplace"
            if ae._fan_off_hold_active():
                return "fan_off_hold"
            if ae.outdoor_air_blocked():
                return "outdoor_air"
            if getattr(decide_sync(self, ae.humid_air_verdict), "blocks", False):
                return "humid_air"
            outdoor = self._last_outdoor_temp
            if outdoor is not None and outdoor >= indoor:
                return "outdoor_warmer"
            if isinstance(ae._fan_rate_limited_until, datetime):
                return "toggle_floor"
            return "other"
        except Exception:  # noqa: BLE001 - a display read
            return None

    def _compute_fan_remote_status_fields(self) -> dict[str, Any]:
        """Return the QuietCool RF remote's timer/speed status-display fields (Issue #519).

        Single source of truth for `fan_remote_timer_hours`/`fan_remote_timer_ends`/
        `fan_remote_speed` — extracted so `_async_update_data_impl()` (the real path
        `coordinator.data` and the dashboard actually read) and `get_debug_state()` (debug
        endpoint + diagnostics download only) can't drift apart, following the exact
        precedent `compute_nat_vent_cycling_band()` set for this same class of bug
        (Issue #400/#402: fix one duplicate implementation, miss the sibling). Before this
        extraction, these fields existed only inside `get_debug_state()` and never reached
        `coordinator.data` at all, so the dashboard's WHF card never showed a remote speed
        (Issue #524).
        """
        ae = self.automation_engine
        return {
            # Issue #486: QuietCool RF remote timer selection, for status-card display only.
            "fan_remote_timer_hours": ae._fan_remote_timer_hours,
            "fan_remote_timer_ends": (ae._grace_end_time if ae._fan_remote_timer_hours is not None else None),
            # Issue #519: live ambient speed read wins (always current); falls back to the
            # engine's last press-derived value so the card isn't blank between beacons on
            # installs where the ambient sensor isn't discoverable (older firmware).
            "fan_remote_speed": self._read_fan_remote_speed() or ae._fan_remote_speed,
        }

    @staticmethod
    def _comfort_family_armed_label(ae: Any) -> str | None:
        """Issue #1066: "heating"/"cooling"/None from the thermostat's actual mode (not the FSM flag)."""
        try:
            fam = ae._current_thermostat_family(dt_util.now())
        except Exception:  # noqa: BLE001 - diagnostics must never break the debug view
            return None
        value = getattr(fam, "value", None)
        return value if isinstance(value, str) else None

    @staticmethod
    def _comfort_family_hold_label(ae: Any, now: datetime, unit: str = "fahrenheit") -> str | None:
        """The settling-guard hold sentence in English (see ``_comfort_family_hold_msg``), None when not holding."""
        msg = ClimateAdvisorCoordinator._comfort_family_hold_msg(ae, now, unit)
        return i18n.render_en(msg) if msg is not None else None

    @staticmethod
    def _comfort_family_hold_msg(ae: Any, now: datetime, unit: str = "fahrenheit") -> i18n.Msg | None:
        """Issue #1073: plain-language settling-guard hold ("holding cooling: ..."), None when not holding.

        Built from ``AutomationEngine._last_comfort_hold``. "until" is the ABSOLUTE time the recency window
        lapses (the ran timestamp + window, stored as ``until_ts`` when the hold starts/refreshes); it falls
        back to now + (window - ran) only for a record without ``until_ts``. Temperatures are shown in the
        user's display unit (``unit``) and the text carries no entity identifiers.
        """
        try:
            hold = getattr(ae, "_last_comfort_hold", None)
            if not isinstance(hold, dict):
                return None
            candidate = hold.get("candidate_family")
            # Any: the all(isinstance(...)) check below is what makes these numbers
            depth: Any = hold.get("depth_f")
            tolerance: Any = hold.get("tolerance_f")
            ran: Any = hold.get("opposite_ran_min_ago")
            window: Any = hold.get("window_min")
            if not isinstance(candidate, str) or not all(
                isinstance(v, (int, float)) and not isinstance(v, bool) for v in (depth, tolerance, ran, window)
            ):
                return None
            side = "floor" if candidate == "heating" else "ceiling"
            until_dt: datetime | None = None
            until_raw = hold.get("until_ts")
            if isinstance(until_raw, str):
                try:
                    until_dt = datetime.fromisoformat(until_raw)
                except ValueError:
                    until_dt = None
            if until_dt is None:
                until_dt = instant_after(max(0.0, float(window) - float(ran)) * 60.0, now=now)
            if hold.get("zone") == "margin":
                where: i18n.Msg = i18n.Msg("status.comfort_hold.where_margin", side=side)
            else:
                where = i18n.Msg(
                    "status.comfort_hold.where_past", depth=i18n.TempDelta(float(depth), unit, 1), side=side
                )
            return i18n.Msg(
                "status.comfort_hold.holding",
                candidate="heating" if candidate == "heating" else "cooling",
                where=where,
                tolerance=i18n.TempDelta(float(tolerance), unit, 1),
                ran=int(round(ran)),
                until=_clock_time(until_dt),
            )
        except Exception:  # noqa: BLE001 - diagnostics must never break the debug view
            return None

    def _last_action_reason_text(self, ae: Any) -> str | None:
        """``last_action_reason`` in the backend language (the English record when no message was kept, Issue #1341)."""
        msg = getattr(ae, "_last_action_reason_msg", None)
        if isinstance(msg, i18n.Msg):
            return i18n.render(msg, i18n.hass_language(getattr(self, "hass", None)))
        reason: str | None = ae._last_action_reason
        return reason

    @staticmethod
    def _last_action_reason_wire(ae: Any) -> dict | None:
        msg = getattr(ae, "_last_action_reason_msg", None)
        return msg.to_wire() if isinstance(msg, i18n.Msg) else None

    def _comfort_family_hold_text(self, ae: Any, now: datetime, unit: str) -> str | None:
        """The hold sentence in the backend language (the Debug state's ``comfort_family_hold``)."""
        msg = self._comfort_family_hold_msg(ae, now, unit)
        return i18n.render(msg, i18n.hass_language(getattr(self, "hass", None))) if msg is not None else None

    def _comfort_family_hold_wire(self, ae: Any, now: datetime, unit: str) -> dict | None:
        msg = self._comfort_family_hold_msg(ae, now, unit)
        return msg.to_wire() if msg is not None else None

    @staticmethod
    def _debug_window_rule(c: Any, unit: str) -> dict[str, Any]:
        """The thresholds today's window rows were judged on (Debug tab), in the user's unit.

        Warm and mild days: windows help when the high reaches comfort heat and the low reaches comfort cool minus
        ``ECONOMIZER_TEMP_DELTA`` (``outdoor_air_helps``; ``WINDOWS_RECOMMENDED_HYSTERESIS_F`` of slack while already
        recommended). Hot days: the morning/evening opportunity needs a low at or below
        ``WINDOW_OPPORTUNITY_MAX_LOW_F``. Cool and cold days judge no window rule."""
        slack = WINDOWS_RECOMMENDED_HYSTERESIS_F if getattr(c, "windows_hysteresis_seed", False) else 0.0
        day = getattr(c, "day_type", None)
        kind = "range" if day in (DAY_TYPE_WARM, DAY_TYPE_MILD) else ("opportunity" if day == DAY_TYPE_HOT else None)
        return {
            "kind": kind,
            "high_at_least": display_temp(c.comfort_heat - slack, unit),
            "low_at_most": display_temp(c.comfort_cool - ECONOMIZER_TEMP_DELTA + slack, unit),
            "opportunity_low_at_most": display_temp(WINDOW_OPPORTUNITY_MAX_LOW_F, unit),
            "hysteresis": bool(slack),
        }

    def get_debug_state(self) -> dict[str, Any]:
        """Return serializable debug state for the dashboard."""
        ae = self.automation_engine
        c = self._current_classification
        unit = self.config.get("temp_unit", "fahrenheit")

        # Door/window sensor states
        sensor_states = {}
        for sensor_id in self._resolved_sensors:
            _st = self.hass.states.get(sensor_id)
            _fname = _st.attributes.get("friendly_name") if _st is not None else None
            sensor_states[sensor_id] = {
                "open": self._is_sensor_open(sensor_id),
                # the name the user gave it in HA; the entity id worded only when HA has none
                "friendly_name": _fname or sensor_id.split(".")[-1].replace("_", " ").title(),
            }

        _nat_vent_band = self.compute_nat_vent_cycling_band()
        _fan_remote_fields = self._compute_fan_remote_status_fields()

        return {
            "automation_enabled": self._automation_enabled,
            "thermal_learning": self.thermal_learning_status(),  # Issue #1545 (diagnostics download, Debug tab)
            "heat_source_learning": self.source_learning.status(),  # Issue #1546 (part 2); None: one thermostat
            "source_outage": self.sources.outage_debug(),  # Issue #1983; None: one thermostat
            "promise_summary": self.watch.summary(),
            "occupancy_mode": self._occupancy_mode,
            "paused_by_door": ae.is_paused_by_door,
            "pause_suppressed_classification": (
                bool(ae.is_paused_by_door) and ae._last_classification_applied is not None
            ),
            "pre_pause_mode": ae._pre_pause_mode,
            "grace_active": ae._grace_active,
            "last_resume_source": ae._last_resume_source,
            "grace_end_time": getattr(ae, "_grace_end_time", None),
            "door_window_sensors": sensor_states,
            "pending_debounce_timers": list(self._door_open_timers.keys()),
            "classification": {
                "day_type": c.day_type if c else None,
                "trend_direction": c.trend_direction if c else None,
                "trend_magnitude": display_delta(c.trend_magnitude, unit) if c else None,
                "hvac_mode": c.hvac_mode if c else None,
                "windows_recommended": c.windows_recommended if c else None,
                "window_open_time": (c.window_open_time.isoformat() if c and c.window_open_time else None),
                "window_close_time": (c.window_close_time.isoformat() if c and c.window_close_time else None),
                "window_opportunity_morning": c.window_opportunity_morning if c else None,
                "window_opportunity_evening": c.window_opportunity_evening if c else None,
                "window_opportunity_morning_start": (
                    c.window_opportunity_morning_start.isoformat() if c and c.window_opportunity_morning_start else None
                ),
                "window_opportunity_morning_end": (
                    c.window_opportunity_morning_end.isoformat() if c and c.window_opportunity_morning_end else None
                ),
                "window_opportunity_evening_start": (
                    c.window_opportunity_evening_start.isoformat() if c and c.window_opportunity_evening_start else None
                ),
                "window_opportunity_evening_end": (
                    c.window_opportunity_evening_end.isoformat() if c and c.window_opportunity_evening_end else None
                ),
                "pre_condition": c.pre_condition if c else None,
                "pre_condition_target": display_delta(c.pre_condition_target, unit)
                if c
                else None,  # a delta, not a temperature
                "setback_modifier": display_delta(c.setback_modifier or 0, unit) if c else None,
                "today_low": (display_temp(c.today_low, unit) if c else None),
                "tomorrow_low": (display_temp(c.tomorrow_low, unit) if c else None),
                # Debug tab: the inputs and thresholds the window rows are judged on, in the user's unit
                "today_high": (display_temp(c.today_high, unit) if c else None),
                "low_is_estimated": c.low_is_estimated if c else None,
                "forecast_windows_recommended": c.forecast_windows_recommended if c else None,
                "window_rule": self._debug_window_rule(c, unit) if c else None,
                "trend_thresholds": {
                    "moderate": display_delta(TREND_THRESHOLD_MODERATE, unit),
                    "significant": display_delta(TREND_THRESHOLD_SIGNIFICANT, unit),
                },
            },
            "last_action_time": ae._last_action_time,
            "last_action_reason": self._last_action_reason_text(ae),
            "last_action_reason_msg": self._last_action_reason_wire(ae),
            "manual_override_active": ae._manual_override_active,
            "manual_override_mode": ae._manual_override_mode,
            "manual_override_time": ae._manual_override_time,
            "manual_grace_duration": ae.config.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS),
            "next_automation_action": self.data.get(ATTR_NEXT_AUTOMATION_ACTION, "") if self.data else "",
            "next_automation_action_msg": wire_of(self.data.get(ATTR_NEXT_AUTOMATION_ACTION)) if self.data else None,
            "next_automation_time": self.data.get(ATTR_NEXT_AUTOMATION_TIME, "") if self.data else "",
            "next_automation_time_msg": wire_of(self.data.get(ATTR_NEXT_AUTOMATION_TIME)) if self.data else None,
            # Fan state (Issue #37)
            "fan_active": ae._fan_active,
            "fan_on_since": ae._fan_on_since,
            "fan_runtime_minutes": ae._get_fan_runtime_minutes(),
            # Issue #912: thermostat fan_only runtime — physically distinct from the
            # WHF automation runtime above and from true heat/cool hvac_runtime_minutes.
            "thermostat_fan_only_runtime_minutes": self.get_thermostat_fan_only_runtime_today(),
            "fan_override_active": ae._fan_override_active,
            "fan_override_time": ae._fan_override_time,
            "fan_remote_timer_hours": _fan_remote_fields["fan_remote_timer_hours"],
            "fan_remote_timer_ends": _fan_remote_fields["fan_remote_timer_ends"],
            "fan_remote_speed": _fan_remote_fields["fan_remote_speed"],
            "fan_mode_config": ae.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            # Issue #1066: which comfort edge the thermostat is armed to guard ("heating"/"cooling"),
            # and the last genuine selector switch {ts, from, to, reason} (None until one happens).
            # Derived from the thermostat's real mode: ``_comfort_mode_family`` is overwritten by
            # nat-vent/WHF/economizer callers and can say "cooling" while the thermostat heats.
            "comfort_family_armed": self._comfort_family_armed_label(ae),
            "comfort_family_hold": self._comfort_family_hold_text(ae, dt_util.now(), unit),
            "comfort_family_hold_msg": self._comfort_family_hold_wire(ae, dt_util.now(), unit),
            "comfort_family_last_switch": (
                dict(last_comfort_switch)
                if (last_comfort_switch := getattr(ae, "_last_comfort_switch", None))
                else None
            ),
            "economizer_active": ae.economizer_session_active,
            "economizer_phase": ae._economizer_phase,
            "resumed_from_pause": ae._resumed_from_pause,
            "occupancy_away_timer_pending": self._occupancy_away_timer_cancel is not None,
            "unit": unit,
            # Issue #1015: weather-provider unit check (None until the provider reports a unit)
            "unit_mismatch": (self.weather.unit_info or {}).get("unit_mismatch"),
            "provider_unit": (self.weather.unit_info or {}).get("provider_unit"),
            "configured_unit": (self.weather.unit_info or {}).get("configured_unit"),
            # Issues #1020/#1021: HA system unit and temperature-sensor unit checks
            "ha_system_unit": (getattr(self, "_unit_check_info", None) or {}).get("ha_system_unit"),
            "ha_unit_mismatch": (getattr(self, "_unit_check_info", None) or {}).get("ha_unit_mismatch"),
            "sensor_unit_mismatches": dict(
                (getattr(self, "_unit_check_info", None) or {}).get("sensor_unit_mismatches", {})
            ),
            "thermal_pipeline": self.observations.pipeline_summary(),
            # Issue #1230 R1: prediction engine v4 (shadow) - model confidence, fit time, span, training MAE.
            "v4_model": self.v4.model_summary(),
            # Issue #1230 R6b: what runs the decisions this cycle (output only). "mode" is the engine id, or "defaults"
            # while the primary has no usable fit; "path_points" is the length of the curve the decisions read.
            "control_feed": {
                "mode": getattr(self, "_control_mode", None),
                "path_points": len(self.control_predicted_indoor() or []),
                "own_path": getattr(self, "_control_path", None) is not None,
            },
            # Issue #1230 R3a: the operation timeline (shadow, debug only: nothing reads it for a decision or display).
            "operation_timeline": self.timeline.debug(),
            # Issue #1730 phase 4: what Climate Advisor costs Home Assistant (debug only; measurement, no behaviour).
            "performance": self.performance_debug(),
            "startup_coalesce_active": self._startup_coalesce_active,
            "startup_coalesce_seconds_remaining": (
                max(
                    0.0,
                    (
                        cast(datetime, dt_util.parse_datetime(self._startup_coalesce_expiry)) - dt_util.now()
                    ).total_seconds(),
                )
                if self._startup_coalesce_expiry and self._startup_coalesce_active
                else None
            ),
            # Issue #396: surface decision-lock holder so a stuck coalesce/decision pass is
            # diagnosable from the dashboard, not just backend logs — "waiting on X since Y"
            # instead of a generic "waiting for coalescing" with no further detail.
            "decision_lock_holder": ae._decision_lock_holder,
            "decision_lock_held_seconds": (
                (dt_util.now() - ae._decision_lock_held_since).total_seconds()
                if ae._decision_lock_held_since is not None
                else None
            ),
            # Bug 2 (Issue #321): stuck-grace detection for debug pane
            "grace_stuck": (
                ae._manual_override_active
                and not ae._grace_active
                and ae._grace_end_time is not None
                and dt_util.parse_datetime(ae._grace_end_time) is not None
                and dt_util.now() > cast(datetime, dt_util.parse_datetime(ae._grace_end_time))
            ),
            # Bug 3 (Issue #321): nat-vent cycling visibility in debug pane
            "nat_vent_active": ae._natural_vent_active,
            # Issue #540: soft-start qualifier — only meaningful when nat_vent_active is True.
            "nat_vent_soft_start": ae._nat_vent_soft_start,
            # Issue #338 / #1142 D7: AC assist is gone -- blower ventilation holds the thermostat Off (no heat/AC with
            # a window open). The key stays (the debug tab reads it) and is always False.
            "nat_vent_ac_assist": False,
            "nat_vent_target": _nat_vent_band["nat_vent_target"],
            "nat_vent_on_threshold": _nat_vent_band["nat_vent_on_threshold"],
            "nat_vent_off_threshold": _nat_vent_band["nat_vent_off_threshold"],
            "nat_vent_cycling_paused": ae._natural_vent_active and not ae._fan_active,
        }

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
        self._cancel_occupancy_toggle_confirm()  # Issue #1739: a pending occupancy change is not applied while stopping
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
        self._flush_runtime_for_mode(self._hvac_session_mode)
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
            # cleanup. Issue #912: _flush_runtime_for_mode() replaces the old unconditional
            # _flush_hvac_runtime() so an in-progress fan_only session isn't lost on shutdown.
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
            # Cancel any pending occupancy away setback timer
            self._cancel_occupancy_away_timer()
            self._cancel_occupancy_toggle_confirm()  # Issue #1739: no late mode change after unload/reload

            # Cancel any pending debounce timers
            for cancel in self._door_open_timers.values():
                cancel()
            self._door_open_timers.clear()
            self._door_open_timer_expiry.clear()

            # Issue #1102: release the timers/listeners that used to outlive an unload
            # (F3 occupancy listeners, F4 fan-remote burst, F5 pre-cool trigger; F1/F2/F8
            # handles are in _unsub_listeners below).
            self._unsubscribe_occupancy_listeners()
            self._comfort_period_watch.stop()  # Issue #2004
            self._cancel_fan_remote_burst(reason="shutdown")
            self._cancel_pre_cool_trigger()
            if self._whf_unknown_sensor_cancel is not None:  # Issue #1144
                self._whf_unknown_sensor_cancel()
                self._whf_unknown_sensor_cancel = None
            lead_in_cancel = getattr(self, "_lead_in_recheck_cancel", None)
            if lead_in_cancel is not None:  # Issue #1535
                lead_in_cancel()
                self._lead_in_recheck_cancel = None
            dropped_cancel = getattr(self, "_dropped_change_recheck_cancel", None)
            if dropped_cancel is not None:  # Issue #1603
                dropped_cancel()
                self._dropped_change_recheck_cancel = None
            reclassify_cancel = getattr(self, "_whf_release_reclassify_cancel", None)
            if reclassify_cancel is not None:  # Issue #1215
                reclassify_cancel()
                self._whf_release_reclassify_cancel = None

            for unsub in self._unsub_listeners:
                unsub()
            self._unsub_listeners.clear()
            self._unsubscribe_door_window_listeners()
            if engine is not None:
                engine.cleanup()


def _decide_pre_cool_reschedule(
    *,
    current_trigger_at: datetime | None,
    pre_cool_eligible: bool,
    nat_vent_close_delay_minutes: float,
    now: datetime,
) -> datetime | None:
    """Pure decision for _maybe_reschedule_pre_cool_on_nat_vent_exit() (#437 follow-up):
    should a pending pre-cool trigger be pulled earlier because nat-vent just exited
    for real, ahead of its originally-scheduled window_close_time?

    Returns the new (earlier) trigger time, or None when no reschedule should happen:
      - no trigger is currently pending (already fired today, or none was ever needed —
        `current_trigger_at is None`)
      - tonight isn't pre-cool eligible per ``resolve_pre_cool_modifier()`` (neither a
        warming trend nor tomorrow's forecast classifying hot — pre-cool wouldn't have
        been scheduled in the first place; Issue #558)
      - the candidate time (now + the same nat-vent-close delay the original schedule
        uses) is NOT earlier than what's already scheduled — this only ever pulls the
        trigger EARLIER, never later, so a nat-vent exit that happens to occur close to
        (or after) the already-scheduled time can't accidentally push pre-cool back.
    """
    if current_trigger_at is None:
        return None
    if not pre_cool_eligible:
        return None
    candidate = instant_after(nat_vent_close_delay_minutes * 60.0, now=now)
    if candidate >= current_trigger_at:
        return None
    return candidate


def _compute_thermal_factors(chart_entries: list[dict]) -> dict:
    """Compute thermal lag and conditional differential from historical chart data.

    Returns:
        {
            "time_lag_hours": float,
            "cold_diff": float,    # indoor-outdoor when outdoor < THERMAL_COLD_BUCKET_LIMIT_F
            "mild_diff": float,    # THERMAL_COLD_BUCKET_LIMIT_F <= outdoor < THERMAL_MILD_BUCKET_LIMIT_F
            "warm_diff": float,    # indoor-outdoor when outdoor >= THERMAL_MILD_BUCKET_LIMIT_F
            "has_data": bool,
        }
    """
    valid = [e for e in chart_entries if e.get("indoor") is not None and e.get("outdoor") is not None]
    if len(valid) < 20:
        return {
            "time_lag_hours": 1.0,
            "cold_diff": 15.0,
            "mild_diff": 8.0,
            "warm_diff": 0.0,
            "has_data": False,
        }

    # Time lag: cross-correlation of consecutive outdoor vs indoor changes
    outdoors = [e["outdoor"] for e in valid]
    indoors = [e["indoor"] for e in valid]
    d_out = [outdoors[i + 1] - outdoors[i] for i in range(len(outdoors) - 1)]
    d_in = [indoors[i + 1] - indoors[i] for i in range(len(indoors) - 1)]
    best_lag, best_score = 0, float("-inf")
    for lag in range(min(5, len(d_out))):
        score = sum(d_out[i] * d_in[i + lag] for i in range(len(d_out) - lag))
        if score > best_score:
            best_score, best_lag = score, lag

    # Conditional differential from HVAC-idle entries
    idle_hvac = {"", "idle", "off"}
    buckets: dict[str, list[float]] = {"cold": [], "mild": [], "warm": []}
    for e in valid:
        if str(e.get("hvac", "")).lower() not in idle_hvac:
            continue
        delta = e["indoor"] - e["outdoor"]
        outdoor = e["outdoor"]
        if outdoor < THERMAL_COLD_BUCKET_LIMIT_F:
            buckets["cold"].append(delta)
        elif outdoor < THERMAL_MILD_BUCKET_LIMIT_F:
            buckets["mild"].append(delta)
        else:
            buckets["warm"].append(delta)

    def _median(vals: list[float], fallback: float) -> float:
        if len(vals) < 3:
            return fallback
        s = sorted(vals)
        return s[len(s) // 2]

    return {
        "time_lag_hours": float(best_lag),
        "cold_diff": round(_median(buckets["cold"], 15.0), 1),
        "mild_diff": round(_median(buckets["mild"], 8.0), 1),
        "warm_diff": round(_median(buckets["warm"], 0.0), 1),
        "has_data": True,
    }


def _outdoor_conditional_diff(outdoor: float, thermal_factors: dict) -> float:
    """Return the learned indoor-outdoor differential for a given outdoor temp.

    Linear interpolation over ±THERMAL_BUCKET_INTERP_HALF_F transition zones at bucket
    boundaries (THERMAL_COLD_BUCKET_LIMIT_F, THERMAL_MILD_BUCKET_LIMIT_F) eliminates the
    hard jump that occurs when outdoor crosses a threshold.
    """
    cold: float = thermal_factors.get("cold_diff", 15.0)
    mild: float = thermal_factors.get("mild_diff", 8.0)
    warm: float = thermal_factors.get("warm_diff", 0.0)

    _cold_lo = THERMAL_COLD_BUCKET_LIMIT_F - THERMAL_BUCKET_INTERP_HALF_F
    _cold_hi = THERMAL_COLD_BUCKET_LIMIT_F + THERMAL_BUCKET_INTERP_HALF_F
    _mild_lo = THERMAL_MILD_BUCKET_LIMIT_F - THERMAL_BUCKET_INTERP_HALF_F
    _mild_hi = THERMAL_MILD_BUCKET_LIMIT_F + THERMAL_BUCKET_INTERP_HALF_F

    if outdoor <= _cold_lo:
        return cold
    elif outdoor < _cold_hi:
        frac = (outdoor - _cold_lo) / (2 * THERMAL_BUCKET_INTERP_HALF_F)
        return cold + frac * (mild - cold)
    elif outdoor <= _mild_lo:
        return mild
    elif outdoor < _mild_hi:
        frac = (outdoor - _mild_lo) / (2 * THERMAL_BUCKET_INTERP_HALF_F)
        return mild + frac * (warm - mild)
    else:
        return warm


def _simulate_indoor_physics(
    t_start: float,
    t_outdoor: float,
    k_passive: float,
    k_active: float | None,
    dt_hours: float,
    setpoint: float | None,
    *,
    comfort_heat: float,
    comfort_cool: float,
    hvac_mode: str | None = None,
    clamp_bound: float | None = None,
) -> float:
    """Advance indoor temperature by dt_hours using the two-parameter ODE.

    dT/dt = k_passive * (T - T_outdoor) + Q
    Q = k_active when HVAC is driving toward setpoint, 0 otherwise.

    Pass hvac_mode="heat" or "cool" for correct behavior with sleep setback setpoints
    (sleep_heat < comfort_heat). When hvac_mode is None, falls back to threshold
    inference — only valid for comfort-range setpoints.

    clamp_bound: overrides the overshoot/undershoot clamp target (normally `setpoint`).
    Defaults to None, which preserves the original clamp-to-setpoint behavior used by
    the production predicted-indoor forecast. Callers that need to model a real
    hysteresis band (e.g. a simulated thermostat allowing overshoot to
    setpoint+deadband before shutting off) pass the deadband-adjusted bound instead.
    """
    import math

    k_p = k_passive
    q = 0.0
    if setpoint is not None and k_active is not None:
        if hvac_mode == "heat":
            if t_start < setpoint:
                q = abs(k_active)
        elif hvac_mode == "cool":
            if t_start > setpoint:
                q = -abs(k_active)
        else:
            # legacy: threshold inference — backward-compat for callers without hvac_mode
            if setpoint >= comfort_heat and t_start < setpoint:
                q = abs(k_active)  # heating: always positive
            elif setpoint <= comfort_cool and t_start > setpoint:
                q = -abs(k_active)  # cooling: always negative

    exp_kp = math.exp(k_p * dt_hours)
    t_next = (
        t_outdoor + (t_start - t_outdoor) * exp_kp + (q / k_p) * (exp_kp - 1) if k_p != 0 else t_start + q * dt_hours
    )

    # Clamp: heating won't overshoot the bound; cooling won't undershoot it.
    # clamp_bound defaults to setpoint (original behavior) when not overridden.
    _bound = setpoint if clamp_bound is None else clamp_bound
    if _bound is not None:
        if q > 0:
            t_next = min(t_next, _bound)
        elif q < 0:
            t_next = max(t_next, _bound)
    return t_next


def _solar_factor(
    local_hour: int,
    phase_offset_h: float = THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT,
) -> float:
    """Return a 0–1 solar intensity factor for the given local hour.

    phase_offset_h shifts the effective peak: effective_hour = local_hour − offset.
    With offset=0 the peak is at local hour 13. With the default offset=2 the peak
    is at local hour 15 (3pm), matching typical thermal-mass lag.
    """
    try:
        h = int(local_hour)
    except TypeError, ValueError:
        return 0.0
    effective_hour = h - int(round(phase_offset_h))
    if effective_hour < THERMAL_SOLAR_DAYTIME_START_H or effective_hour >= THERMAL_SOLAR_DAYTIME_END_H:
        return 0.0
    span = (THERMAL_SOLAR_DAYTIME_END_H - THERMAL_SOLAR_DAYTIME_START_H) / 2.0
    return math.sin(math.pi * (effective_hour - THERMAL_SOLAR_DAYTIME_START_H) / (span * 2))


def _simulate_indoor_physics_v3(
    t_start: float,
    t_outdoor: float,
    k_passive: float,
    k_active: float | None,
    dt_hours: float,
    setpoint: float | None,
    *,
    comfort_heat: float,
    comfort_cool: float,
    k_solar: float | None = None,
    solar_factor: float = 0.0,
    hvac_mode: str | None = None,
) -> float:
    """Advance indoor temperature using the v3 ODE with a solar term.

    Issue #587: k_vent/ventilation_active removed — k_vent was confirmed dead (the
    sole caller always passed ventilation_active=False, so it never affected a live
    prediction). Ventilation is represented instead via k_passive_for_hour substitution
    at the call site (k_vent_window swapped in for window-open hours).
    """
    k_eff = k_passive

    q_hvac = 0.0
    if setpoint is not None and k_active is not None:
        if hvac_mode == "heat":
            if t_start < setpoint:
                q_hvac = abs(k_active)
        elif hvac_mode == "cool":
            if t_start > setpoint:
                q_hvac = -abs(k_active)
        else:
            # legacy: threshold inference — backward-compat for callers without hvac_mode
            if setpoint >= comfort_heat and t_start < setpoint:
                q_hvac = abs(k_active)
            elif setpoint <= comfort_cool and t_start > setpoint:
                q_hvac = -abs(k_active)

    q_solar = (k_solar * solar_factor) if (k_solar is not None) else 0.0
    q_total = q_hvac + q_solar

    exp_keff = math.exp(k_eff * dt_hours)
    if k_eff != 0:
        t_next = t_outdoor + (t_start - t_outdoor) * exp_keff + (q_total / k_eff) * (exp_keff - 1)
    else:
        t_next = t_start + q_total * dt_hours

    if setpoint is not None:
        if q_hvac > 0:
            t_next = min(t_next, setpoint)
        elif q_hvac < 0:
            t_next = max(t_next, setpoint)
    return t_next


def _compute_pre_cool_trigger_time_pure(
    classification: DayClassification | None,
    config: dict[str, Any],
    now: datetime,
    *,
    decided: PreCoolDecision | None = None,
) -> datetime | None:
    """Pure computation behind ``ClimateAdvisorCoordinator._compute_pre_cool_trigger_time()``
    (Issue #514) — takes ``classification``/``config``/``now`` explicitly instead of reading
    ``self.*`` or calling ``dt_util.now()`` internally, mirroring ``_compute_target_band_schedule()``'s
    own already-pure shape. This is the root fix for the call-site-divergence bug class: because
    the canonical trigger-time logic previously lived only as a bound method,
    ``_build_predicted_indoor_future()`` (a module-level function with no ``self``) couldn't call
    it directly and reimplemented it inline instead — see that function's ``band_schedule`` fallback
    branch. Any future caller can now import and call this function directly instead of writing a
    third divergent copy.

    Primary: nat-vent window close time + PRE_COOL_POST_NAT_VENT_DELAY_MINUTES.
    Fallback: wake_time - PRE_COOL_WAKE_OFFSET_HOURS.
    Returns None if the trigger's night isn't eligible for pre-cool — see
    ``resolve_pre_cool_modifier_for_night()`` (Issue #1378: judged on the day that night wakes into; ``decided`` is
    the coordinator's record of a night already decided).
    """
    from .const import (
        CONF_SLEEP_COOL,
        DEFAULT_SLEEP_COOL,
        PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
        PRE_COOL_WAKE_OFFSET_HOURS,
    )

    c = classification
    if c is None:
        return None
    # Neither night this could land on (one waking into today, one into tomorrow) is eligible: nothing to schedule.
    _local_midnight = dt_util.as_local(now).replace(hour=0, minute=0, second=0, microsecond=0)
    if (
        resolve_pre_cool_modifier(c, config) is None
        and resolve_pre_cool_modifier_for_night(c, config, at=_local_midnight, now=now, decided=decided) is None
    ):
        return None
    sleep_cool = float(config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL))

    def _eligible_target(trigger_at: datetime) -> float | None:
        # Issue #1378: eligibility belongs to the trigger's own night -- the day it wakes into -- not always to the
        # classification's "tomorrow" (a day too far once the classification is the new day's, after midnight).
        _modifier = resolve_pre_cool_modifier_for_night(c, config, at=trigger_at, now=now, decided=decided)
        if _modifier is None:
            return None
        # Verify the pre-cool target would actually differ from sleep_cool
        _target = compute_pre_cool_target(config, _modifier)
        if _target >= sleep_cool:
            _LOGGER.info(
                "Pre-cool scheduling: clamped target (%.1f°F) == sleep_cool (%.1f°F); skipping",
                _target,
                sleep_cool,
            )
            return None
        return _target

    today = now.date()

    # Primary: nat-vent window close time + delay
    if c.window_close_time is not None:
        wct_dt = dt_util.as_local(datetime.combine(today, c.window_close_time).replace(tzinfo=None))
        # If window close is before midnight (typical), use today; else tomorrow
        if wct_dt < now:
            wct_dt = wct_dt + timedelta(days=1)
        trigger = instant_after(PRE_COOL_POST_NAT_VENT_DELAY_MINUTES * 60.0, now=wct_dt)  # Issue #1199: UTC
        # Issue #1371: pre-cool is an OVERNIGHT banking phase. The classifier's window close is 10:00 on a warm
        # day and 17:00 on a mild one, so "close + 30 min" used to fire at 10:30 AM / 5:30 PM while people were
        # awake: it armed the sleep band's lowered ceiling for one cycle and the thermostat flipped
        # cool -> heat -> cool. The window-close trigger now counts only when it lands in the sleep window.
        if _in_sleep_window(dt_util.as_local(trigger), pre_cool_sleep_window_config(config)):
            pre_cool_target = _eligible_target(trigger)
            if pre_cool_target is None:
                return None
            _LOGGER.info(
                "Pre-cool scheduled for %s (nat-vent close %s + %dmin); target %.1f°F",
                dt_util.as_local(trigger).strftime("%H:%M"),
                c.window_close_time.strftime("%H:%M"),
                PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
                pre_cool_target,
            )
            return trigger
        _LOGGER.info(
            "Pre-cool: nat-vent close %s + %dmin is during awake hours; using the overnight trigger instead",
            c.window_close_time.strftime("%H:%M"),
            PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
        )

    # Fallback: wake_time - offset
    wake_str = schedule_time(config, CONF_WAKE_TIME, "06:30")
    wake_h, wake_m = int(wake_str.split(":")[0]), int(wake_str.split(":")[1])
    wake_dt = dt_util.as_local(datetime.combine(today, time(wake_h, wake_m)).replace(tzinfo=None))
    # If wake_time already passed, schedule for tomorrow night
    if wake_dt < now:
        wake_dt = wake_dt + timedelta(days=1)

    def _night_trigger(wake_at: datetime) -> datetime:
        trig = instant_after(-PRE_COOL_WAKE_OFFSET_HOURS * 3600.0, now=wake_at)  # Issue #1199: UTC
        # Issue #1371: never earlier than bedtime (a short night, e.g. 02:00 -> 05:00, would put wake - 4 h
        # before the occupant is asleep). Bedtime is the last sleep_time before this wake time.
        try:
            _sp = str(schedule_time(config, CONF_SLEEP_TIME, "22:30")).split(":")
            sleep_dt = dt_util.as_local(
                datetime.combine(wake_at.date(), time(int(_sp[0]), int(_sp[1]))).replace(tzinfo=None)
            )
            if sleep_dt >= wake_at:
                sleep_dt = sleep_dt - timedelta(days=1)
            if trig < sleep_dt:
                trig = dt_util.as_utc(sleep_dt)
        except ValueError, IndexError:
            pass  # malformed sleep_time: keep wake - offset
        return trig

    plan = sleep_plan(config)
    if plan is not None:  # Issue #2008: the coming night's own bedtime and wake-up; the night after when it is late
        night = plan.night(dt_util.as_local(now))
        while night is not None:
            trigger = max(instant_after(-PRE_COOL_WAKE_OFFSET_HOURS * 3600.0, now=night[1]), dt_util.as_utc(night[0]))
            if trigger > now:
                break
            night = plan.night(night[1])
        if night is None:
            return None
        wake_str = night[1].isoformat(timespec="minutes")
    else:
        trigger = _night_trigger(wake_dt)
    # Issue #1371: scheduled before wake (e.g. the 05:00 classification), "wake - 4 h" today is already in the
    # past, and the caller then skipped pre-cool altogether. The night that banks for the coming day is the
    # NEXT one, so move one day ahead.
    if plan is None and trigger <= now:
        trigger = _night_trigger(wake_dt + timedelta(days=1))
    pre_cool_target = _eligible_target(trigger)
    if pre_cool_target is None:
        return None
    _LOGGER.info(
        "Pre-cool scheduled for %s (wake_time %s - %.0fh fallback); target %.1f°F",
        dt_util.as_local(trigger).strftime("%H:%M"),
        wake_str,
        PRE_COOL_WAKE_OFFSET_HOURS,
        pre_cool_target,
    )
    return trigger


def _tou_bank_key(hold: Any) -> tuple | None:
    """(schedule, end, target, mode) of the bank a ``CurrentHold`` carries, or None (Issue #1404, briefing drift)."""
    bank = hold.bank if isinstance(hold, CurrentHold) else None
    if bank is None:
        return None
    return (bank.schedule_id, bank.ends.isoformat(), round(bank.target, 1), bank.mode)


def _aware_le(a: datetime, b: datetime) -> bool:
    """``a <= b`` for a mix of naive and aware datetimes (a naive one is read as local time)."""
    try:
        return a <= b
    except TypeError:
        return dt_util.as_local(a) <= dt_util.as_local(b)


def _with_hvac_mode(c: DayClassification, mode: str) -> DayClassification:
    """Issue #1544: ``c`` with its day mode replaced, for display. A shallow copy, never ``dataclasses.replace()``:
    DayClassification re-derives its recommendations (hvac_mode included) in ``__post_init__``."""
    out = copy.copy(c)
    out.hvac_mode = mode
    return out


def _zone_service_of(coord: Any) -> zc.ZoneService:
    """Issue #1544: ``ClimateAdvisorCoordinator.zone_service`` for ``coord``, read through the class so a partially
    built coordinator (tests bind single methods onto stubs) still gets a real answer: both families unless its
    engine answers."""
    return ClimateAdvisorCoordinator.zone_service(coord)


def _classification_day_highs(c: Any) -> tuple[float | None, ...]:
    """Today's and tomorrow's forecast highs from a day classification (Issue #1872), or () with none."""
    if c is None:
        return ()
    return (getattr(c, "today_high", None), getattr(c, "tomorrow_high", None))


def _compute_target_band_schedule(
    hourly_timestamps: list,
    config: dict,
    occupancy_mode: str,
    now: Any,
    thermal_model: dict | None = None,
    classification: Any | None = None,
    pre_cool_trigger_h: float | None = None,
    pre_cool_target: float | None = None,
    tou_precondition_window: tuple[datetime, datetime, float, str] | None = None,
    restore_hold: bool = False,
    tou_peaks: tuple[TouPeak, ...] = (),
    pre_cool_from: datetime | None = None,
    pre_cool_held: tuple[datetime, datetime, float] | None = None,
) -> list[dict]:
    """Compute the dynamic target band (lower/upper) for each hourly timestamp.

    Returns a list of dicts: [{"ts": ISO_str, "lower": float, "upper": float}].

    Logic per timestamp:
    - Away today: flat setback band ``[setback_heat, setback_cool]``.
    - Vacation (any day): deep setback band from setpoint_combinations.vacation_edges()
      (the optional vacation setpoints, else setback ± VACATION_SETBACK_EXTRA; Issue #1347).

    The trend ``setback_modifier`` is deliberately NOT applied to the away/vacation edges (Issue #1076):
    the engine's ``select_comfort_band()`` does not apply it either (dropped by #249 P3), and this chart
    must show what the thermostat actually holds. The modifier is consumed only by pre-cool
    (``pre_cool_target``, passed in by the caller).
    - Home/guest or future days when away: wake/sleep schedule with ramps.
      Wake ramp: 2h linear interpolation from sleep setback → comfort band.
      Sleep ramp: 1h linear interpolation from comfort band → sleep setback.

    Night-owl schedules (sleep_time < wake_time across midnight) are handled by
    normalising sleep_h += 24 and h += 24 when h < wake_h, keeping comparisons
    in chronological order.

    The sleep edges are the zone's Sleep Heating / Sleep Cooling temperatures, with the same defaults the
    engine's select_comfort_band() arms, never clamped to the away setback, even when sleep heat is below away
    heat or sleep cool above away cool (Issue #1366, closing the #1089 divergence). ``thermal_model`` is not
    read (Issue #2058 removed the learned setback depth); it is kept so callers need not change.

    ``tou_precondition_window`` (Issue #786): ``(window_start, window_end, target, mode)``
    — when a timestamp falls in ``[window_start, window_end)``, the resolved TOU banking
    target overrides ``lower`` (mode="cool", banking toward the floor) or ``upper``
    (mode="heat", banking toward the ceiling), applied as the final step after whichever
    branch above computed the base band — an additive override layer, same shape as the
    existing ``pre_cool_target`` mechanism. This guards the rare case where the
    pre-conditioning window overlaps a wake/sleep ramp transition, where the base band's
    computed value would otherwise not exactly match the commanded setpoint (mandatory
    Chart Coverage rule — the chart must never show a band conflicting with what the
    engine actually commands).

    ``restore_hold`` (Issue #1050, #1048 change 18): an arrival-home comfort restore is being
    HELD by the engine (manual override, unconfirmed change, door pause or open window), so
    the thermostat is still on the away setback. Home timestamps today that are not after
    ``now`` then show the setback band, so the chart never claims comfort the engine is not
    commanding. Later hours show the normal schedule (the hold is expected to clear).

    ``tou_peaks`` (Issue #1984, part B): the "Lower" high-cost periods ahead (``scheduler.peak_windows``). A
    timestamp inside one gets the engine's own adjustment (``automation.apply_tou_peak``, the same call
    ``select_comfort_band()`` makes), before the safety clamp: the band the thermostat holds during the period, so the
    prediction curve and the Comfort Score (which read this band) follow the savings the occupant chose.

    ``pre_cool_trigger_h`` is a clock time, so on its own it matches every night. ``pre_cool_from`` is the instant of
    that trigger: no earlier hour gets the dip. ``pre_cool_held`` (``(since, wake, ceiling)``) is the pre-cool the
    thermostat holds now, drawn for the rest of tonight whatever the next night will do.
    """
    setback_heat = float(config.get("setback_heat", DEFAULT_SETBACK_HEAT))
    setback_cool = float(config.get("setback_cool", DEFAULT_SETBACK_COOL))
    sleep_heat = temperature_setting_f(config, "sleep_heat")
    sleep_cool = temperature_setting_f(config, "sleep_cool")
    # Issue #1087: the awake edges the thermostat is armed with (widened by aggressive savings) -- the
    # chart's wake/sleep ramps interpolate to/from THESE, not the plain comfort edges.
    # Issue #2004: read per timestamp, so a comfort period shows for exactly its hours.
    _savings = bool(config.get("aggressive_savings", False))

    # Issue #1076: the away/vacation setback edges are the raw config values, exactly what the engine's
    # select_comfort_band() commands -- no trend setback_modifier (see docstring).

    wake_time = _parse_time(schedule_time(config, CONF_WAKE_TIME, "06:30"))
    sleep_time_cfg = _parse_time(schedule_time(config, CONF_SLEEP_TIME, "22:30"))
    wake_h = wake_time.hour + wake_time.minute / 60.0
    sleep_h = sleep_time_cfg.hour + sleep_time_cfg.minute / 60.0
    wake_ramp_h = 2.0
    sleep_ramp_h = 1.0

    # I6: midnight wraparound — night-owl schedules where sleep < wake (e.g. sleep=01:00, wake=09:00)
    night_owl = wake_h > sleep_h
    if night_owl:
        sleep_h += 24  # normalise to a > wake_h value (e.g. 1 → 25)

    now_date = now.date() if hasattr(now, "date") else None
    plan = sleep_plan(config)  # Issue #2008: each date's own wake-up and bedtime

    def _pre_cool_ceiling(at: datetime, past_trigger_clock: bool) -> float | None:
        """The pre-cool ceiling in force or planned at ``at`` (a sleep-band hour), else None."""

        def _like(edge: datetime) -> datetime:
            return edge if at.tzinfo is not None else dt_util.as_local(edge).replace(tzinfo=None)

        if pre_cool_held is not None and _like(pre_cool_held[0]) <= at < _like(pre_cool_held[1]):
            return pre_cool_held[2]
        if pre_cool_target is None or not past_trigger_clock:
            return None
        return pre_cool_target if pre_cool_from is None or at >= _like(pre_cool_from) else None

    result = []
    for ts in hourly_timestamps:
        if ts is None:
            continue
        ts_date = ts.date() if hasattr(ts, "date") else None

        # I5: vacation applies setback to ALL days (not just today); away only applies to today
        arriving = arrival_span(config, ts) if occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION) else None
        if arriving is not None:  # Issue #1981: kept as if somebody were home
            lower, upper = arrival_edges(config, arriving, ts)
        elif occupancy_mode == OCCUPANCY_VACATION:
            lower, upper = vacation_edges(config)  # Issue #1347: same resolver as the engine
        elif ts_date == now_date and (occupancy_mode == OCCUPANCY_AWAY or (restore_hold and ts <= now)):
            lower = setback_heat
            upper = setback_cool
        elif plan is not None:
            share = plan.awake_share(ts, wake_ramp_h, sleep_ramp_h)
            awake_heat, awake_cool = awake_comfort_edges(config, aggressive_savings=_savings, at=ts)
            lower = sleep_heat + share * (awake_heat - sleep_heat)
            upper = sleep_cool + share * (awake_cool - sleep_cool)
            if share == 0.0:
                dip = _pre_cool_ceiling(
                    ts, pre_cool_trigger_h is not None and plan.in_sleep_past(ts, pre_cool_trigger_h)
                )
                upper = dip if dip is not None else upper
        else:
            # Home/guest schedule (or future days when away)
            h = ts.hour + ts.minute / 60.0
            awake_heat, awake_cool = awake_comfort_edges(config, aggressive_savings=_savings, at=ts)
            # I6: normalise h for night-owl schedules
            h_n = h + 24 if (night_owl and h < wake_h) else h

            if h_n < wake_h:
                # Pre-wake: sleep band; apply pre-cool ceiling from trigger time onward
                lower = sleep_heat
                dip = _pre_cool_ceiling(ts, pre_cool_trigger_h is not None and h_n >= pre_cool_trigger_h)
                upper = dip if dip is not None else sleep_cool
            elif h_n < wake_h + wake_ramp_h:
                # Wake ramp: interpolate toward comfort
                frac = (h_n - wake_h) / wake_ramp_h
                lower = sleep_heat + frac * (awake_heat - sleep_heat)
                upper = sleep_cool + frac * (awake_cool - sleep_cool)
            elif h_n < sleep_h:
                # Awake: comfort band (Issue #1087: incl. the aggressive-savings margin)
                lower = awake_heat
                upper = awake_cool
            elif h_n < sleep_h + sleep_ramp_h:
                # Sleep ramp: interpolate toward sleep setback
                frac = (h_n - sleep_h) / sleep_ramp_h
                lower = awake_heat + frac * (sleep_heat - awake_heat)
                upper = awake_cool + frac * (sleep_cool - awake_cool)
            else:
                # Post-sleep: sleep band; apply pre-cool ceiling from trigger time onward
                lower = sleep_heat
                dip = _pre_cool_ceiling(ts, pre_cool_trigger_h is not None and h_n >= pre_cool_trigger_h)
                upper = dip if dip is not None else sleep_cool

        # Issues #2004 / #2008: a planned or running "Start early", as select_comfort_band() applies it.
        if not (restore_hold and ts <= now):
            lower, upper = early_edges(config, ts, lower, upper, ramp=timedelta(hours=wake_ramp_h))

        # Issue #1984 (part B): a Lower / Off high-cost period covering this hour, as select_comfort_band() applies it.
        for _peak in tou_peaks:
            if _peak.covers(ts):
                _occ = occupancy_mode if occupancy_mode == OCCUPANCY_VACATION or ts_date == now_date else OCCUPANCY_HOME
                _occ = _occ if arriving is None else OCCUPANCY_HOME
                _peak_band = apply_tou_peak(
                    ComfortBand(floor=lower, ceiling=upper, active="floor", reason=""),
                    _peak,
                    day_mode=getattr(classification, "hvac_mode", None),
                    occupancy_mode=_occ,
                    config=config,
                )
                lower, upper = _peak_band.floor, _peak_band.ceiling
                break

        # Issue #1983: the lowest / highest safe temperatures the occupant set bound the band, as the engine's
        # select_comfort_band() arms it (a no-op when unset).
        lower, upper = clamp_to_safety(lower, upper, config)

        # Issue #786: TOU pre-conditioning override — additive, applied after whichever
        # branch above computed the base band (see docstring).
        if tou_precondition_window is not None:
            _window_start, _window_end, _tou_target, _tou_mode = tou_precondition_window
            if _window_start <= ts < _window_end:
                if _tou_mode == "cool":
                    lower = _tou_target
                elif _tou_mode == "heat":
                    upper = _tou_target

        result.append({"ts": ts.isoformat(), "lower": round(lower, 1), "upper": round(upper, 1)})

    return result


def _find_ceiling_breach_time(
    predicted_indoor: list[dict] | None,
    comfort_cool: float,
    tolerance: float = 0.0,
) -> datetime | None:
    """Return the first timestamp in predicted_indoor where temp > comfort_cool + tolerance.

    Args:
        predicted_indoor: List of {"ts": ISO-string, "temp": float} dicts from ODE curve.
        comfort_cool: Upper comfort bound (°F).
        tolerance: Additional threshold buffer (°F); 0.0 by default. (The gate-bridge tolerance that
            used it was removed in Issue #1512.)

    Returns:
        datetime of first breach entry, or None if no breach or empty curve.
    """
    if not predicted_indoor:
        return None
    threshold = comfort_cool + tolerance
    for entry in predicted_indoor:
        temp = entry.get("temp")
        if temp is not None and temp > threshold:
            ts_str = entry.get("ts")
            if ts_str:
                try:
                    return datetime.fromisoformat(ts_str)
                except ValueError, TypeError:
                    continue
    return None


def _compute_day_hvac_modes(
    hourly_forecast: list[dict] | None,
    now: Any,
    classification: Any | None = None,
) -> dict[Any, str]:
    """Classify each future calendar day's HVAC mode ("heat"/"cool"/"off") from its
    forecast high (Issue #802 — extracted verbatim from
    ``_build_predicted_indoor_future()``'s former inline block; that function now calls
    this in place of its own copy — bit-identical output required. The chart's forward
    regime prediction (``walk_forward_regime()``) is this function's second caller).

    Today's entry is overridden with the live classification's real ``hvac_mode`` —
    ``_day_mode()``'s own threshold logic only sees remaining forecast entries, which in
    the evening are cold night temps (max<60°F even on a 68°F day), causing a spurious
    "heat" mode that triggers the Q_hvac bug.

    Returns ``{}`` when ``hourly_forecast`` has no parseable entries (mirrors the
    original code's "no valid entries" early-return path — callers must handle an empty
    dict explicitly, the same way the original handled an empty ``day_highs``).
    """
    day_highs: dict = {}
    parse_errors = 0
    for entry in hourly_forecast or []:
        dt_str = entry.get("datetime") or entry.get("time")
        if not dt_str:
            parse_errors += 1
            continue
        try:
            dt_obj = datetime.fromisoformat(dt_str)
            local_ts = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
            temp = entry.get("temperature")
            if temp is not None:
                day_highs.setdefault(local_ts.date(), []).append(float(temp))
        except (ValueError, TypeError) as exc:
            parse_errors += 1
            _LOGGER.debug("_compute_day_hvac_modes: skipping %r — %s", dt_str, exc)

    if parse_errors:
        _LOGGER.warning(
            "_compute_day_hvac_modes: %d entries failed to parse",
            parse_errors,
        )
    if not day_highs:
        return {}

    def _day_mode(temps: list[float]) -> str:
        high = max(temps)
        if high >= THRESHOLD_HOT:
            return "cool"
        if high >= THRESHOLD_WARM or high >= THRESHOLD_MILD:
            return "off"
        return "heat"

    day_modes = {d: _day_mode(t) for d, t in day_highs.items()}
    _today_date = dt_util.as_local(now).date()
    if classification is not None and hasattr(classification, "hvac_mode"):
        day_modes[_today_date] = classification.hvac_mode
        _LOGGER.debug(
            "_compute_day_hvac_modes: today mode overridden from classification: %s",
            classification.hvac_mode,
        )
    _LOGGER.debug(
        "_compute_day_hvac_modes: %d days classified: %s",
        len(day_modes),
        {str(d): m for d, m in sorted(day_modes.items())},
    )
    return day_modes


def _is_own_setpoint_echo(self: Any, new_state: Any) -> bool:
    """The thermostat reports CA's own write that changed only the humid-overcool term (Issue #1694) or the overshoot
    limiter's term (Issue #1956); stub-safe."""
    engine = getattr(self, "automation_engine", None)
    check = getattr(engine, "overcool_adjustment_echo", None)
    if not callable(check):
        return False
    try:
        return check(self._read_thermostat_setpoint_f(new_state, str(getattr(new_state, "state", "")))) is True
    except Exception:  # noqa: BLE001 - a chart row must never break the listener
        return False


def _build_predicted_indoor_future(
    hourly_forecast: list[dict] | None,
    config: dict[str, Any],
    now: Any,
    current_indoor_temp: float | None = None,
    thermal_model: dict | None = None,
    occupancy_mode: str = OCCUPANCY_HOME,
    classification: Any | None = None,
    band_schedule: list[dict] | None = None,
    tou_precondition_window: tuple[datetime, datetime, float, str] | None = None,
    tomorrow_window: tuple[bool, Any, Any] | None = None,
    zone_service: zc.ZoneService | None = None,
    observed: tuple[str, float | None] | None = None,
    ventilation: vent_input.VentilationForecast | None = None,
) -> list[dict]:
    """Build future predicted indoor temps from the automation plan.

    ``ventilation`` (Issue #1914): what the zone's mechanical ventilator is expected to do (``_ventilation_forecast``).
    With the windows closed, an hour expected in outdoor-air (bypass) mode uses the learned ``k_vent_bypass`` and an
    hour expected in heat recovery ``k_vent_mech`` in place of ``k_passive`` (each only once learned: until then the
    closed-house rate). Each step is judged by the hour it starts in. None = no ventilator (unchanged).

    ``observed`` (Issue #1775, observe-only display): the thermostat's own ``(mode, setpoint_f)``. heat / cool with a
    setpoint hold that setpoint on that side for every hour, off is passive drift; the plan's day mode and band are
    not used (the zone's equipment still decides what can run). None, or any other mode = the plan, as before.

    ``zone_service`` (Issue #1544): the families the zone serves. A day mode the zone cannot run (cool on a heat-only
    zone, heat on a cool-only one, or a side a lockout / the season takes away) is simulated as passive drift, the
    nearest-edge heating override needs heat, and the overnight pre-cool needs cool. None = both (unchanged).

    Window-open hours (k_vent_window substitution) follow ``window_span.planned_window_spans``, the one rule v4 uses
    (Issue #1391): today's planned span on today's date and, when known, ``tomorrow_window`` (recommended, open, close)
    on tomorrow's. The clock times are never repeated on another day; ``None`` (tomorrow unknown) = closed.

    When thermal_model has "low" confidence or above, uses the physics ODE:
      T(t+dt) = T_outdoor + (T - T_outdoor)*exp(k_p*dt) + (Q/k_p)*(exp(k_p*dt) - 1)
    Otherwise falls back to the setpoint-schedule approach (mirrors automation plan).

    Fallback (setpoint-schedule):
    - heat days: sleep_heat overnight, comfort_heat waking
    - cool days: sleep_cool overnight, comfort_cool waking
    - off days: outdoor + 2°F buffer, floored at setback_heat

    Args:
        band_schedule: Pre-computed _compute_target_band_schedule() output (Issue #470).
            When provided, reused directly instead of recomputing pre-cool trigger/target
            and calling _compute_target_band_schedule() again — the caller (get_chart_data())
            already computes it once via the canonical self._compute_pre_cool_trigger_time().
            When omitted (e.g. direct unit tests of this function), falls back to computing
            it internally as before, for full backward compatibility.

    Returns list of {"ts": ISO_str, "temp": float} for hours strictly after now.
    """
    if not hourly_forecast:
        if classification is not None:
            _LOGGER.debug("_build_predicted_indoor_future: no hourly_forecast — using cosine fallback")
            # Build synthetic hourly list from cosine model so the function can proceed
            # normally. Each hour is anchored to today's calendar date unless that hour
            # has already passed, in which case it rolls to tomorrow — giving a rolling
            # ~24h window starting from "now".
            now_local = dt_util.as_local(dt_util.now())
            today_entries = _synthesize_hourly_day(
                classification.today_high, classification.today_low, now_local.date()
            )
            tomorrow_entries = _synthesize_hourly_day(
                classification.today_high,
                classification.today_low,
                now_local.date() + timedelta(days=1),
            )
            synthetic = []
            for today_entry, tomorrow_entry in zip(today_entries, tomorrow_entries, strict=True):
                future_dt = datetime.fromisoformat(today_entry["datetime"])
                synthetic.append(tomorrow_entry if future_dt <= now_local else today_entry)
            hourly_forecast = synthetic
        else:
            _LOGGER.debug("_build_predicted_indoor_future: no hourly_forecast — returning empty")
            return []

    _LOGGER.debug(
        "_build_predicted_indoor_future: %d forecast entries, now=%s",
        len(hourly_forecast),
        now.isoformat() if hasattr(now, "isoformat") else now,
    )

    comfort_heat = float(config.get("comfort_heat", DEFAULT_COMFORT_HEAT))
    comfort_cool = float(config.get("comfort_cool", DEFAULT_COMFORT_COOL))
    setback_heat = float(config.get("setback_heat", DEFAULT_SETBACK_HEAT))  # absolute floor for heat

    # --- Classify each future day by forecast high (Issue #802: extracted to
    # _compute_day_hvac_modes() so the chart's forward regime prediction can reuse the
    # exact same per-day classification instead of a second, divergent copy) ---
    day_modes = _compute_day_hvac_modes(hourly_forecast, now, classification)
    _service = zone_service if zone_service is not None else zc.FULL_SERVICE
    _observed_mode: str | None = None
    _observed_sp: float | None = None
    if observed is not None and observed[0] in ("heat", "cool", "off"):
        _observed_mode = observed[0]
        _observed_sp = observed[1] if observed[0] != "off" and isinstance(observed[1], (int, float)) else None
        if _observed_mode != "off" and _observed_sp is None:
            _observed_mode = None  # no setpoint to hold: the plan
    if not day_modes:
        _LOGGER.warning(
            "_build_predicted_indoor_future: no valid entries in %d-entry forecast — "
            "predicted indoor will be empty. First entry: %r",
            len(hourly_forecast),
            hourly_forecast[0] if hourly_forecast else None,
        )
        return []

    # Decide whether to use physics simulation or setpoint-schedule fallback.
    # Physics requires: k_passive from any confident source, and a seed temp.
    _use_physics = False
    _k_passive: float | None = None
    _k_active_heat: float | None = None
    _k_active_cool: float | None = None
    _k_solar: float | None = None
    _k_vent_window: float | None = None
    # Issue #587 (2.8 scope boundary): k_vent_fan is learned/displayed but NOT wired
    # into per-hour forecast selection below — there is no forecast-time fan/WHF
    # schedule to key a per-hour fan-active computation off (classification's window
    # fields are window_open_time/window_close_time/windows_recommended only, no
    # fan/WHF-schedule field exists). Retrofitting a forecast fan-schedule concept is
    # its own future dedicated design pass. Its only live use here is the conservative
    # "does *any* solar/vent signal exist" branch condition below.
    _k_vent_fan: float | None = None
    _k_vent_mech: float | None = None  # Issue #1914
    _k_vent_bypass: float | None = None
    # _phase_offset: when model has a learned value use it; otherwise 0.0 preserves
    # pre-feature behavior for callers that do not supply solar_phase_offset_h.
    # (THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT=2 is applied by the coordinator's
    # self._solar_phase_offset instance attribute, not by this standalone function.)
    _phase_offset: float = 0.0
    if thermal_model and current_indoor_temp is not None:
        _conf = thermal_model.get("confidence", "none")
        _conf_k_passive = thermal_model.get("confidence_k_passive")
        _k_passive = thermal_model.get("k_passive")
        _k_active_heat = thermal_model.get("k_active_heat")
        _k_active_cool = thermal_model.get("k_active_cool")
        _k_solar = thermal_model.get("k_solar")
        # Not learned_vent_rate (Issue #1872 review B#4, deliberately left): this physics path takes the stored value
        # as is, a 0.0 window rate included (an inert house, test_thermal_predictions), while the start gate reads a
        # non-negative rate as "not learned".
        _k_vent_window = thermal_model.get("k_vent_window")
        _k_vent_fan = thermal_model.get("k_vent_fan")
        _k_vent_mech = thermal_model.get("k_vent_mech")
        _k_vent_bypass = thermal_model.get("k_vent_bypass")
        _raw_phase = thermal_model.get("solar_phase_offset_h")
        _phase_offset = float(_raw_phase) if _raw_phase is not None else 0.0
        # Issue #1512: no gate bridge. A home with no closed-house k_passive is not physics-eligible; the
        # window-open hours below still use k_vent_window, but it never stands in for k_passive.
        _physics_eligible, _k_passive = physics_eligibility(_conf, _conf_k_passive, _k_passive, _k_vent_window)
        if _physics_eligible:
            _use_physics = True
            _LOGGER.debug(
                "_build_predicted_indoor_future: using physics model "
                "(conf=%s conf_k_passive=%s k_passive=%.4f k_active_heat=%s k_active_cool=%s)",
                _conf,
                _conf_k_passive,
                _k_passive,
                f"{_k_active_heat:.2f}" if _k_active_heat is not None else "None",
                f"{_k_active_cool:.2f}" if _k_active_cool is not None else "None",
            )
        else:
            _LOGGER.debug(
                "_build_predicted_indoor_future: using fallback ramp (conf=%s k_passive=%s indoor=%s)",
                _conf,
                f"{_k_passive:.4f}" if _k_passive is not None else "None",
                f"{current_indoor_temp:.1f}" if current_indoor_temp is not None else "None",
            )
    elif not _use_physics:
        _LOGGER.debug("_build_predicted_indoor_future: using fallback ramp (no model or no indoor temp)")

    # B3: Pre-compute the full band schedule for all future timestamps in one call,
    # then look up per entry. Avoids re-parsing config + ramp math 24+ times.
    #
    # Issue #470: when the caller (get_chart_data()) already computed this schedule
    # once via the canonical self._compute_pre_cool_trigger_time(), reuse it directly
    # instead of recomputing it here via an independent (and not identical) inline
    # pre-cool trigger-time formula. Both read the same configured sleep temperatures (Issue #2058).
    if band_schedule is not None:
        _band_lookup: dict[str, dict] = {b["ts"]: b for b in band_schedule}
    else:
        _future_timestamps_for_band: list = []
        for _fc in hourly_forecast:
            _dt_s = _fc.get("datetime") or _fc.get("time")
            if not _dt_s:
                continue
            try:
                _dt_o = datetime.fromisoformat(_dt_s)
                _lts = dt_util.as_local(_dt_o) if _dt_o.tzinfo else _dt_o
                if _lts > now:
                    _future_timestamps_for_band.append(_lts)
            except ValueError, TypeError:
                pass
        # Compute pre-cool band parameters so the prediction curve tracks the pre-cool setpoint
        _ode_pc_trigger_h: float | None = None
        _ode_pc_target: float | None = None
        # Issue #1378: eligibility for the coming night (the one ending at the next wake-up), judged on the day it
        # wakes into, as the scheduler judges it.
        _ode_pc_modifier = (
            resolve_pre_cool_modifier_for_night(classification, config, at=now, now=now)
            if classification is not None
            else None
        )
        if _ode_pc_modifier is not None and not _service.cool:
            _ode_pc_modifier = None  # Issue #1544: no overnight pre-cool in a zone that cannot cool now
        if _ode_pc_modifier is not None:
            from .const import (
                PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
                PRE_COOL_WAKE_OFFSET_HOURS,
            )

            _wct = getattr(classification, "window_close_time", None)
            if _wct is not None:
                _ode_pc_trigger_h = _wct.hour + _wct.minute / 60.0 + PRE_COOL_POST_NAT_VENT_DELAY_MINUTES / 60.0
            else:
                _wake_str = schedule_time(config, CONF_WAKE_TIME, "06:30")
                _wake_h_raw = int(_wake_str.split(":")[0]) + int(_wake_str.split(":")[1]) / 60.0
                _ode_pc_trigger_h = _wake_h_raw - PRE_COOL_WAKE_OFFSET_HOURS
            _ode_pc_target = compute_pre_cool_target(config, _ode_pc_modifier)

        _computed_band_schedule = _compute_target_band_schedule(
            _future_timestamps_for_band,
            config,
            occupancy_mode,
            now,
            thermal_model=thermal_model,
            classification=classification,
            pre_cool_trigger_h=_ode_pc_trigger_h,
            pre_cool_target=_ode_pc_target,
            tou_precondition_window=tou_precondition_window,
        )
        _band_lookup = {b["ts"]: b for b in _computed_band_schedule}

    # Pre-compute window schedule for per-hour ventilation switching (Phase 2C).
    # k_vent_window is the total measured k during ventilated conditions — replacement
    # semantics, not addition. Window-open hours substitute k_vent_window for k_passive.
    _windows_recommended = bool(classification.windows_recommended) if classification else False
    _window_open_time = getattr(classification, "window_open_time", None) if classification else None
    _window_close_time = getattr(classification, "window_close_time", None) if classification else None
    _window_spans = window_span.planned_window_spans(
        now,
        (_windows_recommended, _window_open_time, _window_close_time),
        tomorrow_window,
        fallback_hours=0,  # v3 never invented a span without planned times
    )

    result: list[dict[str, Any]] = []
    skipped_past = 0
    _t_current = current_indoor_temp  # running indoor temp for physics simulation
    _prev_ts = now  # previous timestamp for dt calculation

    for entry in hourly_forecast:
        dt_str = entry.get("datetime") or entry.get("time")
        if not dt_str:
            continue
        try:
            dt_obj = datetime.fromisoformat(dt_str)
            local_ts = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
        except ValueError, TypeError:
            continue
        if local_ts <= now:
            skipped_past += 1
            continue
        outdoor = entry.get("temperature")
        mode = day_modes.get(local_ts.date(), "off")
        if not _service.serves(mode):
            mode = "off"  # Issue #1544: nothing runs the family this zone cannot serve; the house drifts

        # Look up pre-computed band entry for this timestamp
        _band = _band_lookup.get(local_ts.isoformat(), {"lower": comfort_heat, "upper": comfort_cool})
        if _observed_mode is not None:
            # Issue #1775: observe-only, the thermostat's own mode and setpoint, not the plan's.
            mode = _observed_mode if _service.serves(_observed_mode) else "off"
            if _observed_sp is not None:
                _band = {"lower": _observed_sp, "upper": _observed_sp}

        # Per-hour window-open check.
        _hour_windows_open = _k_vent_window is not None and window_span.window_open_at(_window_spans, local_ts)

        _use_physics_for_hour = _use_physics

        # Issue #1067: nearest-edge arming, HEATING breach only. The real thermostat defends whichever
        # comfort edge the house is outside of, so a cool mild morning that starts under the floor heats
        # even though the day mode is "off"/"cool". Uses the SAME pure leaf as the engine
        # (decide_comfort_family) and the SAME band the chart displays (_band), so no band math is
        # duplicated. Only a below-floor BREACH overrides the day mode: inside the band the armed edge
        # exerts no force in the ODE, so margin/hysteresis-gap picks cannot change the curve.
        # The ABOVE-ceiling direction of THIS function is deliberately UNCHANGED (day-mode driven; we never
        # clamp the curve at the ceiling). BUT the curve's LATER hours can now be higher: after a morning
        # floor-heating the whole remaining curve starts from the floor instead of drifting below it, so
        # the ODE ceiling guard (automation.py -> decide_ode_ceiling_guard) may predict an afternoon
        # ceiling breach sooner, or for the first time. This is deliberate and more realistic (the real
        # thermostat does heat), and it also shifts the nat-vent plan cutoff, the briefing, the
        # chart-log archive and control_quality prediction_error.
        # Divergence (documented in docs/08-COMPUTATION-REFERENCE.md): the settling guard (Issue #1073)
        # is left disabled (recency_window_min=0) -- the forecast has no equipment-run clock.
        # Physics hours only: the setpoint-schedule fallback is a coarse ramp, left untouched. The
        # leaf reads the ODE state (_t_current), never a fallback band-edge value.
        if _use_physics_for_hour and outdoor is not None and _t_current is not None:
            _tou_active_hour = False
            if tou_precondition_window is not None:
                _tou_active_hour = tou_precondition_window[0] <= local_ts < tou_precondition_window[1]
            _arm_decision = decide_comfort_family(
                ComfortFamilyInputs(
                    current_family=None,  # no carried family: only used by the (disabled) settling guard
                    default_family="heating" if mode == "heat" else "cooling",
                    indoor=_t_current,
                    floor=float(_band["lower"]),
                    ceiling=float(_band["upper"]),
                    margin_f=COMFORT_MIN_ARMING_MARGIN_F,
                    # Open-window hours are nat-vent hours: the engine's selector defers there.
                    natural_vent_active=_hour_windows_open,
                    whf_owns_hvac=False,
                    now=local_ts,
                    tou_precondition_active=_tou_active_hour,
                )
            )
            if (
                _arm_decision.outcome is not ComfortFamilyOutcome.NOT_APPLICABLE
                and _arm_decision.breach
                and _arm_decision.target_family == "heating"
                and mode != "heat"
                and _service.heat
                and _observed_mode is None
            ):
                _LOGGER.debug(
                    "_build_predicted_indoor_future: hour=%s nearest-edge arming overrides day mode %s -> heat "
                    "(indoor=%.1f floor=%.1f)",
                    local_ts.strftime("%H:%M"),
                    mode,
                    _t_current,
                    float(_band["lower"]),
                )
                mode = "heat"

        if _use_physics_for_hour and _t_current is not None and outdoor is not None:
            if mode == "heat":
                setpoint = _band["lower"]
                k_active_for_mode = _k_active_heat
            elif mode == "cool":
                setpoint = _band["upper"]
                k_active_for_mode = _k_active_cool
            else:
                setpoint = None  # HVAC off — pure passive decay
                k_active_for_mode = None

            # Time step in hours between consecutive entries
            try:
                dt_hours = (local_ts - _prev_ts).total_seconds() / 3600.0
            except Exception:
                dt_hours = 1.0
            dt_hours = max(dt_hours, 1 / 60.0)  # floor at 1 min

            # Per-hour k selection: window-open hours use k_vent_window (total ventilated
            # rate) as a replacement for k_passive. k_vent_window is measured as the total
            # effective k during ventilated conditions — replacement semantics, not addition.
            _k_passive_for_hour = _k_vent_window if _hour_windows_open else _k_passive
            # Issue #1914: windows closed, the ventilator expected to run this hour: its own learned rate, the same
            # replacement semantics (each rate is the total measured with the ventilator running).
            _vent_kind = ventilation.kind_at(_prev_ts) if ventilation is not None and not _hour_windows_open else None
            if _vent_kind == vent_input.KIND_OUTDOOR_AIR and _k_vent_bypass is not None:
                _k_passive_for_hour = _k_vent_bypass
            elif _vent_kind == vent_input.KIND_RECOVERY and _k_vent_mech is not None:
                _k_passive_for_hour = _k_vent_mech
            if _vent_kind is not None:
                _LOGGER.debug(
                    "_build_predicted_indoor_future: hour=%s ventilation=%s k=%s",
                    local_ts.strftime("%H:%M"),
                    _vent_kind,
                    _k_passive_for_hour,
                )
            if _hour_windows_open:
                _LOGGER.debug(
                    "_build_predicted_indoor_future: hour=%s using k_vent_window=%.4f (windows open %s–%s)",
                    local_ts.strftime("%H:%M"),
                    _k_vent_window,
                    _window_open_time,
                    _window_close_time,
                )

            # Issue #587: conservative branch-selection form — includes k_vent_fan
            # alongside k_solar/k_vent_window rather than assuming it's never
            # independently populated (verified: it can be, once vent_fan_decay
            # observations commit; see 2.8 for why it's not used in _k_passive_for_hour
            # selection above even when this branch is taken for its sake).
            if _k_solar is not None or _k_vent_window is not None or _k_vent_fan is not None:
                _t_current = _simulate_indoor_physics_v3(
                    _t_current,
                    float(outdoor),
                    _k_passive_for_hour,  # type: ignore[arg-type]
                    k_active_for_mode,
                    dt_hours,
                    setpoint,
                    comfort_heat=comfort_heat,
                    comfort_cool=comfort_cool,
                    k_solar=_k_solar,
                    solar_factor=_solar_factor(local_ts.hour, _phase_offset),
                    hvac_mode=mode,
                )
            else:
                _t_current = _simulate_indoor_physics(
                    _t_current,
                    float(outdoor),
                    _k_passive_for_hour,  # type: ignore[arg-type]
                    k_active_for_mode,
                    dt_hours,
                    setpoint,
                    comfort_heat=comfort_heat,
                    comfort_cool=comfort_cool,
                    hvac_mode=mode,
                )
            temp = _t_current
        else:
            # Setpoint-schedule fallback
            if mode == "heat":
                temp = _band["lower"]
            elif mode == "cool":
                temp = _band["upper"]
            else:
                # Off-day ramp: anchor to current indoor when available — a stable home
                # sitting at 69°F is better predicted by its actual reading than by
                # outdoor+2°F (which would be ~58°F on a cold day).  Fall back to
                # outdoor+2°F only when no indoor seed exists.
                if _t_current is not None:
                    temp = _t_current
                elif outdoor is not None:
                    temp = max(setback_heat, float(outdoor) + 2.0)
                else:
                    temp = comfort_heat

        _prev_ts = local_ts
        result.append({"ts": local_ts.isoformat(), "temp": round(temp, 1)})

    _LOGGER.debug(
        "_build_predicted_indoor_future: %d past skipped, %d future returned",
        skipped_past,
        len(result),
    )
    if not result:
        _LOGGER.warning(
            "_build_predicted_indoor_future: zero future entries (now=%s, forecast %r → %r)",
            now.isoformat() if hasattr(now, "isoformat") else now,
            ((hourly_forecast[0].get("datetime") or hourly_forecast[0].get("time")) if hourly_forecast else None),
            ((hourly_forecast[-1].get("datetime") or hourly_forecast[-1].get("time")) if hourly_forecast else None),
        )

    # Expand hourly ODE output to 30-min resolution via linear interpolation.
    # This gives the prediction archive 30-min granularity matching chart_log cadence
    # and eliminates the step-function artifact on the historical chart.
    _interp: list[dict] = []
    for _i, _pt in enumerate(result):
        _interp.append(_pt)
        if _i + 1 < len(result):
            _next = result[_i + 1]
            try:
                _pt_dt = datetime.fromisoformat(_pt["ts"])
                _next_dt = datetime.fromisoformat(_next["ts"])
            except ValueError, KeyError:
                continue
            _mid_dt = _pt_dt + (_next_dt - _pt_dt) / 2
            _mid_temp = round((_pt["temp"] + _next["temp"]) / 2, 1)
            _interp.append({"ts": _mid_dt.isoformat(), "temp": _mid_temp})
    result = _interp

    return result


def _cosine_outdoor_curve(high: float, low: float) -> list[dict]:
    """Sinusoidal outdoor temperature model (peak 3 PM, trough 3 AM).

    This is the original prediction model, now used as a fallback when
    hourly forecast data is not available from the weather integration.
    """
    mid = (high + low) / 2.0
    amp = (high - low) / 2.0
    return [
        {
            "hour": h,
            "temp": round(mid + amp * math.cos(2 * math.pi * (h - 15) / 24), 1),
        }
        for h in range(24)
    ]


def _build_outdoor_curve(
    high: float,
    low: float,
    hourly_forecast: list[dict] | None,
) -> list[dict]:
    """Build 24 hourly outdoor temperature predictions.

    Uses actual hourly forecast data for the *shape* of the curve (when
    peaks and troughs occur), then normalises the result so the range
    spans the daily forecast ``high`` / ``low``.  Falls back to the
    sinusoidal model when no usable hourly data is available.
    """
    if not hourly_forecast:
        return _cosine_outdoor_curve(high, low)

    # Parse hourly entries into an integer-hour lookup (today only).
    # Use dt_util for timezone-aware "today" so UTC datetimes are
    # compared against the correct local date.
    today = dt_util.now().date()
    known: dict[int, float] = {}
    for entry in hourly_forecast:
        dt_str = entry.get("datetime") or entry.get("time")
        temp = entry.get("temperature") if entry.get("temperature") is not None else entry.get("temp")
        if dt_str is None or temp is None:
            continue
        try:
            dt_obj = datetime.fromisoformat(dt_str)
            # Convert to local time before extracting the date so that
            # UTC timestamps map to the correct calendar day.
            local_dt = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
            if local_dt.date() != today:
                continue
            known[local_dt.hour] = float(temp)
        except ValueError, TypeError:
            continue

    if not known:
        return _cosine_outdoor_curve(high, low)

    # Fill all 24 hours: known values, linear interpolation for gaps,
    # cosine fallback at the edges.
    cosine = {p["hour"]: p["temp"] for p in _cosine_outdoor_curve(high, low)}
    known_hours = sorted(known)
    raw: list[float] = []

    for h in range(24):
        if h in known:
            raw.append(known[h])
        else:
            before = [k for k in known_hours if k < h]
            after = [k for k in known_hours if k > h]
            if before and after:
                h0, h1 = before[-1], after[0]
                frac = (h - h0) / (h1 - h0)
                raw.append(known[h0] + frac * (known[h1] - known[h0]))
            else:
                raw.append(cosine[h])

    # Normalise so the curve spans the daily high/low.  The hourly
    # forecast often has a narrower range than the daily summary; this
    # keeps the shape realistic while honouring the reported extremes.
    raw_min = min(raw)
    raw_max = max(raw)
    if raw_max - raw_min > 0.1:
        scale = (high - low) / (raw_max - raw_min)
        result = [{"hour": h, "temp": round(low + (t - raw_min) * scale, 1)} for h, t in enumerate(raw)]
    else:
        # Flat or near-flat hourly data — fall back to cosine
        result = _cosine_outdoor_curve(high, low)

    return result


def _synthesize_hourly_day(high: float, low: float, day_date: date, hours: range | None = None) -> list[dict]:
    """Build synthetic hourly forecast entries for a specific calendar date.

    Uses the sinusoidal cosine outdoor-temperature model (peak 3 PM, trough 3 AM)
    to shape the day, scaled to the given ``high``/``low``. Extracted from the
    former inline cosine-fallback block in ``_build_predicted_indoor_future()``
    (Issue #906) so it can be reused both for that fallback (today/tomorrow) and
    for chart forecast extension beyond met.no's 48-hour hourly horizon
    (arbitrary future ``day_date``, potentially many days out).

    Each hourly timestamp is built via
    ``dt_util.as_local(datetime.combine(day_date, time(hour=h)).replace(tzinfo=None))``
    — the same DST-safe pattern already used elsewhere in this file for
    constructing a datetime on an arbitrary future date (see
    ``compute_pre_cool_trigger_time()``). This re-derives the correct UTC offset
    per date from the timezone database, so a synthetic day that falls on the far
    side of a DST transition from "now" does not silently drift by an hour —
    unlike timedelta arithmetic on an already-localized datetime, which reuses
    the offset computed for a different date.

    ``hours``, when given, restricts synthesis to that subset of hours (e.g.
    ``range(11, 24)`` to fill only the remainder of a partially-real day at the
    48h-horizon seam — Issue #906 verification round, Fix 2). Defaults to all
    24 hours of ``day_date``.

    Returns list of {"datetime": ISO_str, "temperature": float} for the
    requested hours of ``day_date``.
    """
    cosine = _cosine_outdoor_curve(high, low)
    wanted_hours = set(hours) if hours is not None else None
    result = []
    for entry in cosine:
        h = entry["hour"]
        if wanted_hours is not None and h not in wanted_hours:
            continue
        hour_dt = dt_util.as_local(datetime.combine(day_date, time(hour=h)).replace(tzinfo=None))
        result.append(
            {
                "datetime": hour_dt.isoformat(),
                "temperature": entry["temp"],
            }
        )
    return result


# The raw calendar date of a daily forecast entry (#190, #1337); one definition, in forecast_source (Issue #1860).
_daily_entry_date = forecast_source.daily_entry_date


_DAILY_FORECAST_MIN_SPACING_HOURS: Final = 20


def _build_extended_hourly_forecast(
    hourly_forecast: list[dict] | None,
    daily_forecast: list[dict] | None,
    now: datetime,
    unit: str,
) -> list[dict]:
    """Extend a real hourly forecast with synthetic days derived from the daily forecast.

    Chart-only helper (Issue #906) — the weather integration's hourly forecast
    (met.no: 48h) is far shorter than its daily forecast (met.no: 6 days), which
    left the chart's Target Band/Predicted Indoor/Forecast Outdoor/activity bars
    stuck at ~2 days regardless of the selected chart range. This function builds
    a longer list for chart rendering only — callers must NOT assign the result
    back onto ``self.weather.hourly`` or the automation engine's copy;
    real HVAC control must never see low-confidence multi-day extrapolation.

    For each day covered by ``daily_forecast`` beyond the last local calendar
    date covered by ``hourly_forecast``, synthesizes 24 hourly entries via
    ``_synthesize_hourly_day()`` from that day's forecast high/low, tagged
    ``"synthetic": True`` (an additive key — existing parsers only read
    ``"datetime"``/``"temperature"`` so this is safe to add).

    Timezone handling (see Issue #190 — do not swap these two conventions):
    - ``hourly_forecast`` entries are genuine specific-moment timestamps, so
      their calendar date is found via ``dt_util.as_local(dt).date()``,
      matching ``_compute_day_hvac_modes()``'s existing convention.
    - ``daily_forecast`` entries are day-labels whose UTC-midnight timestamp
      encodes the provider's intended calendar day in the date component
      itself. Their date is read via the raw ``.date()`` on the parsed
      datetime — explicitly NOT ``dt_util.as_local()`` — exactly as
      ``WeatherLive`` already does. Converting via ``as_local()`` here
      would shift the date backward a day in negative-UTC-offset zones and
      silently reintroduce Issue #190.

    Fails safe (returns ``hourly_forecast`` unchanged) when ``daily_forecast``
    doesn't look day-spaced — e.g. the deprecated ``forecast`` attribute
    fallback, which isn't guaranteed to be day-spaced.

    Partial-day seam fill (Issue #906 verification round, Fix 2): met.no's 48h
    hourly window ends mid-day, not at a day boundary, so the LAST calendar day
    covered by real hourly data is usually only partially covered. When
    ``daily_forecast`` has a raw-date-matched entry for that same date, the
    hours strictly after the last real hourly timestamp are filled with
    synthetic entries too (tagged ``"synthetic": True``), closing the seam
    before full synthetic days begin. If no daily-forecast entry exists for
    that exact date, the boundary is left as-is — there's no high/low to
    extrapolate a partial fill from.

    Entries with an unparseable or missing ``datetime``/``time`` field (Issue
    #906 verification round, Fix 1) are dropped from the merge entirely rather
    than given a sentinel timestamp — a sentinel is not safely comparable
    against the aware datetimes produced elsewhere in this merge.

    Does not mutate either input list.
    """
    raw_real_entries = list(hourly_forecast) if hourly_forecast else []

    # Fix 1(a): drop real entries whose datetime can't be parsed, instead of
    # letting them reach the sort key with a sentinel value later. Mirrors
    # _parse_forecast_entries()'s existing skip-on-failure behavior.
    real_entries: list[dict] = []
    for entry in raw_real_entries:
        dt_str = entry.get("datetime") or entry.get("time")
        if not dt_str:
            continue
        try:
            datetime.fromisoformat(dt_str)
        except ValueError, TypeError:
            continue
        real_entries.append(entry)

    if not daily_forecast:
        return real_entries

    # Parse daily entries as (raw_datetime, entry) pairs — raw date, no as_local().
    daily_parsed: list[tuple[datetime, dict]] = []
    for entry in daily_forecast:
        dt_str = entry.get("datetime")
        if not dt_str:
            continue
        try:
            dt_obj = datetime.fromisoformat(dt_str)
        except ValueError, TypeError:
            continue
        daily_parsed.append((dt_obj, entry))

    if len(daily_parsed) < 2:
        _LOGGER.debug(
            "Daily forecast has too few entries (%d) to establish day-spacing — skipping chart extension",
            len(daily_parsed),
        )
        return real_entries

    daily_parsed.sort(key=lambda pair: pair[0])
    gaps_hours = [(b[0] - a[0]).total_seconds() / 3600.0 for a, b in zip(daily_parsed, daily_parsed[1:], strict=False)]
    median_gap = statistics.median(gaps_hours)
    if median_gap < _DAILY_FORECAST_MIN_SPACING_HOURS:
        _LOGGER.debug(
            "Daily forecast spacing too tight for day-shaped data (median gap %.1fh) — skipping chart extension",
            median_gap,
        )
        return real_entries

    # Last LOCAL calendar date (and instant) covered by real hourly data.
    last_real_local_date: date | None = None
    last_real_local_dt: datetime | None = None
    for dt_obj, _temp in _parse_forecast_entries(hourly_forecast):
        local_dt = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
        local_date = local_dt.date()
        if last_real_local_date is None or local_date > last_real_local_date:
            last_real_local_date = local_date
            last_real_local_dt = local_dt
        elif local_date == last_real_local_date and (last_real_local_dt is None or local_dt > last_real_local_dt):
            last_real_local_dt = local_dt

    if last_real_local_date is None:
        # No real hourly data at all — anchor to "now"'s local date so we extend
        # from today forward rather than synthesizing already-past daily-forecast days.
        now_local = dt_util.as_local(now) if now.tzinfo else now
        last_real_local_date = now_local.date() - timedelta(days=1)

    def _daily_high_low(entry: dict) -> tuple[float, float] | None:
        high_raw = entry.get("temperature", entry.get("tempHigh"))
        low_raw = entry.get("templow", entry.get("tempLow"))
        if high_raw is None or low_raw is None:
            return None
        return to_fahrenheit(high_raw, unit), to_fahrenheit(low_raw, unit)

    synthetic_entries: list[dict] = []
    synthetic_days = 0

    # Fix 2: partial-day fill for the boundary day itself, if the daily
    # forecast has a raw-date match for it — closes the real ~14h hole that
    # would otherwise sit between the last real hourly entry and the first
    # full synthetic day.
    if last_real_local_dt is not None:
        for dt_obj, entry in daily_parsed:
            if dt_obj.date() != last_real_local_date:
                continue
            hl = _daily_high_low(entry)
            if hl is None:
                _LOGGER.debug(
                    "_build_extended_hourly_forecast: skipping partial-day fill for %s — missing high/low",
                    last_real_local_date,
                )
                break
            remaining_hours = range(last_real_local_dt.hour + 1, 24)
            if remaining_hours:
                high_f, low_f = hl
                partial_entries = _synthesize_hourly_day(high_f, low_f, last_real_local_date, hours=remaining_hours)
                for day_entry in partial_entries:
                    day_entry["synthetic"] = True
                synthetic_entries.extend(partial_entries)
            break

    for dt_obj, entry in daily_parsed:
        # Raw date — API date intent, no tz conversion (Issue #190 convention).
        entry_date = dt_obj.date()
        if last_real_local_date is not None and entry_date <= last_real_local_date:
            continue

        hl = _daily_high_low(entry)
        if hl is None:
            _LOGGER.debug(
                "_build_extended_hourly_forecast: skipping %s — missing high/low",
                entry_date,
            )
            continue

        high_f, low_f = hl
        day_entries = _synthesize_hourly_day(high_f, low_f, entry_date)
        for day_entry in day_entries:
            day_entry["synthetic"] = True
        synthetic_entries.extend(day_entries)
        synthetic_days += 1

    if not synthetic_entries:
        return real_entries

    combined = real_entries + synthetic_entries

    def _sort_key(entry: dict) -> datetime:
        # Fix 1(b): normalize every remaining entry's sort key to a mutually
        # comparable AWARE local datetime — real entries may be naive or aware
        # depending on the weather integration, synthetic entries are always
        # aware (via dt_util.as_local() in _synthesize_hourly_day()). Mixing
        # naive and aware datetimes in a sort key raises TypeError; both
        # naive and aware inputs are normalized via dt_util.as_local() here
        # (HA's own convention: a naive datetime is treated as already being
        # in local time), which is idempotent for already-aware input. This
        # only affects the transient sort key, not the stored "datetime"
        # string values in the returned entries.
        dt_str: Any = entry.get("datetime") or entry.get("time")
        dt_obj = datetime.fromisoformat(dt_str)
        return dt_util.as_local(dt_obj)

    combined.sort(key=_sort_key)

    _LOGGER.info(
        "Chart forecast extended: %d real hourly entries + %d synthetic entries from daily forecast "
        "(hourly horizon: %s)",
        len(real_entries),
        len(synthetic_entries),
        last_real_local_date.isoformat() if last_real_local_date else "none",
    )

    return combined


def _build_future_forecast_outdoor(
    hourly_forecast: list[dict] | None,
    classification: Any | None = None,
) -> list[dict]:
    """Extract future hourly outdoor temps from the weather forecast.

    Returns all entries at or after now as {"ts": ISO_string, "temp": float}.
    Covers all available forecast days (2-10+), not just today.
    Unlike _build_outdoor_curve, values are NOT normalised to daily high/low —
    the raw forecast temperatures are used directly.

    If hourly_forecast is empty or yields no future entries and classification
    is provided, falls back to a cosine curve using today's high/low so the
    chart future region is never blank on daily-only weather integrations.
    """
    now = dt_util.now()
    result: list[dict[str, Any]] = []
    for dt_obj, temp in _parse_forecast_entries(hourly_forecast):
        local_dt = dt_util.as_local(dt_obj) if dt_obj.tzinfo else dt_obj
        if local_dt < now:
            continue
        result.append({"ts": local_dt.isoformat(), "temp": round(temp, 1)})
    if not result and classification is not None:
        # Hourly forecast unavailable — build cosine curve for display
        cosine = _cosine_outdoor_curve(classification.today_high, classification.today_low)
        for entry in cosine:
            h = entry["hour"]
            future_dt = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=h)
            if future_dt < now:
                future_dt += timedelta(days=1)
            result.append({"ts": future_dt.isoformat(), "temp": round(float(entry["temp"]), 1)})
    result.sort(key=lambda x: x["ts"])
    return result


def _band_entry_at(schedule: list[dict], now: datetime) -> dict:
    """The band-schedule entry in force at ``now``: the latest ``ts`` at or before ``now``, else the first entry.

    Shared by ``_target_band_lower_upper_now()`` (chart_log ``lower``/``upper``) and
    ``ChartLive._hold_now()`` (``hold_lower``/``hold_upper``, Issue #1406) so both read the same bucket.
    ``schedule`` must be non-empty.
    """
    best: tuple[datetime, dict] | None = None
    for entry in schedule:
        ts_str = entry.get("ts")
        if not ts_str:
            continue
        try:
            ts_dt = datetime.fromisoformat(ts_str)
            ts_dt = dt_util.as_local(ts_dt) if ts_dt.tzinfo else ts_dt
        except ValueError, TypeError:
            continue
        if ts_dt <= now and (best is None or ts_dt > best[0]):
            best = (ts_dt, entry)
    return best[1] if best is not None else schedule[0]


def _parse_time(time_str: str) -> time:
    """Parse a time string like '06:30' into a time object."""
    try:
        parts = time_str.split(":")
        if len(parts) < 2:
            raise ValueError(f"Expected HH:MM format, got {time_str!r}")
        return time(int(parts[0]), int(parts[1]))
    except ValueError, IndexError, AttributeError:
        _LOGGER.warning(
            "Could not parse time %r — defaulting to 06:00",
            time_str,
        )
        return time(6, 0)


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
    from .claude_api import ClaudeAPIClient as _ClaudeAPIClient

    store = _shared_ai_store(coord)
    client = store.get("client") if store is not None else None
    if client is None:
        client = _ClaudeAPIClient(ai_client_config)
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
    coord.claude_client = client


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
