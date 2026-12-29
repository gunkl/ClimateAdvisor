"""Constants for Climate Advisor."""

import re
from typing import Any
from urllib.parse import quote

DOMAIN = "climate_advisor"

# Integration version — MUST match manifest.json "version" field.
# A test in tests/test_version_sync.py enforces this.
VERSION = "1.1.19"

GITHUB_REPO = "gunkl/ClimateAdvisor"
GITHUB_REPO_URL = "https://github.com/gunkl/ClimateAdvisor"
# Issue #2055: the one place with the drawing rule and the examples (settings pages and the schedule notice link it).
AWAKE_SCHEDULE_DOCS_URL = (
    f"{GITHUB_REPO_URL}/blob/main/docs/configuration-options.md#different-times-per-day-with-a-schedule-issue-2008"
)
GITHUB_API_BASE = "https://api.github.com"
GITHUB_CONTEXT_TIMEOUT = 5.0  # seconds — skip if API is slow
GITHUB_ISSUES_LIMIT = 15  # max issues to include in context

# The configured "owner/name" repository for issue submission: one owner and one name of GitHub's own characters,
# nothing that could change the API path (no "/", "?", "#", "%" or a ".." segment).
_GITHUB_REPO_RE = re.compile(
    r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+"
)  # used with fullmatch: "$" would admit a trailing newline


def github_repo_valid(repo: object) -> bool:
    """Whether ``repo`` is a safe ``owner/name`` GitHub repository (the one rule of the form and of the API view)."""
    return (
        isinstance(repo, str)
        and bool(_GITHUB_REPO_RE.fullmatch(repo))
        and ".." not in repo
        and not repo.endswith("/.")  # "." as the name is a path segment, not a repository
    )


def github_repo_api_path(repo: str) -> str:
    """``repos/<owner>/<name>`` for a repository that passed ``github_repo_valid``, each segment quoted."""
    owner, name = repo.split("/", 1)
    return f"repos/{quote(owner, safe='')}/{quote(name, safe='')}"


CONF_GITHUB_TOKEN = "github_token"
CONF_GITHUB_REPO = "github_repo"
# Issue #1062: config keys whose values must never appear in diagnostics output (download
# or dump_diagnostics log). Not CONFIG_METADATA "sensitive" flags: that dict also drives the
# Settings tab and the suggestion-accept write allowlist, which a secret must not join.
# "ai_api_key" is the removed built-in Claude key (Issue #1650). The v22 migration and the scrub at every start delete
# it, but it stays here permanently as defence in depth (do not remove it): a key that somehow reappears in a stored
# entry (a restored backup, a downgrade) must never reach a diagnostics file.
REDACTED_CONFIG_KEYS = frozenset({"notify_service", CONF_GITHUB_TOKEN, "ai_api_key"})
API_SUBMIT_GITHUB_ISSUE = "/api/climate_advisor/submit_github_issue"

# Default setpoints (°F) — reformatted to match a real, tuned installation's own
# configured values (architecture-reset session, user-requested) rather than
# arbitrary round numbers. Does NOT affect the version 14->15 migration in
# __init__.py, which intentionally preserves the OLD historical defaults
# (70/75/60/80) as its own literal fallbacks for backfilling PRE-EXISTING
# installs that upgrade through that specific version transition — that is
# backward-compatibility logic, not a "new install" default, and must not change.
DEFAULT_COMFORT_HEAT = 68
DEFAULT_COMFORT_COOL = 74
DEFAULT_SETBACK_HEAT = 63
DEFAULT_SETBACK_COOL = 79

# Day type classifications
DAY_TYPE_HOT = "hot"
DAY_TYPE_WARM = "warm"
DAY_TYPE_MILD = "mild"
DAY_TYPE_COOL = "cool"
DAY_TYPE_COLD = "cold"

# Day type thresholds (°F) — used as defaults when user has not customised them.
THRESHOLD_HOT = 85
THRESHOLD_WARM = 75
THRESHOLD_MILD = 60
THRESHOLD_COOL = 45
CLASSIFICATION_HYSTERESIS_F = 2  # °F dead zone to prevent threshold bouncing

# Configurable day-type threshold keys and defaults.
# These mirror the THRESHOLD_* constants above; existing installs receive the
# same values via the v15→v16 migration default, so behaviour is unchanged.
CONF_THRESHOLD_HOT = "threshold_hot"
CONF_THRESHOLD_WARM = "threshold_warm"
CONF_THRESHOLD_MILD = "threshold_mild"
CONF_THRESHOLD_COOL = "threshold_cool"
DEFAULT_THRESHOLD_HOT = THRESHOLD_HOT
DEFAULT_THRESHOLD_WARM = THRESHOLD_WARM
DEFAULT_THRESHOLD_MILD = THRESHOLD_MILD
DEFAULT_THRESHOLD_COOL = THRESHOLD_COOL

# Trend thresholds (°F difference to trigger predictive behavior)
TREND_THRESHOLD_SIGNIFICANT = 10
TREND_THRESHOLD_MODERATE = 5

# Minimum today_high drift (°F) from what was baked into the last-generated
# briefing text to trigger a mid-day regeneration, even when day_type category
# hasn't changed. Without this, a report could show a stale forecast high for
# hours after the live classification had already moved on within the same
# category — the regen gate previously fired only on a category change.
BRIEFING_TODAY_HIGH_DRIFT_THRESHOLD_F = 3.0

# Minimum nat_vent_cutoff drift (minutes) from what was baked into the last-generated
# briefing text to trigger a mid-day regeneration — mirrors
# BRIEFING_TODAY_HIGH_DRIFT_THRESHOLD_F's role but for the WARM/MILD-day window-close
# time and its reason (Issue #847). A comfort_floor cutoff computed early in the day
# (e.g. 8 AM) can resolve to an outdoor_rise cutoff hours later (e.g. 11 AM) as the
# live forecast/ODE curves update — without this trigger the frozen briefing text
# never catches up, producing the exact contradiction (briefing says one time/reason,
# the live "Next Automation" card says another) this issue reported. Minutes, not
# degrees: the underlying curves (_build_predicted_indoor_future() /
# _build_future_forecast_outdoor()) resolve at roughly hourly steps, so a single
# forecast refresh can legitimately shift the crossing time by up to ~60 minutes
# without anything being wrong. 45 minutes catches a real single-step drift (the
# reported bug moved 3 hours) while staying comfortably above hourly forecast jitter,
# the same "flat threshold, no new hysteresis" approach the today_high check already
# uses — see docs/08-COMPUTATION-REFERENCE.md.
BRIEFING_NAT_VENT_CUTOFF_DRIFT_THRESHOLD_MINUTES = 45.0

# Timing
DOOR_WINDOW_PAUSE_SECONDS = 180  # deprecated — use CONF_SENSOR_DEBOUNCE instead

# Door/window sensor configuration
CONF_SENSOR_POLARITY_INVERTED = "sensor_polarity_inverted"

# Temperature unit preference (stored as canonical fahrenheit internally)
CONF_TEMP_UNIT = "temp_unit"
DEFAULT_TEMP_UNIT = "fahrenheit"

# Thermal learning feature toggles (Issue #61)
CONF_WEATHER_BIAS = "weather_bias_enabled"

# TOU pre-conditioning fallback lead time (Issue #797) — used by resolve_tou_phase()
# when the thermal model hasn't learned k_active_heat/k_active_cool yet. Bounds stay
# the module's own _TOU_LEAD_MIN_FLOOR/_TOU_LEAD_MIN_CEIL (30-240 min); this is only
# the default/fallback value within that range.
CONF_DEFAULT_TOU_LEAD_MINUTES = "default_tou_lead_minutes"

# #1230 R5c (DP-10): optional energy inputs for the daily cost estimate. No defaults, no migration:
# unset means "unknown", and estimated_cost then stays None.
CONF_ENERGY_RATE = "energy_rate"  # currency per kWh
CONF_HEAT_POWER_KW = "heat_power_kw"  # electrical draw while heating runs
CONF_COOL_POWER_KW = "cool_power_kw"  # electrical draw while cooling runs

# Debounce and grace period config keys
CONF_SENSOR_DEBOUNCE = "sensor_debounce_seconds"
CONF_MANUAL_GRACE_PERIOD = "manual_grace_seconds"
CONF_MANUAL_GRACE_NOTIFY = "manual_grace_notify"
CONF_AUTOMATION_GRACE_PERIOD = "automation_grace_seconds"
CONF_AUTOMATION_GRACE_NOTIFY = "automation_grace_notify"
CONF_WELCOME_HOME_DEBOUNCE = "welcome_home_debounce_seconds"
CONF_OVERRIDE_CONFIRM_PERIOD = "override_confirm_seconds"
CONF_EMAIL_NOTIFY = "email_notify"  # DEPRECATED — replaced by per-event toggles in v8

# Per-event push notification toggles (Issue #50)
CONF_PUSH_BRIEFING = "push_briefing"
CONF_PUSH_DOOR_WINDOW_PAUSE = "push_door_window_pause"
CONF_PUSH_OCCUPANCY_HOME = "push_occupancy_home"
CONF_PUSH_ENTITY_HEALTH = "push_entity_health"  # Issue #805

# Per-event email notification toggles (Issue #50)
CONF_EMAIL_BRIEFING = "email_briefing"
CONF_EMAIL_DOOR_WINDOW_PAUSE = "email_door_window_pause"
CONF_EMAIL_GRACE_EXPIRED = "email_grace_expired"
CONF_EMAIL_GRACE_REPAUSE = "email_grace_repause"
CONF_EMAIL_OCCUPANCY_HOME = "email_occupancy_home"
CONF_EMAIL_ENTITY_HEALTH = "email_entity_health"  # Issue #805

# Issue #1881: switches for the notice types that had none (all default on, so a missing key = on; no migration).
CONF_PUSH_FIREPLACE = "push_fireplace"
CONF_EMAIL_FIREPLACE = "email_fireplace"
CONF_PUSH_FIREPLACE_HEAT = "push_fireplace_heat"  # Issue #1897: only the "getting hot" notices
CONF_EMAIL_FIREPLACE_HEAT = "email_fireplace_heat"
CONF_PUSH_HVAC_OUTPUT_STALL = "push_hvac_output_stall"  # push only: the stall alert is never emailed
CONF_PUSH_OVERRIDE_SELF_RESOLVED = "push_override_self_resolved"
CONF_EMAIL_OVERRIDE_SELF_RESOLVED = "email_override_self_resolved"
CONF_PUSH_INDOOR_BLIND_FAN = "push_indoor_blind_fan"
CONF_EMAIL_INDOOR_BLIND_FAN = "email_indoor_blind_fan"
CONF_PUSH_GRACE_EXPIRED = "push_grace_expired"
CONF_PUSH_GRACE_REPAUSE = "push_grace_repause"

# Issue #1881: every ``notification_type`` the code sends, with its (push, email) Settings switch keys. ``None`` = that
# channel is never used for the type, so it has no switch. ``AutomationEngine._notify`` reads ``push_<type>`` /
# ``email_<type>`` (missing = on). Types in NOTIFICATION_ALWAYS_ON have no switch on purpose: safety notices are always
# sent. tests/test_notification_switches_1881.py fails when code sends a type listed in neither.
NOTIFICATION_SWITCHES: dict[str, tuple[str | None, str | None]] = {
    "briefing": (CONF_PUSH_BRIEFING, CONF_EMAIL_BRIEFING),
    "door_window_pause": (CONF_PUSH_DOOR_WINDOW_PAUSE, CONF_EMAIL_DOOR_WINDOW_PAUSE),
    "grace_expired": (CONF_PUSH_GRACE_EXPIRED, CONF_EMAIL_GRACE_EXPIRED),
    "grace_repause": (CONF_PUSH_GRACE_REPAUSE, CONF_EMAIL_GRACE_REPAUSE),
    "occupancy_home": (CONF_PUSH_OCCUPANCY_HOME, CONF_EMAIL_OCCUPANCY_HOME),
    "entity_health": (CONF_PUSH_ENTITY_HEALTH, CONF_EMAIL_ENTITY_HEALTH),
    "fireplace": (CONF_PUSH_FIREPLACE, CONF_EMAIL_FIREPLACE),  # every fireplace notice (owner)
    "fireplace_heat": (CONF_PUSH_FIREPLACE_HEAT, CONF_EMAIL_FIREPLACE_HEAT),  # Issue #1897 (owner)
    "hvac_output_stall": (CONF_PUSH_HVAC_OUTPUT_STALL, None),
    "override_self_resolved": (CONF_PUSH_OVERRIDE_SELF_RESOLVED, CONF_EMAIL_OVERRIDE_SELF_RESOLVED),
    "indoor_blind_fan": (CONF_PUSH_INDOOR_BLIND_FAN, CONF_EMAIL_INDOOR_BLIND_FAN),
}
NOTIFICATION_ALWAYS_ON: frozenset[str] = frozenset({"invariant_violation"})
# Issue #1897: a type that is part of a wider one is sent only while both switches are on, so a home that had turned the
# wider one off before the narrower switch existed stays quiet.
NOTIFICATION_PARENTS: dict[str, str] = {"fireplace_heat": "fireplace"}

# Issue #817 Part 3: on a multi-zone install, only one zone should send the scheduled daily
# briefing push/email — otherwise the same person gets one copy per zone. Gates only the
# automatic/scheduled briefing_time trigger (push_briefing/email_briefing above still control
# whether that one notifying zone sends push vs. email vs. both); manual "Send Briefing" from
# the dashboard's Actions always sends regardless of this flag (deliberate manual test action).
CONF_BRIEFING_NOTIFICATIONS_ENABLED = "briefing_notifications_enabled"

# Startup coalescing window: suppress override detection for this many seconds after restart
STARTUP_COALESCE_SECONDS: int = 300  # 5 minutes (Issue #321)

# Debounce and grace period defaults (seconds)
# Owner rule 3 ("HVAC stays off while a window is open") applies only after this debounce: a door/window open for
# less than this never pauses HVAC, by design, so brief openings don't thrash it (Issue #1197).
DEFAULT_SENSOR_DEBOUNCE_SECONDS = 600  # 10 minutes (Issue #504 — was 5 min)
DEFAULT_MANUAL_GRACE_SECONDS = 1800  # 30 minutes
DEFAULT_AUTOMATION_GRACE_SECONDS = 300  # 5 minutes
DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS = 3600  # 60 minutes
DEFAULT_OVERRIDE_CONFIRM_SECONDS = 600  # 10 minutes
OCCUPANCY_SETBACK_MINUTES = 15  # the default of ``away_delay_minutes`` (Issue #1985)
# Issue #1739: a change to the home/vacation/guest toggle must hold this long before it moves the occupancy mode.
# Toggles shared with HomeKit glitch (a brief flip, a drop to unavailable); acting on those sent a "Welcome home!"
# during vacation. Not a user setting: a real arrival or departure simply takes effect this much later.
OCCUPANCY_TOGGLE_CONFIRM_SECONDS = 60
MAX_CONTINUOUS_RUNTIME_HOURS = 3

# Issue #444: _apply_comfort_band() has no source-of-truth "did the band actually
# change" check, so overlapping triggers (startup coalesce + its own follow-on
# Issue #444's original COMFORT_BAND_EVENT_DEDUP_SECONDS (10-minute time-windowed dedup)
# was replaced by Issue #591's shared, permanent (content-keyed) AutomationEngine.
# _recent_duplicate() helper — see automation.py._apply_comfort_band(). A real 11-minute
# production gap slipped past the old fixed window (Issue #591/#590 Finding D/Delta 1).

# Issue #530: an RF-remote-timer-linked manual grace period's software-tracked expiry and
# the timer's own hardware-side completion are the same physical event, but don't land at
# the exact same instant — confirmed live at an 11-second gap, with follow-on RF chatter
# settling within 60 seconds. This window (generous vs. that observed gap) marks how long
# after such a grace expires a fan-off report is still treated as the tail of that SAME
# timer boundary, not a fresh, independent event requiring its own new grace period.
TIMER_BOUNDARY_SETTLE_SECONDS = 120  # 2 minutes

# Economizer (window cooling) threshold
ECONOMIZER_TEMP_DELTA = 3  # °F — activate when outdoor temp within this delta of comfort_cool

# Issue #1211: "would outside air help?" (temperature.outdoor_air_helps). A day's windows stay
# recommended until the range slips this far past the threshold, so a forecast sitting on the
# comfort floor does not flip the recommendation every 30-minute cycle.
WINDOWS_RECOMMENDED_HYSTERESIS_F = 1.5
# A mild forecast high this close below the comfort floor is a "near miss": the briefing says
# outside air may help later in the afternoon instead of going silent (the forecast ran 5-10 F low
# on every recorded flip day).
WINDOWS_NEAR_MISS_F = 5.0

# Economizer time boundaries for hot-day window cooling
ECONOMIZER_MORNING_START_HOUR = 6  # 6:00 AM
ECONOMIZER_MORNING_END_HOUR = 9  # 9:00 AM
ECONOMIZER_EVENING_START_HOUR = 17  # 5:00 PM
ECONOMIZER_EVENING_END_HOUR = 24  # midnight (end of day)

# Warm-day window timing — open early morning, close before outdoor temps climb
WARM_WINDOW_OPEN_HOUR = 6  # 6:00 AM
WARM_WINDOW_CLOSE_HOUR = 10  # 10:00 AM

# MILD-day window timing — open mid-morning, close late afternoon (Issue #147)
MILD_WINDOW_OPEN_HOUR = 10  # 10:00 AM fallback (was hardcoded in classifier.py)
MILD_WINDOW_CLOSE_HOUR = 17  # 5:00 PM fallback

# Entity states meaning "the integration/device is not reporting" (Issue #1049).
# A transition OUT of one of these is the device reconnecting, never an occupant action.
UNAVAILABLE_STATES = frozenset({"unavailable", "unknown"})


def is_unavailable_state(value: str | None) -> bool:
    """Return True when ``value`` is an HA "not reporting" state (False for None)."""
    return value is not None and value in UNAVAILABLE_STATES


def is_availability_recovery(old_state: Any) -> bool:
    """Return True when ``old_state`` (an HA State or None) was unavailable/unknown.

    A thermostat waking from ``unavailable`` often reports Off or stale attributes;
    that is a reconnect, not an occupant override (Issue #1049).
    """
    return old_state is not None and is_unavailable_state(getattr(old_state, "state", None))


# Issue #1048 change 9 -- "house off-target with no equipment running" stall alert.
# Outside the active comfort band by more than this margin ...
COMFORT_STALL_MARGIN_F = 1.0
# ... continuously for this long, with no heating/cooling equipment run in the needed direction ...
COMFORT_STALL_SUSTAIN_SECONDS = 3 * 3600
# ... raises one owner alert, repeated no more often than this while it persists.
COMFORT_STALL_REMINDER_SECONDS = 12 * 3600

# Issue #1121: the Status card's "Thermostat commands are failing" entry waits until the
# failure episode is at least this old, so one brief (e.g. cloud) error that the next
# command fixes never raises a red banner. The ERROR log and the once-per-episode
# hvac_command_failed incident are not held.
HVAC_CMD_FAIL_BANNER_MIN_AGE_MIN = 5


# Occupancy toggle configuration
CONF_HOME_TOGGLE = "home_toggle_entity"
CONF_HOME_TOGGLE_INVERT = "home_toggle_invert"
CONF_VACATION_TOGGLE = "vacation_toggle_entity"
CONF_VACATION_TOGGLE_INVERT = "vacation_toggle_invert"
CONF_GUEST_TOGGLE = "guest_toggle_entity"
CONF_GUEST_TOGGLE_INVERT = "guest_toggle_invert"
# The occupancy toggles a zone can configure (home / vacation / guest): the listeners and the chart capability block.
OCCUPANCY_TOGGLE_KEYS: tuple[str, ...] = (CONF_HOME_TOGGLE, CONF_VACATION_TOGGLE, CONF_GUEST_TOGGLE)
# Issue #1986: a room zone's link to its main zone (``linked_zones``). An ordinary zone has none of these keys.
CONF_LINKED_MAIN_ZONE = "linked_main_zone"  # the main zone's config entry id
CONF_LINKED_FOLLOW_OCCUPANCY = "linked_follow_occupancy"  # default on: use the main zone's home / away / vacation
CONF_LINKED_FOLLOW_HIGH_COST = "linked_follow_high_cost"  # default on: use the main zone's TOU schedules
CONF_LINKED_HEATING_ORDER = "linked_heating_order"  # who heats first: linked_group.ORDERS (default together)
CONF_LINKED_COOLING_ORDER = "linked_cooling_order"  # who cools first, the same options
CONF_LINKED_TURNS_WHEN_HOME = "linked_turns_when_home"  # default off: separate tests only while nobody is home
# On the main zone: which system heats the house, linked_group.HOUSE_OPTIONS (default each_zone).
CONF_LINKED_HOUSE_HEATING = "linked_house_heating"

# Occupancy mode values
OCCUPANCY_HOME = "home"
OCCUPANCY_AWAY = "away"
OCCUPANCY_VACATION = "vacation"
OCCUPANCY_GUEST = "guest"

# Vacation deeper setback (degrees beyond normal setback). Used only when the optional vacation
# setpoints below are not set (Issue #1347); see setpoint_combinations.vacation_edges().
VACATION_SETBACK_EXTRA = 3
# Optional separate vacation setpoints (Issue #1347, options flow only, stored in °F). Absent or None
# means "away setpoint -/+ VACATION_SETBACK_EXTRA", exactly the pre-#1347 behaviour.
CONF_VACATION_HEAT = "vacation_heat"
CONF_VACATION_COOL = "vacation_cool"
# Issue #1983: the optional lowest and highest safe temperatures (options flow only, stored in °F, absolute). Absent or
# None = not set: nothing is clamped, and the Vacation temperatures in force stand in where a safety limit is needed
# (owner decision 2026-12-22); see setpoint_combinations.safety_limits(), the one resolver.
CONF_SAFETY_HEAT = "safety_heat"
CONF_SAFETY_COOL = "safety_cool"

# Issue #1699: zone capability policies (options flow only, all off by default). The two lockouts are optional
# OUTDOOR temperatures stored in °F like the other temperature options (absent or None = no lockout); the release
# hysteresis is zone_capability.LOCKOUT_RELEASE_HYSTERESIS_F (2 °C). ``hvac_season`` narrows the zone to one side.
CONF_COOL_LOCKOUT_OUTDOOR_TEMP = "cool_lockout_outdoor_temp"
CONF_HEAT_LOCKOUT_OUTDOOR_TEMP = "heat_lockout_outdoor_temp"
CONF_HVAC_SEASON = "hvac_season"
HVAC_SEASON_AUTO = "auto"
HVAC_SEASON_HEAT_ONLY = "heat_only"
HVAC_SEASON_COOL_ONLY = "cool_only"
HVAC_SEASON_OPTIONS = (HVAC_SEASON_AUTO, HVAC_SEASON_HEAT_ONLY, HVAC_SEASON_COOL_ONLY)
DEFAULT_HVAC_SEASON = HVAC_SEASON_AUTO

# Issue #1775 (phases 1-2): the heating system the user CHOOSES (never detected or suggested). Radiators and underfloor
# make Climate Advisor learn the radiator / underfloor model in the background, in shadow. Read with
# ``config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM)``: an entry from before the option behaves as forced air.
CONF_HEATING_SYSTEM = "heating_system"
HEATING_SYSTEM_FORCED_AIR = "forced_air"
HEATING_SYSTEM_RADIATORS = "radiators"
HEATING_SYSTEM_UNDERFLOOR = "underfloor"
# Issue #2009: one heater without ducts (gas wall heater, pellet stove with a thermostat, electric heater). It warms its
# own room first; learns the radiator / underfloor model like radiators do (its warmth also builds up and fades), but
# has no valve or register to advise on.
HEATING_SYSTEM_ROOM_HEATER = "room_heater"
HEATING_SYSTEM_OPTIONS = (
    HEATING_SYSTEM_FORCED_AIR,
    HEATING_SYSTEM_RADIATORS,
    HEATING_SYSTEM_UNDERFLOOR,
    HEATING_SYSTEM_ROOM_HEATER,
)
DEFAULT_HEATING_SYSTEM = HEATING_SYSTEM_FORCED_AIR
EMITTER_HEATING_SYSTEMS = (HEATING_SYSTEM_RADIATORS, HEATING_SYSTEM_UNDERFLOOR, HEATING_SYSTEM_ROOM_HEATER)
# The heating with a valve per room: the Rooms advice says "valve" (a register otherwise; neither for a room heater).
VALVE_HEATING_SYSTEMS = (HEATING_SYSTEM_RADIATORS, HEATING_SYSTEM_UNDERFLOOR)
# Issue #1987 (alpha): an optional entity giving the main thermostat's real heating output, 0-100, for a boiler or heat
# pump that modulates. Read only; the nightly fits count heating time by it (``heating_output.py``).
CONF_HEATING_OUTPUT_ENTITY = "heating_output_entity"
# Issue #1956: Radiant overshoot control (alpha), per zone, off by default. On a radiators / underfloor zone it lets
# the stored heat finish a run (the overshoot limiter) and starts the bedtime setback a share of the coast early on
# any engine (``emitter_limiter.py``). Read with ``config.get(CONF_EMITTER_OVERSHOOT_CONTROL, DEFAULT_...)``.
CONF_EMITTER_OVERSHOOT_CONTROL = "emitter_overshoot_control"
DEFAULT_EMITTER_OVERSHOOT_CONTROL = False

# Issue #1545: an optional fireplace / wood stove per zone, driven by the user's "fireplace on" signal (a switch, an
# input_boolean or a binary_sensor; plug power or a temperature rule is the user's own template binary_sensor), an
# optional fireplace-room temperature sensor (blower circulation, heat notices, the learning tail) and "turn the
# fireplace off when everyone leaves" (a switch or input_boolean only). Options only; read with ``config.get``.
CONF_FIREPLACE_ENTITY = "fireplace_entity"
CONF_FIREPLACE_ROOM_SENSOR = "fireplace_room_sensor"
CONF_FIREPLACE_OFF_WHEN_AWAY = "fireplace_off_when_away"
DEFAULT_FIREPLACE_OFF_WHEN_AWAY = True
# Issue #1882: whether Climate Advisor runs the furnace blower to spread the fire's heat (it needs the fireplace-room
# sensor and forced air). Off: never started for the fire; every other fireplace rule stays (the whole-house fan stays
# off, the hold, the fan lockout, the heat notices, the learning mask). Default on (the behaviour before the option);
# applies live (``LIVE_SETTING_KEYS``). Read with ``config.get(KEY, DEFAULT)``.
CONF_FIREPLACE_BLOWER_CIRCULATION = "fireplace_blower_circulation"
DEFAULT_FIREPLACE_BLOWER_CIRCULATION = True
# Issue #1892: whether heating is held at the Away temperature while the fire burns and someone is home (the #1545
# hold). Default OFF (owner decision 2026-12-11, existing zones included): off, heating follows the normal comfort range
# during a fire; cooling still waits (the ceiling stays widened) and every other fireplace rule stays (the whole-house
# fan off, the fan lockout, the blower option, the heat notices, the learning mask, the turn-offs). Applies live
# (``LIVE_SETTING_KEYS``). Read with ``config.get(KEY, DEFAULT) is True``.
CONF_FIREPLACE_HEAT_HOLD = "fireplace_heat_hold"
DEFAULT_FIREPLACE_HEAT_HOLD = False

# Issue #1587 (Release 5, step 1): zone settings for rooms with their own targets and blower balancing. Stored now,
# read by later steps (step 1 changes no behaviour). Options only; read with ``config.get(KEY, DEFAULT)`` (the readers
# are in ``room_targets.py``). Names approved by the owner 2026-12-15 (one-way).
# How far past its own target band a room that is not in use may drift before it counts (a degF difference).
CONF_ROOM_IDLE_MARGIN_F = "room_idle_margin_f"
DEFAULT_ROOM_IDLE_MARGIN_F = 2.0
# Blower balancing learning: learn whether a fan-only blower run evens out the rooms (trials and the published signal).
CONF_BLOWER_BALANCE_LEARNING = "blower_balance_learning"
DEFAULT_BLOWER_BALANCE_LEARNING = True
# Blower balancing runs: Climate Advisor runs the blower itself where its learning says it helps.
CONF_BLOWER_BALANCE_RUNS = "blower_balance_runs"
DEFAULT_BLOWER_BALANCE_RUNS = True
# The rooms' spread (priority-weighted distance from their own targets) at which a balancing run starts (a degF
# difference).
CONF_BLOWER_BALANCE_START_SPREAD_F = "blower_balance_start_spread_f"
DEFAULT_BLOWER_BALANCE_START_SPREAD_F = 2.0
# Blower trials while people are home (off: trials only while the home is away or on vacation).
CONF_BLOWER_TRIALS_WHEN_HOME = "blower_trials_when_home"
DEFAULT_BLOWER_TRIALS_WHEN_HOME = False

# Issue #1546 (part 1): an optional second thermostat per zone and the heat source selector. The zone's
# ``heating_system`` stays the MAIN source's heating system (no stored data moves). All three keys are additive and read
# with ``config.get(KEY, DEFAULT)``: an entry from before them is a one-thermostat zone and behaves exactly as before.
CONF_SECOND_CLIMATE_ENTITY = "second_climate_entity"
CONF_SECOND_HEATING_SYSTEM = "second_heating_system"
CONF_HEAT_SOURCE = "heat_source"  # the selector (Main / Second / Both), stored in the entry like wake_time (#890)
# Issue #1983: how long the thermostat in use must stay unresponsive before the other one may take over (the strict
# wait, also after a restart). Options only, shown with a second thermostat; stored in seconds, shown in minutes.
# The default equals ``source_router.SOURCE_FAILOVER_CONFIRM_S`` (the pre-#1983 fixed confirmation).
CONF_BACKUP_TAKEOVER_DELAY = "backup_takeover_delay_seconds"
DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS = 120
MIN_BACKUP_TAKEOVER_DELAY_SECONDS = 60
MAX_BACKUP_TAKEOVER_DELAY_SECONDS = 3600
# Issue #1983: once the backup has taken over, how long the thermostat that dropped out must respond without a break
# before it gets its job back (0: at once). Options only, shown with a second thermostat; stored in seconds.
CONF_SWITCH_BACK_DELAY = "switch_back_delay_seconds"
DEFAULT_SWITCH_BACK_DELAY_SECONDS = 600
MAX_SWITCH_BACK_DELAY_SECONDS = 3600
# Issue #1983: what happens once the wait is over (``source_router.BACKUP_TAKEOVER_OPTIONS``: Right away, Only if too
# cold or hot, Never, just notify) and, for Only if too cold or hot, how far past the heating / cooling temperature in
# force the room may go (a °F difference, shown in the zone's unit). Options only, shown with a second thermostat.
CONF_BACKUP_TAKEOVER = "backup_takeover"
DEFAULT_BACKUP_TAKEOVER = "immediate"  # source_router.DEFAULT_BACKUP_TAKEOVER
CONF_BACKUP_TAKEOVER_MARGIN_F = "backup_takeover_margin_f"
DEFAULT_BACKUP_TAKEOVER_MARGIN_F = 4.0
# Issue #1985: what each thermostat does while nobody is home ("When away"; ``safety_hold.AWAY_STRATEGY_OPTIONS``:
# Away temperatures / Off / Off, restarts past a safe temperature / Completely off). Options only (Configure ->
# Occupancy); the second one is shown once an extra thermostat is saved and removed with it. Default: Away temperatures.
CONF_AWAY_STRATEGY_MAIN = "away_strategy_main"
CONF_AWAY_STRATEGY_SECOND = "away_strategy_second"
DEFAULT_AWAY_STRATEGY = "setback"  # safety_hold.DEFAULT_AWAY_STRATEGY

# Fan control configuration
CONF_FAN_ENTITY = "fan_entity"
# Issue #1941: the domains the whole-house fan setting accepts (an on/off helper lets the home's own automation run any
# fan). Climate Advisor sends only <domain>.turn_on / turn_off to it.
WHF_ENTITY_DOMAINS = ("fan", "switch", "input_boolean")
CONF_FAN_STATE_ENTITY = "fan_state_entity"  # Issue #359: WHF Type 2 dual-entity support
CONF_FAN_STATE_FEEDBACK = "fan_state_feedback"  # Issue #361: command-only vs feedback mode
CONF_FAN_MODE = "fan_mode"
FAN_MODE_DISABLED = "disabled"
FAN_MODE_WHOLE_HOUSE = "whole_house_fan"
FAN_MODE_HVAC = "hvac_fan"
# NOT SUPPORTED (owner decision, Issue #1175): hidden from the config flow, kept only so an old config entry
# still loads. Defects that occur only under "both" are out of scope -- see CLAUDE.md "Scope Facts" (#1197).
FAN_MODE_BOTH = "both"
# Issue #1144: production ignores an AC/whole-house-fan overlap shorter than this (seconds). The occupant's newest
# action wins, so a fan pressed while the AC runs always overlaps for the seconds the thermostat takes to report
# the HVAC-off CA sends; that is not a violation. The same bound as the sealed-house stop. Tests keep 0.
AC_WHF_OVERLAP_TOLERANCE_S = 30.0
DEFAULT_FAN_MODE = FAN_MODE_DISABLED

# HVAC fan mode restriction — heat/cool/both (Issue #835). Orthogonal to CONF_FAN_MODE:
# CONF_FAN_MODE selects which physical fan mechanism is used; this selects *when* the
# hvac_fan/both mechanism is allowed to run, to avoid re-evaporating condensate off wet
# coils shortly after a cooling cycle in humid climates.
# Prediction engines (Issue #1230): per zone, a PRIMARY engine (the display's main prediction) and an optional SHADOW
# engine (shown for comparison). At most these two run; an engine that is neither is not fitted, predicted or
# archived. v3 is the exception while it drives control (0.9.4). The valid ids come from ``prediction_engines``.
CONF_PRIMARY_ENGINE = "primary_engine"
CONF_SHADOW_ENGINE = "shadow_engine"
ENGINE_NONE = "none"  # shadow_engine's "no shadow"
ENGINE_V3 = "v3"
ENGINE_V4 = "v4"
# Issue #1775 (phase 3): the radiator / underfloor model. A valid primary_engine / shadow_engine value ONLY while
# heating_system is radiators or underfloor (``prediction_engines.EmitterEngine.available``); never detected.
ENGINE_EMITTER = "emitter"
EMITTER_ENGINE_LABEL = "Radiator / underfloor model"
DEFAULT_PRIMARY_ENGINE = ENGINE_V4  # upgrades AND new installs (owner decision); read with this default, no migration
DEFAULT_SHADOW_ENGINE = ENGINE_NONE
CONF_HVAC_FAN_RESTRICT_MODE = "hvac_fan_restrict_mode"
HVAC_FAN_RESTRICT_HEAT = "heat"
HVAC_FAN_RESTRICT_COOL = "cool"
HVAC_FAN_RESTRICT_BOTH = "both"
DEFAULT_HVAC_FAN_RESTRICT_MODE = HVAC_FAN_RESTRICT_BOTH

# Minimum fan runtime per hour (Issue #77)
CONF_FAN_MIN_RUNTIME_PER_HOUR = "fan_min_runtime_per_hour"
DEFAULT_FAN_MIN_RUNTIME_PER_HOUR = 0  # minutes; 0 = disabled

# QuietCool RF remote timer events (Issue #486)
# Optional `event.*` entity from the gunkl/quietcool-house-fan ESPHome firmware.
# See docs/fan-remote-spec.md for the full firmware event contract.
CONF_FAN_REMOTE_ENTITY = "fan_remote_entity"
REMOTE_TIMER_EVENT_HOURS = {
    "timer_1h": 1.0,
    "timer_2h": 2.0,
    "timer_4h": 4.0,
    "timer_8h": 8.0,
    "timer_12h": 12.0,
    "timer_none": None,  # remote's default: use configured manual_grace_seconds
}

# QuietCool RF remote speed events (Issue #519). The firmware already emits these on an
# explicit speed-select press (0x1F/0x2F/0x3F); CA previously dropped them entirely. No
# CONFIG_METADATA entry -- this is not user-facing config, it's a fixed token set.
REMOTE_SPEED_TOKENS = frozenset({"low", "medium", "high"})

# Issue #519: window to combine a single physical multi-field remote interaction (a speed
# confirmation and a timer confirmation, transmitted as separate packets moments apart for
# ONE user action) into one decision instead of two. Grounded in the firmware's own documented
# protocol timing (docs/remote-capture-protocol.md in gunkl/quietcool-house-fan):
# SAME_BURST_TOLERANCE_MS=400ms per-value repeat spacing, CONFIRM_WINDOW_MS=1500ms per-field
# confirm cycle, multi-field bursts observed arriving within a similar few-second span.
# Internal-only, not user-configurable. Provisional pending live-hardware confirmation after
# the firmware change ships -- see the Verification step that tunes this against real capture
# data, same status as the firmware's own SELF_ECHO_WINDOW_MS.
REMOTE_BURST_WINDOW_SECONDS: float = 1.5

# Issue #1198: an RF-remote event whose state time is older than this, measured against HA's
# clock when the event is handled, is a re-announcement of an old press (an ESPHome reconnect
# restores the entity's last state), not a press happening now. An EventEntity's state is HA's
# own receive time of the event (not a device clock), restored unchanged on reconnect, so there
# is no device-clock skew; only the delay between the press and HA handling it (normally well
# under 1 s, a few seconds on a congested Wi-Fi link) separates a real press from this check.
# 30 s is far above that and far below the shortest stale re-announcement ever observed (hours).
REMOTE_EVENT_MAX_AGE_SECONDS: float = 30.0

# Issue #1198: give-up deadline for a remote press whose fan (with state feedback) still reads
# off at the burst flush. The press is applied the moment the fan reports on (event-driven, see
# coordinator.fan.async_entity_changed); only if it never does within this window is it dropped.
# The configured fan_state_entity is a power detector that lags the RF press: measured on the
# owner's house on 2026-10-25, 10-31 and 11-01 as 14.8 s, 13.1 s, 13.5 s and 8.4 s (max 14.8 s),
# so 45 s is roughly three times the worst case seen.
REMOTE_CONFIRM_SECONDS: float = 45.0

# Issue #519: object_id substring hint used to find the sibling ambient-speed text_sensor on
# the same ESPHome device as CONF_FAN_REMOTE_ENTITY, via the entity/device registry. Kept
# liberal (not an exact suffix match) since firmware naming could vary across forks/versions.
REMOTE_SPEED_SENSOR_OBJECT_ID_HINTS: tuple[str, ...] = ("speed",)

# Natural ventilation mode (door/window open + outdoor air within comfort range)
CONF_NATURAL_VENT_DELTA = "natural_vent_delta"
# Ceiling tolerance above comfort_cool for nat vent.
# Outdoor must also be below current indoor temperature (see NAT_VENT_HYSTERESIS_F guard).
DEFAULT_NATURAL_VENT_DELTA = 3.0

# Nat vent re-activation guards (Philosopher-approved, Issue #115)
# After an outdoor-warm exit (outdoor ≥ indoor), outdoor must be this many °F
# below indoor before re-activation is allowed. Prevents oscillation at equilibrium.
NAT_VENT_HYSTERESIS_F = 1.0

# Minimum seconds between an outdoor-warm exit and the next re-activation check.
# 5 minutes prevents whiplash cycling when temps are near-equal.
# Issue #787: this value is independently duplicated by FAN_MIN_TOGGLE_INTERVAL_S and
# REVISIT_DELAY_SECONDS below (both also 300s). Their alignment today is coincidental,
# not enforced — CONF_NAT_VENT_REACTIVATION_LOCKOUT_S below lets a user override THIS
# one without touching the other two. Changing any of the three without the others risks
# reintroducing the exit/reactivate flapping investigated in Issue #787. Keep in sync
# until/unless these are formally consolidated.
NAT_VENT_REACTIVATION_LOCKOUT_S = 300

CONF_NAT_VENT_HYSTERESIS_F = "nat_vent_hysteresis_f"
CONF_NAT_VENT_REACTIVATION_LOCKOUT_S = "nat_vent_reactivation_lockout_s"

# Issue #685: shadow-engine diagnostic cascade-noise debounce. Real multi-step
# production transitions can fire several distinct top-level automation-engine
# method calls in a fast cascade (confirmed via live log evidence: a 2026-08-19
# 04:55:20-04:55:31 cascade hit 4 comparison axes, resolved in 11.71s). A WARNING
# is only logged once a comparison axis has continuously disagreed for this many
# wall-clock seconds — not a count of consecutive snapshots, since duplicate
# mirrored calls can fire 1-2ms apart during a real cascade.
SHADOW_ENGINE_DIAGNOSTIC_DEBOUNCE_S = 60  # Issue #685: cascade-noise debounce, see investigation evidence

# Issue #641: hard safety floor on CA-issued fan (WHF/HVAC-fan) toggle frequency —
# defense-in-depth against ANY future oscillation bug (not tied to one root cause),
# protecting the physical relay from rapid on/off/on cycling. A plain internal safety
# constant, not a CONF_* option (matching NAT_VENT_HYSTERESIS_F/MIN_VIABLE_NAT_VENT_HOURS
# precedent) — not something a user should be able to weaken below what the hardware needs.
# Issue #787: independently duplicated with NAT_VENT_REACTIVATION_LOCKOUT_S/REVISIT_DELAY_SECONDS
# — see that constant's comment. Keep in sync until these are formally consolidated.
FAN_MIN_TOGGLE_INTERVAL_S = 300

# Nat-vent soft-start sub-mode (Issue #540, scoped from #533): WHF-purge/comfort activation
# at outdoor/indoor parity once today's outdoor temp is confirmed past its peak and
# declining. Opt-out (default on) — users who want the old strict-delta-only behavior can
# disable it. Since Issue #1691 the humid-air guard (humidity_facts.humid_air_verdict) refuses it on humid outdoor
# air, like every other fan start; the project has chosen to default this on rather than opt-in.
CONF_NAT_VENT_SOFT_START_ENABLED = "nat_vent_soft_start_enabled"
DEFAULT_NAT_VENT_SOFT_START_ENABLED = True

# Humid-air guard (Issue #1691, plan #1507 H1, owner decision D1): no nat-vent session or fan start brings in outdoor
# air whose dew point is at or above the ceiling, or that is humid (>= 55 °F) and at least 2 °F wetter than the house
# (humidity_facts.humid_air_verdict). Ships On at 65 °F; the ceiling is an absolute dew point (stored in °F, shown in
# the configured unit). Distinct from the H2 HVAC-fan restrict threshold.
CONF_HUMID_AIR_GUARD_ENABLED = "humid_air_guard_enabled"
DEFAULT_HUMID_AIR_GUARD_ENABLED = True
CONF_HUMID_AIR_GUARD_CEILING_F = "humid_air_guard_ceiling_f"
DEFAULT_HUMID_AIR_GUARD_CEILING_F = 65.0
MIN_HUMID_AIR_GUARD_CEILING_F = 55.0
MAX_HUMID_AIR_GUARD_CEILING_F = 70.0
# Issue #1867: an optional on/off entity per zone that is on while the outdoor air is not suitable (poor air quality,
# high pollen, smoke: the user decides with a template sensor or helper). While it is on Climate Advisor gives no
# open-window advice and starts no window cooling, whole-house fan or blower ventilation; a fan or window-cooling
# session it started is stopped when it turns on. A fan the occupant started is never touched. Only the state "on"
# blocks: off, unavailable, unknown or a missing entity read as "not blocking". Options only; read with ``config.get``.
CONF_OUTDOOR_AIR_BLOCK_ENTITY = "outdoor_air_block_entity"
# Issue #2008: a schedule helper that is on while the household is awake; each day then has its own times.
CONF_AWAKE_SCHEDULE_ENTITY = "awake_schedule_entity"
# Issue #1981: how long after an arrival window's end the house waits before it goes back to Away or Vacation.
CONF_ARRIVAL_GRACE_MINUTES = "arrival_grace_minutes"
DEFAULT_ARRIVAL_GRACE_MINUTES = 15
MAX_ARRIVAL_GRACE_MINUTES = 120
# Issue #1985: how long after everyone leaves the Away temperatures (or Off) start; Vacation starts at once.
CONF_AWAY_DELAY_MINUTES = "away_delay_minutes"
MIN_AWAY_DELAY_MINUTES = 1
MAX_AWAY_DELAY_MINUTES = 120
# "Start early": be at the comfort temperature by that wake-up instead of starting then. Off by default.
CONF_AWAKE_START_EARLY = "awake_start_early"
# Issue #1914: mechanical ventilation (ERV / HRV) as an input. Any on/off entity; Climate Advisor never commands it.
CONF_VENTILATION_ENTITY = "ventilation_entity"  # on while the ventilator runs (heat recovery)
CONF_VENTILATION_OUTDOOR_AIR_ENTITY = "ventilation_outdoor_air_entity"  # on in bypass / fresh-air mode (no recovery)
CONF_VENTILATION_LEVEL_ENTITY = "ventilation_level_entity"  # optional 0-100 level for multi-speed units
VENTILATION_SWITCH_DOMAINS = ("binary_sensor", "switch", "input_boolean", "fan")  # the two on/off entities
VENTILATION_LEVEL_DOMAINS = ("number", "input_number", "sensor")  # the level, 0-100
OUTDOOR_AIR_BLOCK_DOMAINS = ("binary_sensor", "input_boolean", "switch")
# Issue #1692: the "humid outside, close the windows" notice goes out once per humid-with-windows-open episode, and a
# new episode (windows reopened, or the guard engaging again) waits at least this long after the last notice.
HUMID_WINDOWS_NOTICE_MIN_INTERVAL_MINUTES = 60

# Humid overcool (Issue #1694, plan #1507 H3, owner decisions D3/D5): opt-in, Off by default. While a cooling run is
# active on a muggy day (indoor dew point latched at or above the trigger) Climate Advisor lowers the COMMANDED cool
# setpoint by 1 °F, by 2 °F after 30 minutes if still humid, for at most 60 minutes per humid spell, so the AC runs
# longer and dries the air; never in the sleep window. The comfort target and band never move (humid_overcool.py).
# Trigger, max and cap are internal constants (the D3 defaults; the per-spell cap is a decision held for the owner).
CONF_HUMID_OVERCOOL_ENABLED = "humid_overcool_enabled"
DEFAULT_HUMID_OVERCOOL_ENABLED = False
OVERCOOL_TRIGGER_DP_F = 60.0  # indoor dew point at or above which a cooling run is overcooled (latch on)
OVERCOOL_RELEASE_DP_F = 58.0  # indoor dew point at or below which overcool lets go (latch off, 2 °F below)
OVERCOOL_STEP_F = 1.0  # each step lowers the commanded cool setpoint by this much
OVERCOOL_MAX_F = 2.0  # never more than this below the comfort target
OVERCOOL_STEP_AFTER_S = 30 * 60  # the second step, if the house is still at or above the trigger
OVERCOOL_RUN_CAP_S = 60 * 60  # at most this long lowered per humid spell (back-to-back runs share it)
OVERCOOL_RUN_END_GRACE_S = 5 * 60  # a run has ended once the thermostat has not reported cooling this long
OVERCOOL_IN_FLIGHT_RETRY_S = 15.0  # a check that found another write in flight re-checks this soon

# Degrees below today's observed outdoor peak required before soft-start considers the
# day "declining" — mirrors NAT_VENT_HYSTERESIS_F's role as a noise-margin buffer.
PEAK_DECLINE_MARGIN_F = 1.0

# Minimum viable nat vent window — skip activation if thermal model predicts indoor
# will hit comfort_heat floor within this many hours (Guard 2, `nat_vent_floor_imminent_skip`
# in automation.py). The matching predictive-exit branch was removed in Issue #959.
MIN_VIABLE_NAT_VENT_HOURS = 1.0
# Issue #1872: the venting rate (1/h, Newton cooling toward outdoor) the start gate's time-to-floor check uses when the
# zone has learned neither a fan rate (k_vent_fan) nor a windows-only rate (k_vent_window). Deliberately slow (the
# owner's learned whole-house rate was 0.103/h; clean fan sessions measured 0.03-0.39/h, median 0.17/h): a slow rate
# predicts a longer time to the floor, so an unlearned zone is vetoed less, never more, than a learned one.
DEFAULT_NAT_VENT_RATE_PER_H = 0.1
# Issue #1872: the windows-only counterpart (no fan), used when k_vent_window is not learned. The owner's learned
# windows-only rate was ~0.023/h.
DEFAULT_OPEN_WINDOW_RATE_PER_H = 0.025
# Issue #1872: the one margin over comfort_cool a forecast high must reach to count as a cooling need (start gate and
# bedtime window advice share it, so they cannot contradict each other). 0 = the replay's S4 permit.
NAT_VENT_COOLING_NEED_HIGH_MARGIN_F = 0.0
# Issue #1872: a forecast must reach this far ahead before a start guard may BLOCK on its 24 h high (a 12 h provider
# or a kept, expiring forecast misses tomorrow's afternoon and would refuse a pre-cool before a hot day).
FORECAST_BLOCK_MIN_COVERAGE_H = 22.0
# Issue #1872: the heat-side start guards (asked only when there is no cooling need: indoor at or below mid-band and
# the next-24 h forecast high below comfort_cool). Thresholds from the replay of one house's 2026 season
# (REPLAY-whf-gate, 229 fan sessions: 12 of 16 harmful starts blocked, 0 of 186 useful ones).
# No-cooling-day guard: next-24 h forecast high below comfort_cool by this margin AND outdoor this far below the floor.
NAT_VENT_NO_COOLING_DAY_MARGIN_F = 2.0
NAT_VENT_NO_COOLING_DAY_OUTDOOR_BELOW_FLOOR_F = 5.0
# Recent-heating guard: this many minutes of hvac_action heating within the window (or the occupant's own heat
# change with any heating in it), while outdoor is below the floor.
NAT_VENT_RECENT_HEAT_WINDOW_H = 3.0
NAT_VENT_RECENT_HEAT_MIN_MINUTES = 10.0
# How long one heat-side refusal reason stays one Activity row (repeats inside it log at DEBUG).
NAT_VENT_HEAT_VETO_REPORT_INTERVAL_S = 3600
# Issue #1876: the bedtime window advice (Next Action, the notice) starts this long before the sleep time.
BEDTIME_WINDOW_ADVICE_LEAD_MINUTES = 60

# Issue #821: sustain-confirmation windows for confirmed_transition.py's shared
# primitive. Sized from real thermal-response data (Zone 1's real k_active_heat =
# 6.78°F/hr, ~0.113°F/min): a 90s window moves indoor by only ~0.11-0.23°F from
# heat's own momentum, small enough not to itself cause a false reading, and clearly
# shorter than (and independent from) NAT_VENT_REACTIVATION_LOCKOUT_S above — that
# lockout gates RE-ENTRY after an exit has already committed; this gates the EXIT
# commit itself. Conflating the two durations would be a design error (Issue #821
# plan's own explicit warning).
NAT_VENT_EXIT_SUSTAIN_S = 90.0
# Not a CONF_* option (matching NAT_VENT_HYSTERESIS_F/MIN_VIABLE_NAT_VENT_HOURS
# precedent) — plain internal constant, all 5 non-manual-override exit reasons share it.

# Issue #1037: blind-fan safety stop. While indoor temperature is unreadable (None) every
# indoor-dependent nat-vent exit (comfort floor, away ceiling, outdoor-rise) is blind, so a
# running ventilation fan can overcool the home indefinitely. The engine times the outage
# from its 5-minute thermostatic backstop and ends a CA-owned nat-vent session once it has
# lasted this long. Detection is quantised to that 5-minute tick, so the real stop lands
# 30-35 min after the first blind sighting. Safety stop, not a comfort preference — plain
# internal constant (not a CONF_* option), like NAT_VENT_EXIT_SUSTAIN_S above. Do not
# conflate with the other 300 s/90 s constants: this is an outage deadline, not a debounce.
INDOOR_BLIND_FAN_STOP_S = 1800.0
# A blind episode is tracked across calls; if the engine goes this long without evaluating
# it (backstop not running, i.e. no CA-owned fan), the episode is treated as stale and a
# later blind sighting starts a fresh clock instead of inheriting an hours-old "since".
# 3x the 5-minute backstop interval (tolerates two missed ticks).
INDOOR_BLIND_EPISODE_GAP_S = 900.0
# Owner-push debounce for blind-fan alerts: a flapping sensor (one good reading between outages) would
# otherwise send an alert + recovery pair every 5-10 minutes all night. Only the alert push and its
# paired recovery push are debounced; log lines, Activity Log events and the stop push never are.
INDOOR_BLIND_PUSH_DEBOUNCE_S = 1800.0

# Issue #869: nat-vent cutoff *reason* sustain window. compute_nat_vent_plan() races two
# independent crossing scans (outdoor rising above indoor vs. indoor falling to the
# comfort floor) — on a knife-edge day where both crossings land minutes apart, small
# sensor-reading shifts between the coordinator's frequent recomputes (event-driven, not
# just the 30-min timer) flip which scan wins, flapping the reported reason/wording shown
# to the occupant. Same duration and rationale as NAT_VENT_EXIT_SUSTAIN_S above — this is
# a confirmed_transition.py consumer, not a new hand-rolled debounce.
NAT_VENT_CUTOFF_REASON_SUSTAIN_S = 90.0

# Minimum dwell between comfort-edge (heating <-> cooling) switches, per the project owner's
# explicit request (Issue #821 Design §4; kept by Issue #1066). A breach of the comfort band
# (indoor outside [floor, ceiling]) always switches regardless of the dwell. User-configurable:
# too short risks switching while equipment/thermal readings are still settling from the PRIOR
# family's own command; too long delays an interior (margin-zone) switch. Default 600s (10 minutes).
CONF_COMFORT_MODE_SWITCH_MIN_INTERVAL_S = "comfort_mode_switch_min_interval_s"
COMFORT_MODE_SWITCH_MIN_INTERVAL_S = 600.0

# Issue #1066 (F2): after the comfort-edge selector writes a family the thermostat has not yet
# followed (a device that ignores commands, observe-only mode, a slow cloud API), the REACTIVE
# per-reading check does not re-trigger a full classification for the same wanted family within
# this many seconds. The regular 30-minute cycle, a different wanted family and a breach on the
# opposite side are never rate-limited.
COMFORT_REACTIVE_RETRY_S = 120.0

# Issue #1066: cap on the commanded-HVAC-mode change ring buffer (AutomationEngine.comfort_mode_changes),
# persisted in the existing state file and read by the control-quality report.
COMFORT_MODE_CHANGE_LOG_CAP = 200

# Issue #1073 (R9): a HVAC mode CA commanded less than this many seconds ago beats the live
# ``climate`` entity state in ``AutomationEngine._current_thermostat_family()`` (the entity lags
# the command, so the live state would still show the OLD mode and the selector would see a
# phantom switch). Also the window in which a repeated command is treated as part of the same
# change rather than a new one (``_record_commanded_mode``).
COMFORT_RECENT_COMMAND_WINDOW_S = 30.0

# Issues #1232, #1246: how long Climate Advisor remembers one of its own thermostat setpoint or HVAC mode writes so the
# thermostat reporting it back late (cloud thermostats echo 30-120 s after the write) is recognised as
# CA's own echo and never read as the occupant changing the setpoint or mode (a false manual override pauses
# automation for the manual grace period). Owner decision 2026-11-02: 180 s. See own_write_echo.py.
OWN_WRITE_ECHO_WINDOW_S = 180.0

# Issue #1232: cap on the remembered-writes list (several writes in flight, echoed in order, are each recognised; the
# cap only bounds memory if a thermostat never answers).
SETPOINT_ECHO_MEMORY_MAX = 16

# Issue #1232: setpoint rounding step assumed when the thermostat does not advertise
# ``target_temp_step`` (Celsius thermostats commonly round to 0.5, Fahrenheit ones to 1).
SETPOINT_ECHO_DEFAULT_STEP_C = 0.5
SETPOINT_ECHO_DEFAULT_STEP_F = 1.0

# Issue #1397: a thermostat reporting a setpoint within this many degrees F of the value Climate Advisor last wrote
# to it (0.28 C on a Celsius install) is holding Climate Advisor's setpoint, not the occupant changing it (a HomeKit
# thermostat reports 18.0 C, then 17.9 C a minute later). Owner decision 2026-11-07: 0.5 F. Every one-step
# occupant change (1 F, 0.5 C = 0.9 F) is larger. See own_write_echo.holds_own_setpoint.
SETPOINT_HOLD_TOLERANCE_F = 0.5

# Issue #1073 (S7): cap on the persisted settling-guard hold-episode log
# (AutomationEngine.comfort_holds), read by the control-quality report.
COMFORT_HOLD_LOG_CAP = 100

# ---------------------------------------------------------------------------
# Comfort-edge arming margins (Issue #827 deadbands, repurposed by Issue #1066)
# ---------------------------------------------------------------------------
# Issue #1073 (settling guard; restores the #827 meaning, retires the #1072 "arming margin" use):
# these five per-day-type values are the OVERSHOOT TOLERANCE -- how far past a comfort edge the
# house may go, right after the opposite mode ran (CONF_COMFORT_FAMILY_RECENCY_WINDOW_MIN), before
# the opposite mode is switched on. The day's natural side is never delayed (tolerance 0). A
# deeper breach switches at once. The arming margin is a separate FIXED value
# (comfort_family_decision.COMFORT_MIN_ARMING_MARGIN_F), not a setting. The keys keep their
# historical "deadband" names so existing config entries and the options flow keep working.
#
# Named "deadband", deliberately NOT unified with NAT_VENT_HYSTERESIS_F (line 246 above):
# that one is a symmetric, day-type-independent, override-blind noise filter, while these
# are day-type-scaled settling tolerances.
CONF_COMFORT_DEADBAND_HOT_F = "comfort_deadband_hot_f"
CONF_COMFORT_DEADBAND_WARM_F = "comfort_deadband_warm_f"
CONF_COMFORT_DEADBAND_MILD_F = "comfort_deadband_mild_f"
CONF_COMFORT_DEADBAND_COOL_F = "comfort_deadband_cool_f"
CONF_COMFORT_DEADBAND_COLD_F = "comfort_deadband_cold_f"
DEFAULT_COMFORT_DEADBAND_HOT_F = 5.0
DEFAULT_COMFORT_DEADBAND_WARM_F = 2.0
DEFAULT_COMFORT_DEADBAND_MILD_F = 2.0
DEFAULT_COMFORT_DEADBAND_COOL_F = 2.0
DEFAULT_COMFORT_DEADBAND_COLD_F = 5.0
# Clamp table (config_flow.py NumberSelectorConfig min/max + the manual read-time
# clamp in automation.py's deadband lookup helper) — no vol.Range validator exists
# anywhere in this codebase (confirmed by grep), matching the NumberSelectorConfig +
# manual-clamp pattern already used by thermal_lead_time.py/learning.py.
COMFORT_DEADBAND_HOT_MIN_F = 2.0
COMFORT_DEADBAND_HOT_MAX_F = 8.0
COMFORT_DEADBAND_WARM_MIN_F = 1.0
COMFORT_DEADBAND_WARM_MAX_F = 5.0
COMFORT_DEADBAND_MILD_MIN_F = 1.0
COMFORT_DEADBAND_MILD_MAX_F = 5.0
COMFORT_DEADBAND_COOL_MIN_F = 1.0
COMFORT_DEADBAND_COOL_MAX_F = 5.0
COMFORT_DEADBAND_COLD_MIN_F = 2.0
COMFORT_DEADBAND_COLD_MAX_F = 8.0

# Issue #843: how long a "recent heating/cooling activity" memory lasts. Issue #1073: read by the
# settling guard (a shallow breach within this window of the opposite mode running is held) and by
# the ODE ceiling guard (defers a predictive cool write when heating ran within this window).
# Default 2 hours.
CONF_COMFORT_FAMILY_RECENCY_WINDOW_MIN = "comfort_family_recency_window_min"
DEFAULT_COMFORT_FAMILY_RECENCY_WINDOW_MIN = 120.0
COMFORT_FAMILY_RECENCY_WINDOW_MIN_MIN = 15.0
COMFORT_FAMILY_RECENCY_WINDOW_MIN_MAX = 360.0

# State persistence
STATE_FILE = "climate_advisor_state.json"

# Chart state log
CHART_LOG_FILE = "climate_advisor_chart_log.json"
CHART_LOG_MAX_DAYS = 365  # 1-year rolling cap (~17,500 entries ≈ 2MB)

# Forecast archive (Issue #1230 R0): what the hourly forecast SAID at each issue time, kept so the
# per-lead-time forecast error can be scored later. Not read by any automation; nothing displayed.
FORECAST_ARCHIVE_FILE = "climate_advisor_forecast_archive.json"
FORECAST_ARCHIVE_HORIZON_HOURS = 72  # keep at most this many hours ahead of each issue time
FORECAST_ARCHIVE_MAX_DAYS = 365  # time-based retention: all four seasons for backtests (~3-4 MB)
CHART_DOWNSAMPLE_HOURLY_DAYS = 3  # raw points for ≤3 days; hourly averages beyond
CHART_DOWNSAMPLE_DAILY_DAYS = 30  # daily summaries for >30 days

# Prediction archive — first-write-wins historical pred_indoor
PRED_ARCHIVE_HORIZON_HOURS = 4  # only archive ODE entries within this lookahead window

# Prediction engine v4 (Issue #1230 R1): runs beside v3 as the default primary DISPLAY engine (CONF_PRIMARY_ENGINE);
# no decision reads it or the engine selection in 0.9.4.
V4_ARCHIVE_FILE = "climate_advisor_v4_archive.json"  # what v4 said 1 h to 5 days ahead, per sensor (first write wins)
V4_BACKTEST_FILE = (
    "climate_advisor_v4_backtest.json"  # published by tools/predict_backtest.py --publish; read-only here
)
V4_ARCHIVE_MAX_DAYS = 400  # time-based retention (a year of seasons plus margin)
V4_MODEL_FILE = "climate_advisor_v4_model.json"  # the fitted v4 model + hidden-node state (not in the learning file)
# Issue #1483: 48/72/120 h (2, 3, 5 days) score the week-long display line; only a prediction that reached that far
# writes them (the forecast must go that far), so a short forecast leaves those columns empty.
V4_ARCHIVE_LEADS: tuple[str, ...] = ("1h", "4h", "12h", "24h", "48h", "72h", "120h")
# Issue #1775 (phase 2): the radiator / underfloor model in shadow (zones whose heating_system is radiators or
# underfloor only; nothing is stored for forced air). Same formats as v4's: the archive holds what the model said
# 1/4/12/24 h ahead for the reading Climate Advisor uses (first write wins); the model file holds the fitted
# model, its two filter states and the running scores.
EMITTER_ARCHIVE_FILE = "climate_advisor_emitter_archive.json"
EMITTER_ARCHIVE_LEADS: tuple[str, ...] = ("1h", "4h", "12h", "24h")
EMITTER_MODEL_FILE = "climate_advisor_emitter_model.json"
# The running scores cover the whole retained archive (V4_ARCHIVE_MAX_DAYS), 188 ms at full size.
EMITTER_SCORE_WINDOW_DAYS = 400
EMITTER_SCORE_MIN_HEATING_DAYS = (
    14  # the promotion criteria's "at least 14 heating days" (docs/predictor-emitter-spec.md)
)
EMITTER_SCORE_LEADS: tuple[str, ...] = ("1h", "4h", "12h")
EMITTER_POST_EVENT_HOURS = 2.0  # the bias window after a heating start / stop
# The nightly / first / retry emitter fit: the same ceiling as a v4 fit (21-24 s on x86; the emitter fit is lighter).
WORKER_TIMEOUT_EMITTER_FIT_S = 900
# Issue #1492: v3's own first-write-wins archive (same format as v4's) at 1/4/12/24 h, so the live scorecard can compare
# v3 at every look-ahead. The 4 h chart-log ``pred_indoor`` (``_pred_archive``) stays, read first at 4 h.
# Live evidence 2026-11-09: v3's curve had 95 points from a 48-entry hourly forecast (~47 h), so 24 h is reached while
# the weather source forecasts at least that far; a shorter forecast simply leaves the longer columns empty.
V3_ARCHIVE_FILE = "climate_advisor_v3_archive.json"
V3_ARCHIVE_LEADS: tuple[str, ...] = ("1h", "4h", "12h", "24h")
V3_ARCHIVE_SAVE_MIN_INTERVAL_S = 3600  # rewrite at most hourly (and once on shutdown), like the v4 archive
# Issue #1492: the "How each model has scored" table is computed live over this many days (the DP-8 row rule).
SCORECARD_WINDOW_DAYS = 30
SCORECARD_LEADS: tuple[str, ...] = ("1h", "4h", "12h", "24h")
SCORECARD_MIN_N = 72  # points a row needs before it is scored ("not enough data yet" below)
SCORECARD_MIN_COVERAGE = 0.8  # share of the row's points v4 must have answered
SCORECARD_BIAS_LIMIT_F = 0.5  # |average error| allowed, degrees F
V4_ARCHIVE_SAVE_MIN_INTERVAL_S = 3600  # the file is a few MB: rewrite at most hourly (and once on shutdown)
V4_FIT_HOUR = 3  # nightly fit, local time, after midnight bookkeeping
V4_FIT_MINUTE = 15
# The v4 fit trains on the last N days of chart_log rows (the backtest --train-days default), chosen by walk-forward
# on all seven zones: 30 d passes 15/22 gate rows (mean abs bias 0.29 F), 60 d 12/22 (0.37), all history 13/22 (0.38).
V4_FIT_TRAIN_DAYS = 30
V4_FIT_STAGGER_S = 30 * 60  # each zone fits at 03:15 + a stable per-entry offset in [0, this) (Issue #1230 R1b, M5)
V4_FIT_RETRY_MIN_INTERVAL_S = 6 * 3600  # a first fit that failed is retried by the cycle at most this often
# Issue #1722: the heavy fits run in a worker process; a hung worker is killed after this long so it cannot hold the
# domain-wide v4 fit lock forever. Estimated Pi times (about 5x x86; the reported Pi fit took 99 s): a fit about
# 120 s, a night replay about 3 min. These leave headroom.
WORKER_TIMEOUT_V4_FIT_S = 900  # the nightly / first / retry v4 fit
WORKER_TIMEOUT_V4_DISPLAY_FIT_S = 600  # the display-only node fit (cheaper than the full fit)
WORKER_TIMEOUT_V4_NIGHT_REPLAY_S = 1800  # the recorded-night replay behind the night-strategy gate
WORKER_TIMEOUT_CYCLE_REFIT_S = 600  # the pooled heat/cool cycle refit
# Issue #1529: after this many unusable refits in a row (nightly and the 6 h retries) while a usable model stays in use,
# the log WARNs and the Status tab and the AI context say so (one bad night is only on the Debug tab). Three refits is
# the 03:15 refit plus two 6 h retries, about 12 h: long enough that a brief outage stays quiet, short enough to surface
# a dead sensor. A restart retries at once (no retry clock survives it), so restarts can reach three sooner.
V4_UNUSABLE_WARN_REFITS = 3
# Issue #1483: the DISPLAY prediction (Status chart, plan list path, archive) runs up to a week, as far as the forecast
# goes: the real hourly forecast first, then the hourly curve built from the daily highs and lows (#906). The prediction
# the DECISIONS read stays 24 h on the real hourly forecast only (V4_CONTROL_HORIZON_HOURS), so nothing the house does
# changes; the first 24 h of the display line are the same inputs, so the two agree there.
V4_PREDICT_HORIZON_HOURS = 168
V4_CONTROL_HORIZON_HOURS = 24
PLAN_DAYS_AHEAD = 6  # a planned window period for each forecast day up to today + this (within the week)
V4_MASS_MAX_GAP_S = 7200  # a hidden-node state older than this is re-seeded from the reading instead of stepped

# Learning system
LEARNING_DB_FILE = "climate_advisor_learning.json"
# AI investigation history (Issue #82). Per zone since Issue #1415: one shared file let one zone erase another's.
INVESTIGATION_REPORTS_FILE = "climate_advisor_investigation_reports.json"
# Issue #1512/#1516: the raw heat/cool cycles (readings in seconds, outdoor, flags) the pooled cycle model fits.
CYCLE_FILE = "climate_advisor_cycles.json"
# Issue #1546 (part 2): the second heat source's own models and when each source ran (``source_learning_store``).
SOURCE_LEARNING_FILE = "climate_advisor_sources.json"
# Every per-zone file Climate Advisor writes in the HA config dir, by its unscoped base name (Issue #1375).
# async_remove_entry deletes each one's entry-scoped copy when a zone is deleted. A new entry-scoped file must be
# listed here, or a removed zone leaves it on disk forever: tests/test_zone_removal_cleanup.py fails if any
# resolve_entry_scoped_path() caller in the package uses a base name missing from this tuple.
# chart_log.py's own _CHART_LOG_FILE equals CHART_LOG_FILE (guarded by the same test).
ENTRY_SCOPED_FILES: tuple[str, ...] = (
    STATE_FILE,
    CHART_LOG_FILE,
    LEARNING_DB_FILE,
    FORECAST_ARCHIVE_FILE,
    V4_ARCHIVE_FILE,
    V3_ARCHIVE_FILE,
    V4_BACKTEST_FILE,
    V4_MODEL_FILE,
    EMITTER_ARCHIVE_FILE,
    EMITTER_MODEL_FILE,
    INVESTIGATION_REPORTS_FILE,
    CYCLE_FILE,
    SOURCE_LEARNING_FILE,
)
SUGGESTION_COOLDOWN_DAYS = 7  # Don't repeat the same suggestion within a week
MIN_DATA_POINTS_FOR_SUGGESTION = 14  # Need 2 weeks of data before suggesting changes
COMPLIANCE_THRESHOLD_LOW = 0.3  # Below 30% compliance triggers a suggestion
COMPLIANCE_THRESHOLD_HIGH = 0.8  # Above 80% means the advice is working

# Temperature source types
TEMP_SOURCE_SENSOR = "sensor"
TEMP_SOURCE_INPUT_NUMBER = "input_number"
TEMP_SOURCE_WEATHER_SERVICE = "weather_service"
TEMP_SOURCE_CLIMATE_FALLBACK = "climate_fallback"

# Dedicated outdoor sensor guards (Issue #1032). A reading outside the plausible range, or a
# `sensor` (never `input_number`) that has not reported for longer than the stale threshold, is
# treated as a sensor failure and the weather-service value is used instead (and logged).
# The stale threshold is an uncalibrated conservative default — revisit with real sensor history.
MIN_PLAUSIBLE_OUTDOOR_F = -60.0
MAX_PLAUSIBLE_OUTDOOR_F = 150.0
OUTDOOR_SENSOR_STALE_HOURS = 6.0
# Issue #1033: same idea for a dedicated indoor sensor (and the sleep sensor). Longer than outdoor
# because a false trigger here pauses control decisions rather than switching to a weather value.
# Uncalibrated: 10 days of the install's only dedicated indoor-type sensor showed a max 2 h gap
# between value-change records (true report cadence unknown) — revisit with real history.
INDOOR_SENSOR_STALE_HOURS = 12.0

# Issue #1230 R1: how long the coordinator caches the temperature sensors found on the climate entity's own device
# (chart_log ``indoor_sensors`` companions and the R1b control candidates) before re-reading the entity registry.
COMPANION_SENSOR_REFRESH_SECONDS = 900.0

# Issue #1414: optional humidity sources for the Status charts. Unset = detect automatically
# (``humidity_sources.resolve_humidity``). Issue #1690: the same pick feeds the decision dew point (``humidity_facts``);
# feels-like stays chart display only.
CONF_INDOOR_HUMIDITY_ENTITY = "indoor_humidity_entity"
CONF_SLEEP_INDOOR_HUMIDITY_ENTITY = "sleep_indoor_humidity_entity"
CONF_OUTDOOR_HUMIDITY_ENTITY = "outdoor_humidity_entity"

# Issue #2134: optional sensor that lists the coming hours of sunlight (``sunlight_forecast.py``). The indoor forecast
# uses it only where it describes the home better. Unset = the sun's height alone.
CONF_SUNLIGHT_FORECAST_ENTITY = "sunlight_forecast_entity"

# Issue #1230 R1b ("Bug D"): use the thermostat's finer companion temperature sensor for CONTROL when it is provably
# the same reading at finer resolution. ``auto`` (default, also for entries saved before the option existed) = use it
# when proven; ``off`` = exact pre-0.9.2 behavior (the thermostat's own current_temperature).
CONF_THERMOSTAT_COMPANION_SENSOR = "thermostat_companion_sensor"
COMPANION_SENSOR_AUTO = "auto"
COMPANION_SENSOR_OFF = "off"
DEFAULT_THERMOSTAT_COMPANION_SENSOR = COMPANION_SENSOR_AUTO
# A companion is "consistent" with the thermostat's reading when within this many degrees F (the thermostat's value is
# the rounded companion); anything wider is a different sensor or room.
COMPANION_CONSISTENCY_F = 1.0
# Issue #1775: proving a companion finer. Besides the whole-degree rule, a consistent companion is proven only when it
# is demonstrably FINER than the thermostat's attribute: each side's resolution is the smallest step between its
# distinct values seen (``COMPANION_ATTR_HISTORY`` kept; at least ``COMPANION_PROOF_MIN_ATTR_VALUES`` attribute
# values and ``COMPANION_PROOF_MIN_COMP_VALUES`` companion values), the companion's step must be at most
# ``COMPANION_PROOF_FINER_RATIO`` of the attribute's, and the current reading must sit off the attribute's grid.
# Conservative on purpose: a sensor that is not clearly finer is simply not used.
COMPANION_PROOF_MIN_ATTR_VALUES = 5
COMPANION_PROOF_MIN_COMP_VALUES = 4
COMPANION_PROOF_FINER_RATIO = 0.8
COMPANION_ATTR_HISTORY = 16
# Issue #1775: a proven companion that turns unavailable / stale / implausible is held (last good value, while still
# consistent with the thermostat) this long before the room's source falls back to the thermostat, so one transient
# blip is not two source switches. An inconsistent reading is never held.
COMPANION_HOLD_OFF_SECONDS = 300.0

# Issue #1676: a thermostat that reports a false high reading right after the furnace shuts itself off (its high-limit
# safety trips; the Ecobee on the reference home then recalibrates). Thresholds from 9 days of the owner's history
# (Nov 13-21, 83 heating runs): all 10 episodes jumped +6.66 to +7.38 F within 0-3 s of the thermostat's heating ->
# idle (runs of 12.4-15.1 min ended below the setpoint with no blower purge; the 73 normal runs were 10.5 min or less
# and 71 of them ended with a purge). The finer sensor's largest normal step is 0.36 F per update, its largest normal
# 5-minute rise 1.44 F. Replayed over those 9 days these rules flag the 10 episodes and nothing else, even with the
# jump lowered to 1.0 F and no heating gate; each settled 8.8-41.8 min after the jump (the 5-minute hold included).
# Times are seconds.
RECAL_JUMP_F: float = 2.5  # a rise of at least this much between two readings of the thermostat ...
RECAL_JUMP_WINDOW_S: float = 300.0  # ... at most this far apart ...
RECAL_HEATING_RECENT_S: float = 600.0  # ... with the thermostat reporting heating within this long
RECAL_SETTLE_MARGIN_F: float = 1.0  # settled: back within this much of the reading before the jump ...
RECAL_SETTLE_HOLD_S: float = 300.0  # ... for this long
RECAL_MAX_S: float = 3600.0  # never treated as recalibrating for longer than this (longest seen: 41.8 min)
# Options > Temperature Sources: watch for it (default on) or not (off = exactly the behavior before 0.9.67).
CONF_THERMOSTAT_RECAL_GUARD = "thermostat_recalibration_guard"
DEFAULT_THERMOSTAT_RECAL_GUARD = True
# Per-zone Repairs notice (``<this>_<entry_id>``, ignorable); the "no other sensor" wording is its own translation key.
ISSUE_THERMOSTAT_RECALIBRATION = "thermostat_recalibration"
ISSUE_THERMAL_LEARNING_PAUSED = "thermal_learning_paused"  # Issue #1545: the 7-day reminder (id + _<entry_id>)
ISSUE_THERMOSTAT_RECALIBRATION_NO_ALTERNATE = "thermostat_recalibration_no_alternate"
# Issue #1880 (Home Assistant's Repairs pattern): the notice is deleted once there has been no trip for this many days
# (the problem is gone), so the next trip raises a new notice that shows even if the old one was ignored. While trips
# keep coming it is only refreshed, so an ignored notice stays ignored. "Ignore forever" (Fix step) skips the delete.
RECAL_ISSUE_QUIET_DAYS = 7
# Issue #1860: per-zone Repairs notice (``<this>_<entry_id>``) when the weather service offers no daily, twice-daily
# or hourly forecast.
ISSUE_AWAKE_SCHEDULE_CHECK = "awake_schedule_check"  # Issue #2055 (id + _<entry_id>_<mark of the week>)
ISSUE_WEATHER_NO_FORECAST = "weather_no_forecast"
ISSUE_LINKED_MAIN_REMOVED = "linked_main_removed"  # Issue #1986 (id + _<entry_id> of the room zone)

# Issue #1194 (a): remote-sensor outer loop. While the comfort-facing indoor reading comes from a REMOTE
# sensor (today: the bedroom sensor in the sleep window) CA nudges the thermostat's setpoint so the
# thermostat -- which only sees its own sensor -- produces the target at the remote sensor.
# Step and cap are DISPLAY-unit deltas (F installs 2 / 4, C installs 1 / 2); remote_offset.py converts.
REMOTE_OFFSET_STEP_F: float = 2.0
REMOTE_OFFSET_STEP_C: float = 1.0
REMOTE_OFFSET_CAP_F: float = 4.0  # at most this far beyond the target in the gap direction
REMOTE_OFFSET_CAP_C: float = 2.0
# Freshness of the remote reading, measured on ``last_reported`` (not last_changed: this class of sensor
# reports on change in ~0.18F steps and was observed idle for up to 105 min). Older -> plain setpoint.
# Separate from (and much tighter than) the 12 h INDOOR_SENSOR_STALE_HOURS fallback rule above.
REMOTE_OFFSET_FRESHNESS_MINUTES: float = 120.0
REMOTE_OFFSET_CHECK_INTERVAL_S: int = 60  # the 1-minute floor under the remote-sensor update listener
# Issue #1690: the decision dew point (``humidity_facts``). Indoor humidity and its paired temperature go stale on the
# same 120-minute rule as the remote reading (one constant); outdoor ones on ``OUTDOOR_SENSOR_STALE_HOURS``, so outdoor
# temperature and outdoor humidity go stale together. The facts are the median of the last 15 minutes of 5-minute
# samples plus the current reading. A reading that arrived less than ``SENSOR_RECONNECT_SETTLE_S`` after its sensor
# came back from ``unavailable`` is not used (the 0 % / 32 F reconnect value lasts 3-5 s; Issue #1689).
HUMIDITY_INDOOR_FRESHNESS_MINUTES: float = REMOTE_OFFSET_FRESHNESS_MINUTES
HUMIDITY_MEDIAN_WINDOW_MINUTES: float = 15.0
SENSOR_RECONNECT_SETTLE_S: float = 30.0
# Startup wait after a raise before a further raise is allowed (thermostat actuation feedback): the
# measured thermostat latency plus a margin, never below the minimum, and this default where unmeasured.
REMOTE_OFFSET_DEFAULT_WAIT_S: float = 300.0
REMOTE_OFFSET_MIN_WAIT_S: float = 120.0
REMOTE_OFFSET_WAIT_MARGIN_S: float = 60.0
REMOTE_OFFSET_LATENCY_EWMA_ALPHA: float = 0.3
# Issue #1194 (c): when a remote context ENDS (the morning wake, the sensor going away) the loop gives the next band's
# own writer this long to land the plain target before it writes the plain target itself. Deliberately the minimum
# startup wait (no new number): long enough for a same-minute wake routine, short enough that a stranded offset is gone
# within a couple of minutes when no band write comes at all.
REMOTE_OFFSET_EXIT_GRACE_S: float = REMOTE_OFFSET_MIN_WAIT_S
# Delay before a setpoint write is retried: the read-back verify's retry after a rejected setpoint, and the outer
# loop's back-off after one of its own writes was not executed (it also waits for a new remote report).
SETPOINT_RETRY_DELAY_S: int = 900
# The remote-context label carried by IndoorTempReading.remote_context for the sleep-window bedroom sensor.
REMOTE_CONTEXT_SLEEP: str = "sleep"
# Issue #1838 (#1353 step 1): the steering context of a zone whose MAIN indoor sensor is a remote sensor (not the
# thermostat's own). The remote-sensor outer loop then steers on the main sensor all day (``steering_sensor``).
REMOTE_CONTEXT_MAIN: str = "main"
# Issue #1353 step 4: the steering context of a zone whose rooms steer (``room_steering``): the heating group's average
# while heating, the cooling group's while cooling (combined with a remote main sensor). The context key names the mode
# (``rooms:heat`` / ``rooms:cool``), so a heat/cool change starts the loop again, as it always has.
REMOTE_CONTEXT_ROOMS: str = "rooms"

# Issue #1838 (#1353 step 1): where the zone's main indoor sensor is, PER THERMOSTAT (heat/cool source). ``thermostat``
# (default, also for entries saved before the option existed) = the main sensor is the thermostat's own sensor, so the
# thermostat holding the comfort target brings the room there (the behaviour before 1.0.14). ``remote`` = the main
# sensor sits away from the thermostat, and the remote-sensor outer loop (#1194) steers the thermostat on it all day.
# One stored key per source (``MAIN_SENSOR_LOCATION_KEYS``): the main thermostat's, and the zone's second thermostat's
# (#1546, ``second_main_sensor_location``, same values and default), read only while a second thermostat is saved.
CONF_MAIN_SENSOR_LOCATION = "main_sensor_location"
CONF_SECOND_MAIN_SENSOR_LOCATION = "second_main_sensor_location"
MAIN_SENSOR_AT_THERMOSTAT = "thermostat"
MAIN_SENSOR_REMOTE = "remote"
DEFAULT_MAIN_SENSOR_LOCATION = MAIN_SENSOR_AT_THERMOSTAT
THERMOSTAT_SOURCE_MAIN = "main"
THERMOSTAT_SOURCE_SECOND = "second"
MAIN_SENSOR_LOCATION_KEYS: dict[str, str] = {
    THERMOSTAT_SOURCE_MAIN: CONF_MAIN_SENSOR_LOCATION,
    THERMOSTAT_SOURCE_SECOND: CONF_SECOND_MAIN_SENSOR_LOCATION,
}

# Sensor attributes
ATTR_DAY_TYPE = "day_type"
ATTR_TREND = "trend_direction"
ATTR_TREND_MAGNITUDE = "trend_magnitude"
ATTR_BRIEFING = "daily_briefing"
ATTR_BRIEFING_SHORT = "daily_briefing_short"
ATTR_NEXT_ACTION = "next_human_action"
ATTR_AUTOMATION_STATUS = "automation_status"
ATTR_LEARNING_SUGGESTIONS = "pending_suggestions"
# Issue #1341: messages parallel to ATTR_LEARNING_SUGGESTIONS (i18n.Msg); the sensor renders them in HA language
ATTR_LEARNING_SUGGESTION_MSGS = "pending_suggestions_msgs"
ATTR_COMPLIANCE_SCORE = "compliance_score"
ATTR_ESTIMATED_SAVINGS = "estimated_savings"
ATTR_AUTOMATION_ENABLED = "automation_enabled"
ATTR_NEXT_AUTOMATION_ACTION = "next_automation_action"
ATTR_NEXT_AUTOMATION_TIME = "next_automation_time"
ATTR_OCCUPANCY_MODE = "occupancy_mode"
ATTR_LAST_ACTION_TIME = "last_action_time"
ATTR_LAST_ACTION_REASON = "last_action_reason"
ATTR_FAN_STATUS = "fan_status"
ATTR_WHF_STATUS = "whf_status"
ATTR_HVAC_FAN_STATUS = "hvac_fan_status"
ATTR_FAN_RUNTIME = "fan_runtime_minutes"
ATTR_FAN_OVERRIDE_SINCE = "fan_override_since"
ATTR_FAN_RUNNING = "fan_running"
ATTR_CURRENT_SETPOINT = "current_setpoint"
ATTR_INDOOR_TEMP = "indoor_temp"
ATTR_OUTDOOR_TEMP = "outdoor_temp"
ATTR_FORECAST_HIGH = "forecast_high"
ATTR_FORECAST_LOW = "forecast_low"
ATTR_FORECAST_HIGH_TOMORROW = "forecast_high_tomorrow"
ATTR_FORECAST_LOW_TOMORROW = "forecast_low_tomorrow"
ATTR_HVAC_ACTION = "hvac_action"
ATTR_HVAC_RUNTIME_TODAY = "hvac_runtime_today"
# Issue #912: fan_only runtime tracked separately from true compressor/burner runtime
# so it is never blended into a number that implies heat/cool actually ran.
ATTR_THERMOSTAT_FAN_ONLY_RUNTIME_TODAY = "thermostat_fan_only_runtime_today"
ATTR_CONTACT_STATUS = "contact_status"
# Issue #998: always-populated "what is the house actually aiming for right now"
# value, regardless of which mechanism (HVAC, WHF/fan, or a passive comfort band
# with nothing running) is responsible — never None during normal operation. See
# coordinator._compute_effective_target_now() for the 3-tier priority.
ATTR_EFFECTIVE_TARGET_TEMP = "effective_target_temp"
# Issue #1345: the heat / cool thresholds in force (band floor / ceiling of resolve_active_band(),
# the same numbers as the status API's ca_target_heat / ca_target_cool). Sensor keys only: the
# values are read live through automation.active_thresholds_for(), not from coordinator.data.
ATTR_HEAT_THRESHOLD = "heat_threshold"
ATTR_COOL_THRESHOLD = "cool_threshold"

# Revisit delay — follow-up check after any HVAC action (seconds)
# Issue #787: independently duplicated with NAT_VENT_REACTIVATION_LOCKOUT_S/FAN_MIN_TOGGLE_INTERVAL_S
# — see that constant's comment. Keep in sync until these are formally consolidated.
REVISIT_DELAY_SECONDS = 300  # 5 minutes

# Event log ring buffer cap (Issue #76)
# Issue #432: primary retention is now age-based (EVENT_LOG_MAX_AGE_HOURS); this cap
# is a memory-safety backstop against pathological growth on unusually busy days.
EVENT_LOG_CAP = 4000  # safety-ceiling backstop; EVENT_LOG_MAX_AGE_HOURS is primary retention
EVENT_LOG_MAX_AGE_HOURS = 168  # 7 days — matches the API views' hours= clamp ceiling

# Real WARNING+/ERROR log-record ring buffer cap (Issue #578) — see log_capture.py
LOG_CAPTURE_CAP = 200

# API paths for dashboard panel
API_BASE = "/api/climate_advisor"
API_STATUS = f"{API_BASE}/status"
API_BRIEFING = f"{API_BASE}/briefing"
API_CHART_DATA = f"{API_BASE}/chart_data"
API_AUTOMATION_STATE = f"{API_BASE}/automation_state"
API_LEARNING = f"{API_BASE}/learning"
API_FORCE_RECLASSIFY = f"{API_BASE}/force_reclassify"
API_SEND_BRIEFING = f"{API_BASE}/send_briefing"
API_RESPOND_SUGGESTION = f"{API_BASE}/respond_suggestion"
API_CONFIG = f"{API_BASE}/config"
API_CANCEL_OVERRIDE = f"{API_BASE}/cancel_override"
API_CANCEL_FAN_OVERRIDE = f"{API_BASE}/cancel_fan_override"
API_RESUME_FROM_PAUSE = f"{API_BASE}/resume_from_pause"
API_TOGGLE_AUTOMATION = f"{API_BASE}/toggle_automation"
API_EVENT_LOG = f"{API_BASE}/event_log"
API_ENGINES = f"{API_BASE}/engines"
API_PREDICTION_ACCURACY = f"{API_BASE}/prediction_accuracy"
API_TIMELINE = f"{API_BASE}/timeline"  # Issue #1230 R3b: the operation timeline, read-only
API_NIGHT_STRATEGY = f"{API_BASE}/night_strategy"  # Issue #1230 R6: tonight's bedroom strategy (advice), read-only
API_ROOMS = f"{API_BASE}/rooms"  # Issue #1353 R3a PR 5: per-room register balance advice, read-only
API_ZONES = f"{API_BASE}/zones"  # Issue #1454: the zone list; names no zone by design, never raises the Repairs card

# Panel
PANEL_URL = "/climate_advisor/frontend"
PANEL_FRONTEND_PATH = "climate-advisor"
# Issue #1930: the Rooms card for any dashboard (type custom:climate-advisor-rooms-card), served from PANEL_URL.
ROOMS_CARD_FILE = "ca_rooms_card.js"

# Configuration metadata for the Settings tab.
# When adding new config options, update this dict so the Settings tab
# displays the new option with a proper description.
CONFIG_METADATA: dict[str, dict[str, Any]] = {
    "weather_entity": {
        "label": "Weather Service",
        "description": (
            "The weather integration used for forecast data."
            " Determines day type classification and all downstream automation decisions."
        ),
        "category": "core",
    },
    "climate_entity": {
        "label": "Thermostat",
        "description": (
            "The climate entity Climate Advisor controls. All HVAC mode and temperature commands go to this entity."
        ),
        "category": "core",
    },
    "comfort_heat": {
        "label": "Comfortable Heating Temperature",
        "description": (
            "Target temperature when heating is active. Lowering saves energy but may feel cooler."
            " Used for morning wake-up and occupancy-home restores."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    "comfort_cool": {
        "label": "Comfortable Cooling Temperature",
        "description": (
            "Target temperature when cooling is active. Raising saves energy but may feel warmer."
            " The economizer uses this as the threshold for window cooling decisions."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    "setback_heat": {
        "label": "Away Heating Temperature",
        "description": (
            "Temperature when heating and away from home."
            " Lower values save more energy but take longer to recover when you return."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    "setback_cool": {
        "label": "Away Cooling Temperature",
        "description": (
            "Temperature when cooling and away from home."
            " Higher values save more energy but take longer to cool down when you return."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    "vacation_heat": {
        "label": "Vacation Heating Temperature",
        "description": (
            "Temperature when heating and on vacation. When not set, vacation uses the away heat temperature minus 3°F."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    "vacation_cool": {
        "label": "Vacation Cooling Temperature",
        "description": (
            "Temperature when cooling and on vacation. When not set, vacation uses the away cool temperature plus 3°F."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    CONF_SAFETY_HEAT: {
        "label": "Lowest Safe Temperature",
        "description": (
            "The coldest the house may get. When set, no heating temperature Climate Advisor uses goes below it."
            " When not set, nothing changes and the vacation heating temperature is used where a limit is needed."
            " With a second thermostat, the backup takes over below it, even with Backup takeover set to Never."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    CONF_SAFETY_COOL: {
        "label": "Highest Safe Temperature",
        "description": (
            "The warmest the house may get. When set, no cooling temperature Climate Advisor uses goes above it."
            " When not set, nothing changes and the vacation cooling temperature is used where a limit is needed."
            " With a second thermostat, the backup takes over above it, even with Backup takeover set to Never."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    "cool_lockout_outdoor_temp": {
        "label": "No cooling below outdoor",
        "description": (
            "Climate Advisor does not cool while the outdoor temperature is below this. It allows"
            " cooling again once it is two Celsius degrees warmer. If the house gets hotter than the ceiling by more"
            " than the day's overshoot tolerance, cooling runs anyway. Leave empty for no lockout."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    "heat_lockout_outdoor_temp": {
        "label": "No heating above outdoor",
        "description": (
            "Climate Advisor does not heat while the outdoor temperature is above this. It allows"
            " heating again once it is two Celsius degrees colder. If the house gets colder than the floor by more"
            " than the day's overshoot tolerance, heating runs anyway. Must be at least two Celsius degrees above the"
            " cooling lockout. Leave empty for no lockout."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    "heating_system": {
        "label": "Heating system",
        "description": (
            "What heats this zone. Choose it yourself; Climate Advisor never guesses. Forced air (warm air blown"
            " through ducts and vents: furnace or heat pump) is the default and changes nothing. For radiators or"
            " underfloor heating, Climate Advisor starts learning a model of how slowly your heat reaches the"
            " room, in the background, and shows how well it predicts on the Debug tab. You can then choose it as the"
            " prediction engine; until you do, nothing changes in how the house is controlled."
            " Single room heater is for one heater without ducts, such as a gas wall heater, a pellet stove with a"
            " thermostat or an electric heater; Climate Advisor learns it the same way."
        ),
        "category": "core",
        "default": DEFAULT_HEATING_SYSTEM,
    },
    # Issue #1987 (alpha): the main thermostat's real output, read only
    "heating_output_entity": {
        "label": "Heating Output, alpha",
        "description": (
            "Optional, early test feature. A number or sensor from 0 to 100 that says how hard the heating works, for "
            "a boiler or heat pump that adjusts its power (for example its modulation level). Climate Advisor then "
            "learns the house from the real output instead of counting every heating minute as full power. While it "
            "cannot be read, heating time is left out of the learning. It applies to the main thermostat and changes "
            "no control; forecasts still picture the heating as fully on or off. Leave it empty for heating that is "
            "simply on or off."
        ),
        "category": "core",
    },
    "second_climate_entity": {
        "label": "Extra thermostat",
        "description": (
            "Another thermostat that heats or cools the same space, for example a heat-pump split next to a"
            " boiler with radiators. Climate Advisor then adds a Heat source selector to choose which one runs."
            " Leave empty for one thermostat."
        ),
        "category": "core",
        "no_default": True,
    },
    "second_heating_system": {
        "label": "Extra heating system",
        "description": (
            "What the second thermostat heats with. The Heating system above belongs to the main thermostat."
        ),
        "category": "core",
        "default": DEFAULT_HEATING_SYSTEM,
    },
    "away_strategy_main": {  # Issue #1985
        "label": "Main thermostat when away",
        "description": (
            "What the main thermostat does while nobody is home. Away temperatures: as before. Off: turned off "
            "while away (or only on vacation); if no other thermostat can heat or cool, it is kept at your lowest "
            "or highest safe temperature instead, so the house stays protected even if Wi-Fi or Home Assistant is "
            "down. An open door or window still turns heating off, even below the lowest safe temperature. The "
            "safe temperatures are set under Temperature Setpoints; a blank one uses the Vacation temperature. "
            "Applies at once. Completely off: never started while nobody is home, not even as a backup or past a "
            "safe temperature, so pipes can freeze in winter and the house can overheat in summer. It ends when "
            "someone is home or an arrival window begins. Off, restarts past a safe temperature: really off, and "
            "started again only when the room passes your lowest or highest safe temperature. That needs Home "
            "Assistant: if it or Wi-Fi is down, nothing protects the home from freezing or overheating. If a heat "
            "pump keeps starting and stopping while you are away, choose an option that restarts past a safe "
            "temperature."
        ),
        "category": "occupancy",
        "default": "setback",
    },
    "away_strategy_second": {  # Issue #1985
        "label": "Extra thermostat when away",
        "description": (
            "The same for the extra thermostat. Example: the boiler Off, the heat pump keeping the Away "
            "temperatures; if the heat pump stops responding, the boiler starts only below the lowest safe "
            "temperature. Applies at once."
        ),
        "category": "occupancy",
        "default": "setback",
    },
    "heat_source": {
        "label": "Heat source",
        "description": (
            "Which thermostat heats and cools: Main, Second or Both. Your automations can also set it with the"
            " Heat source entity. Applies at once."
        ),
        "category": "core",
        "default": "main",
    },
    CONF_BACKUP_TAKEOVER: {
        "label": "Backup takeover",
        "description": (
            "What happens when the thermostat in use stops responding. Right away: the other one takes over once the"
            " delay has passed. Only if too cold or hot: it takes over only if the room goes past the heating or"
            " cooling temperature in force by the margin. Never, just notify: you get a notice and the other one"
            " stays off. Whatever you pick, it still takes over if the room passes your lowest or highest safe"
            " temperature. Applies at once."
        ),
        "category": "core",
        "default": DEFAULT_BACKUP_TAKEOVER,
    },
    CONF_BACKUP_TAKEOVER_MARGIN_F: {
        "label": "Backup takeover margin",
        "description": (
            "Used with Only if too cold or hot: how far past the heating or cooling temperature in force the room may"
            " go before the other thermostat takes over. Applies at once."
        ),
        "category": "core",
        "display_transform": "temp_delta",
        "default": DEFAULT_BACKUP_TAKEOVER_MARGIN_F,
    },
    "backup_takeover_delay_seconds": {
        "label": "Backup takeover delay",
        "time_unit": "min",
        "description": (
            "How long the thermostat in use must stay unresponsive before the other one takes over, also after a"
            " restart. A short Wi-Fi drop then changes nothing. Applies at once."
        ),
        "category": "core",
        "display_transform": "seconds_to_minutes",
        "default": DEFAULT_BACKUP_TAKEOVER_DELAY_SECONDS,
    },
    CONF_SWITCH_BACK_DELAY: {
        "label": "Wait before switching back",
        "time_unit": "min",
        "description": (
            "After the other thermostat has taken over: how long the first one must respond without a break before it"
            " gets its job back. If it drops out again, the wait starts over. The other one keeps the house comfortable"
            " meanwhile. 0 switches back at once. Applies at once."
        ),
        "category": "core",
        "display_transform": "seconds_to_minutes",
        "default": DEFAULT_SWITCH_BACK_DELAY_SECONDS,
    },
    "hvac_season": {
        "label": "Heating and cooling allowed",
        "description": (
            "Which the thermostat may use. Your choice stays until you change it; it doesn't follow the calendar."
            " Heating only (for example in winter): Climate Advisor never switches to cooling and suggests windows"
            " or blinds on warm days instead. Cooling only is the reverse. If the house goes far past its comfort"
            " range, Climate Advisor still uses the blocked one until the house is back in range."
        ),
        "category": "setpoints",
    },
    "notify_service": {
        "label": "Notification Service",
        "description": "The HA notify service used for alerts and briefings (e.g., notify.mobile_app).",
        "category": "core",
    },
    CONF_TEMP_UNIT: {
        "label": "Temperature Unit",
        "description": (
            "Whether setpoints and displayed temperatures use Fahrenheit or Celsius. "
            "Setpoints are stored internally in Fahrenheit; changing this unit affects "
            "how they are displayed and entered in the UI."
        ),
        "category": "core",
    },
    "outdoor_temp_source": {
        "label": "Outdoor Temperature Source",
        "description": (
            "Where outdoor temperature is read from:"
            " the weather service, a dedicated sensor, or an input_number helper. The Settings value also"
            " names the selected sensor, and says so when it has failed and the weather service is in use instead."
        ),
        "category": "sensors",
        "display_transform": "temp_source_label",
    },
    "indoor_temp_source": {
        "label": "Indoor Temperature Source",
        "description": (
            "Where indoor temperature is read from:"
            " the thermostat's built-in sensor, a dedicated sensor, or an input_number helper."
        ),
        "category": "sensors",
        "display_transform": "temp_source_label",
    },
    CONF_MAIN_SENSOR_LOCATION: {
        "label": "Main Sensor Location",
        "description": (
            "Where your main indoor sensor is. 'At the thermostat' (default): it is the thermostat's own sensor, so"
            " the thermostat brings the room to the comfort temperature by itself. 'Away from the thermostat': a"
            " separate sensor or averaging helper elsewhere in the room; Climate Advisor then nudges the thermostat's"
            " setpoint in small steps all day until that sensor reaches the comfort range. Only applies when the"
            " indoor source is a dedicated sensor or helper."
        ),
        "category": "sensors",
        "default": DEFAULT_MAIN_SENSOR_LOCATION,
    },
    CONF_SECOND_MAIN_SENSOR_LOCATION: {
        "label": "Extra Thermostat Sensor Location",
        "description": (
            "Main Sensor Location for the extra thermostat. 'At the thermostat' (default): the main indoor sensor is"
            " the extra thermostat's own sensor. 'Away from the thermostat': while the extra thermostat runs, Climate"
            " Advisor nudges its setpoint in small steps until the main sensor reaches the comfort range. Only applies"
            " when the indoor source is a dedicated sensor or helper and an extra thermostat is saved."
        ),
        "category": "sensors",
        "default": DEFAULT_MAIN_SENSOR_LOCATION,
    },
    "thermostat_companion_sensor": {
        "label": "Thermostat Finer Sensor",
        "description": (
            "Many thermostats report the room temperature in whole degrees on the main entity while the same device"
            " also has a finer temperature sensor. 'Auto' (default) uses that finer sensor for comfort decisions once"
            " it has proven to be the same reading at finer resolution (within 1 degree F of the thermostat's reading"
            " and showing fractions while the thermostat shows whole degrees), and falls back to the thermostat's own"
            " reading whenever it is missing, unavailable, stale or disagrees. Only applies when the indoor source is"
            " the thermostat's built-in sensor. 'Off' always uses the thermostat's own reading."
        ),
        "category": "sensors",
        "default": DEFAULT_THERMOSTAT_COMPANION_SENSOR,
    },
    "thermostat_recalibration_guard": {
        "label": "Recalibration Guard",
        "description": (
            "Some thermostats report a reading several degrees too high for up to about 40 minutes after the furnace"
            " shuts itself off (its high-limit safety trips) while the room is still below the setpoint. When on"
            " (default), Climate Advisor spots the jump, logs a warning, shows a Repairs notice you can ignore, keeps"
            " those readings out of what it learns about the house, and reads the room from your sleep sensor or"
            " dedicated indoor sensor until the thermostat settles. Only applies when the indoor source is the"
            " thermostat's built-in sensor. Off ignores the jump."
        ),
        "category": "sensors",
        "default": DEFAULT_THERMOSTAT_RECAL_GUARD,
    },
    "sleep_indoor_temp_entity": {
        "label": "Sleep Indoor Temp Sensor",
        "description": (
            "Optional bedroom sensor used for comfort and automation decisions while your sleep"
            " schedule is active (the thermal model always uses the primary sensor). Falls back"
            " to the primary sensor if unavailable. Leave blank to disable."
        ),
        "category": "sensors",
    },
    CONF_FIREPLACE_ENTITY: {
        "label": "Fireplace On Signal",
        "description": (
            "Optional. A switch, helper toggle or binary sensor that is on while your fireplace or wood stove burns."
            " While it is on, the house is not cooled; heating can also hold at the Away temperature (an option"
            " below). For plug power or a temperature rule, make a template binary sensor and choose it here."
        ),
        "sensitive": False,
        "category": "sensors",
    },
    CONF_FIREPLACE_ROOM_SENSOR: {
        "label": "Fireplace Room Sensor",
        "description": (
            "Optional temperature sensor in the fireplace room. With it, the furnace blower spreads the fire's heat"
            " while that room is well above the main sensor, and the heat notices read that room."
        ),
        "sensitive": False,
        "category": "sensors",
    },
    CONF_FIREPLACE_OFF_WHEN_AWAY: {
        "label": "Turn Fireplace Off When Away",
        "description": (
            "When everyone leaves, turn the fireplace off and tell you. Works when the signal is a switch or a"
            " helper toggle. On by default."
        ),
        "sensitive": False,
        "category": "sensors",
    },
    CONF_FIREPLACE_BLOWER_CIRCULATION: {
        "label": "Blower Spreads Fire Heat",
        "description": (
            "Run the furnace blower to spread the fire's heat while the fireplace room is well above the main sensor."
            " Needs a Fireplace Room Sensor and forced-air heating. Turn it off if the blower makes the room feel"
            " cooler; the whole-house fan still stays off while the fire burns. On by default."
        ),
        "sensitive": False,
        "category": "sensors",
    },
    CONF_FIREPLACE_HEAT_HOLD: {
        "label": "Fire Holds Heating at Away",
        "description": (
            "While the fire burns and someone is home, keep heating at the Away temperature and let the fire warm the"
            " house. Off: heating follows your comfort range as usual. Either way the house is not cooled while the"
            " fire burns. Off by default."
        ),
        "sensitive": False,
        "category": "sensors",
    },
    # Issue #1587 (Release 5, step 1): zone settings for rooms and blower balancing (Configure > Rooms > Room
    # settings). Stored now; later releases act on them.
    CONF_ROOM_IDLE_MARGIN_F: {
        "label": "Empty Room Margin",
        "description": (
            "How far past its own target a room that is not in use may drift before Climate Advisor counts it, so an"
            " empty guest room is not chased but never gets too cold or too hot."
        ),
        "category": "sensors",
        "display_transform": "temp_delta",
    },
    CONF_BLOWER_BALANCE_LEARNING: {
        "label": "Blower Balancing Learning",
        "description": (
            "Learn whether running the furnace blower on its own brings the rooms closer to their targets, with short"
            " test runs while the home is away, and publish the result for your own automations. Forced-air zones"
            " with rooms only. On by default."
        ),
        "category": "sensors",
    },
    CONF_BLOWER_BALANCE_RUNS: {
        "label": "Blower Balancing Runs",
        "description": (
            "Let Climate Advisor run the furnace blower when the rooms drift apart and its learning says the blower"
            " helps. Turn it off to keep only the learning for your own automations. On by default."
        ),
        "category": "sensors",
    },
    CONF_BLOWER_BALANCE_START_SPREAD_F: {
        "label": "Blower Balancing Start",
        "description": (
            "How far the rooms must be from their targets, on average, before a blower balancing run starts."
        ),
        "category": "sensors",
        "display_transform": "temp_delta",
    },
    CONF_BLOWER_TRIALS_WHEN_HOME: {
        "label": "Blower Tests While Home",
        "description": (
            "Also allow the blower test runs while people are home, for homes that are rarely empty. Off by default,"
            " so tests run only while the home is away."
        ),
        "category": "sensors",
    },
    CONF_INDOOR_HUMIDITY_ENTITY: {
        "label": "Indoor Humidity Sensor",
        "description": (
            "The humidity sensor in the room Climate Advisor reads by day, shown on the Status chart with how warm the"
            " room feels. Chart only: no heating or cooling decision uses it. Leave blank to detect automatically."
        ),
        "category": "sensors",
    },
    CONF_SLEEP_INDOOR_HUMIDITY_ENTITY: {
        "label": "Sleep Humidity Sensor",
        "description": (
            "The humidity sensor in the bedroom, shown on the Status chart while your sleep schedule is active."
            " Chart only: no heating or cooling decision uses it. Leave blank to detect automatically."
        ),
        "category": "sensors",
    },
    CONF_OUTDOOR_HUMIDITY_ENTITY: {
        "label": "Outdoor Humidity Sensor",
        "description": (
            "The outdoor humidity sensor shown on the Status chart with how warm or cold it feels outside."
            " Chart only: no heating or cooling decision uses it. Leave blank to detect automatically."
        ),
        "category": "sensors",
    },
    CONF_SUNLIGHT_FORECAST_ENTITY: {
        "label": "Sunlight Forecast Sensor",
        "description": (
            "Optional: a sensor that lists the sunlight expected in the coming hours, in W/m²."
            " Climate Advisor learns your home with and without it, and uses it for the indoor forecast only where it"
            " is more accurate. Leave blank to use the sun's height alone."
        ),
        "category": "sensors",
    },
    "door_window_sensors": {
        "label": "Door/Window Sensors",
        "description": (
            "Binary sensors that detect open doors and windows."
            " When open past the debounce period, HVAC pauses to avoid wasting energy."
        ),
        "category": "sensors",
    },
    "sensor_polarity_inverted": {
        "label": "Invert Sensor Polarity",
        "description": (
            "Enable if your sensors report 'off' when open (some reed switches work this way)."
            " Incorrect polarity means HVAC pauses when doors are closed."
        ),
        "category": "sensors",
    },
    "sensor_debounce_seconds": {
        "label": "Sensor Debounce Delay",
        "time_unit": "min",
        "description": (
            "How long a door/window sensor's state must hold steady before Climate Advisor acts on"
            " it — pausing/resuming HVAC, or engaging/exiting natural-ventilation fan control"
            " (whole-house fan or HVAC fan). Applies to every controlled device, not just HVAC."
            " Short values react faster but are more exposed to quick trips through a door or a"
            " flaky sensor bounce; longer values are steadier but slower to respond to a genuine change."
        ),
        "category": "sensors",
        "display_transform": "seconds_to_minutes",
        "default": DEFAULT_SENSOR_DEBOUNCE_SECONDS,
    },
    "manual_grace_seconds": {
        "label": "Manual Change Pause",
        "time_unit": "min",
        "description": (
            "After you manually change the thermostat — either the HVAC mode or the target temperature —"
            " CA waits this many minutes before resuming automated setpoint control."
            " Also prevents re-pausing if a door/window opens during this window. Default: 30 minutes."
        ),
        "category": "sensors",
        "display_transform": "seconds_to_minutes",
        "default": DEFAULT_MANUAL_GRACE_SECONDS,
    },
    "manual_grace_notify": {
        "label": "Push: Manual Grace Expired",
        "description": "Push notification when manual grace expires and normal behavior resumes.",
        "category": "notifications",
    },
    "automation_grace_seconds": {
        "label": "Automated Change Cooldown",
        "time_unit": "min",
        "description": (
            "After Climate Advisor resumes HVAC (all doors/windows closed),"
            " this grace window prevents immediate re-pausing if a door opens briefly."
        ),
        "category": "sensors",
        "display_transform": "seconds_to_minutes",
        "default": DEFAULT_AUTOMATION_GRACE_SECONDS,
    },
    "automation_grace_notify": {
        "label": "Push: Automation Grace Expired",
        "description": "Send a push notification when the automation grace period expires.",
        "category": "notifications",
    },
    "override_confirm_seconds": {
        "label": "Override Confirmation Delay",
        "time_unit": "min",
        "description": (
            "Time between system changes and confirmation of manual override."
            " When a change looks like a manual override, Climate Advisor waits this long before formally accepting it."
            " Transient events (thermostat restart, fan cycle) that resolve within the window are ignored."
            " Set to 0 to confirm overrides immediately."
        ),
        "category": "sensors",
        "display_transform": "seconds_to_minutes",
        "default": DEFAULT_OVERRIDE_CONFIRM_SECONDS,
    },
    "fan_mode": {
        "label": "Fan Control Mode",
        "description": (
            "Controls how fans assist ventilation. 'Whole house fan' controls a dedicated entity."
            " 'HVAC fan' uses the thermostat fan mode."
            " Fan activates during economizer maintain phase."
        ),
        "category": "fan",
    },
    "hvac_fan_restrict_mode": {
        "label": "HVAC Fan Restriction",
        "description": (
            "Restricts when the HVAC fan (thermostat blower circulation) is allowed to run,"
            " based on which HVAC mode last ran. Does not affect the whole-house fan."
            " 'Heat only' blocks the HVAC fan while the thermostat is in cool mode, or off"
            " within 2 hours of a cooling cycle while the house is humid — avoids raising humidity by re-evaporating"
            " condensate off wet coils, useful in humid climates. 'Cool only' is the symmetric"
            " restriction. 'Both' (default) applies no restriction — current behavior."
        ),
        "category": "fan",
        "default": DEFAULT_HVAC_FAN_RESTRICT_MODE,
    },
    "nat_vent_soft_start_enabled": {
        "label": "Nat-Vent Soft-Start",
        "description": (
            "When enabled, the whole-house fan may start at outdoor/indoor temperature parity"
            " (not waiting for outdoor to be measurably cooler) once today's outdoor temperature"
            " is confirmed past its peak and declining — for air movement and attic/thermal-mass"
            " purge, not bulk cooling. On by default; disable if you only want the fan to run"
            " once outdoor is measurably cooler than indoor. On humid nights the Humid-Air Guard keeps it from"
            " starting."
        ),
        "category": "fan",
    },
    "fan_entity": {
        "label": "Fan Entity",
        "description": (
            "The fan, switch or on/off helper (input_boolean) Climate Advisor turns on and off for whole-house"
            " ventilation. A helper lets your own automation run any fan. Only used when fan mode is 'whole_house_fan'."
        ),
        "category": "fan",
    },
    "fan_remote_entity": {
        "label": "Fan RF Remote Event Entity",
        "description": (
            "Optional event entity (e.g. from the gunkl/quietcool-house-fan ESPHome firmware) that"
            " fires when the physical RF wall remote is pressed. When set, a remote timer selection"
            " (1/2/4/8/12 hours) sets the duration of the fan manual-override grace period, so CA"
            " honors the user's chosen runtime instead of the configured default. Leave blank to"
            " disable — no subscription is created and behavior is unchanged."
        ),
        "sensitive": False,
        "category": "fan",
    },
    "fan_state_entity": {
        "label": "Fan State Entity",
        "description": (
            "Optional separate sensor entity to read the actual physical state of the whole-house fan."
            " Use when the fan has a dedicated control entity and a separate state sensor (WHF dual-entity)."
            " If left blank, the Fan Entity is used for both control and state."
        ),
        "sensitive": False,
        "category": "fan",
    },
    "fan_state_feedback": {
        "label": "Fan State Feedback Reliable",
        "description": (
            "Turn ON if your fan entity or state sensor reports actual motor state "
            "(not just the last command sent). Leave OFF if you're not sure — CA will "
            "command the fan to the desired state on every cycle without reading back "
            "the entity state. Physical wall-switch overrides are undetectable when OFF."
        ),
        "category": "fan",
        "sensitive": False,
        "default": False,
    },
    "humid_air_guard_enabled": {
        "label": "Humid-Air Guard",
        "description": (
            "When on, the whole-house fan and natural ventilation do not start while the outdoor air is too "
            "humid: its dew point is at or above the ceiling, or the outdoor air is humid and clearly wetter than "
            "the house. A running session is not stopped. Without an outdoor humidity reading nothing changes. On "
            "by default."
        ),
        "category": "fan",
    },
    "humid_air_guard_ceiling_f": {
        "label": "Humid-Air Dew Point Ceiling",
        "description": (
            "Outdoor dew point at or above which the Humid-Air Guard never starts the fan, whatever the house's "
            "humidity. Lower blocks more nights. The guard releases just below it."
        ),
        "category": "fan",
        "display_transform": "temp_abs",
    },
    "outdoor_air_block_entity": {
        "label": "Outdoor Air Not Suitable",
        "description": (
            "Optional. An on/off entity (binary sensor, helper toggle or switch) that is on while the outdoor air is"
            " not suitable, for example poor air quality, high pollen or smoke. While it is on, Climate Advisor does"
            " not suggest opening windows and does not start window cooling or the fan for outdoor air; a fan or"
            " window-cooling session it started is stopped. A fan you started yourself is left alone. Make a"
            " template binary sensor to set your own limit."
        ),
        "sensitive": False,
        "category": "fan",
    },
    # Issue #1914: the mechanical ventilator (ERV / HRV), read only, never commanded
    "ventilation_entity": {
        "label": "Ventilator Running",
        "description": (
            "Optional. An on/off entity (binary sensor, switch, helper toggle or fan) that is on while your ERV "
            "or HRV runs through its heat-recovery core. Climate Advisor never turns it on or off. It keeps those"
            " hours out of the house's own leak rate, learns how the house gains or loses heat while the "
            "ventilator runs, and forecasts with the ventilator's usual daily pattern."
        ),
        "sensitive": False,
        "category": "fan",
    },
    "ventilation_outdoor_air_entity": {
        "label": "Ventilator Outdoor-Air Mode",
        "description": (
            "Optional. An on/off entity that is on while outdoor air comes in without heat recovery and the "
            "windows are shut: ERV or HRV bypass, a fresh-air damper or a supply fan. It counts even with no "
            "ventilator entity set. Climate Advisor learns a separate rate for these hours and never turns it on "
            "or off."
        ),
        "sensitive": False,
        "category": "fan",
    },
    "ventilation_level_entity": {
        "label": "Ventilator Level",
        "description": (
            "Optional. A number or sensor from 0 to 100 (fan speed or percent) for a multi-speed ventilator. Both"
            " modes are scaled by it. When it is not set or cannot be read, a running ventilator counts as full."
        ),
        "sensitive": False,
        "category": "fan",
    },
    "fan_min_runtime_per_hour": {
        "label": "Fan Minimum Runtime Per Hour",
        "description": (
            "Minutes of fan runtime per hour (0 = disabled, 60 = always on)."
            " Activates the fan for the specified duration each hour for air"
            " circulation. The cycle start time is offset from the clock hour"
            " based on when HA started."
        ),
        "category": "fan",
        "default": DEFAULT_FAN_MIN_RUNTIME_PER_HOUR,
    },
    "home_toggle_entity": {
        "label": "Home/Away Toggle",
        "description": (
            "An entity that indicates whether someone is home. ON = home, OFF = away."
            " Climate Advisor applies setback temperatures when away."
        ),
        "category": "occupancy",
    },
    "home_toggle_invert": {
        "label": "Invert Home Toggle",
        "description": "Enable if your toggle reports ON when you're away and OFF when you're home.",
        "category": "occupancy",
    },
    "vacation_toggle_entity": {
        "label": "Vacation Mode Toggle",
        "description": (
            "An entity that indicates vacation mode."
            " When active, Climate Advisor applies a deeper temperature setback for extended energy savings."
        ),
        "category": "occupancy",
    },
    "vacation_toggle_invert": {
        "label": "Invert Vacation Toggle",
        "description": "Enable if your toggle reports ON when you're NOT on vacation.",
        "category": "occupancy",
    },
    "guest_toggle_entity": {
        "label": "Guest Mode Toggle",
        "description": (
            "An entity that indicates guests are present."
            " Overrides vacation and away modes — the house stays at comfort temperature while guests are visiting."
        ),
        "category": "occupancy",
    },
    "guest_toggle_invert": {
        "label": "Invert Guest Toggle",
        "description": "Enable if your toggle reports ON when guests are NOT present.",
        "category": "occupancy",
    },
    "welcome_home_debounce_seconds": {
        "label": "Welcome Home Quiet Period",
        "time_unit": "min",
        "description": (
            "Minimum time between welcome home notifications. If someone leaves and returns"
            " within this window, the notification is suppressed. Set to 0 to always notify."
        ),
        "category": "occupancy",
        "display_transform": "seconds_to_minutes",
        "default": DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS,
    },
    "wake_time": {
        "label": "Wake-up Time",
        "description": (
            "When morning comfort temperatures are restored."
            " Earlier times mean the house is comfortable when you get up but use more energy overnight."
        ),
        "category": "schedule",
    },
    "sleep_time": {
        "label": "Bedtime",
        "description": (
            "When bedtime temperatures take effect. The system transitions to your sleep temperatures at this time."
        ),
        "category": "schedule",
    },
    CONF_LINKED_MAIN_ZONE: {  # Issue #1986
        "label": "Main Zone",
        "description": (
            "The zone that also heats or cools this room. This room keeps its own temperatures, schedule and "
            "learning, and learns its own device apart from the main zone's warmth."
        ),
        "category": "linked",
    },
    CONF_LINKED_FOLLOW_OCCUPANCY: {
        "label": "Follow Home and Away",
        "description": (
            "On: this room uses the main zone's Home/Away, Vacation and Guest toggles. If the main zone has "
            "none, this room's own stay in use."
        ),
        "category": "linked",
        "default": True,
    },
    CONF_LINKED_FOLLOW_HIGH_COST: {
        "label": "Follow High-Cost Hours",
        "description": (
            "On: this room uses the main zone's TOU schedules. If the main zone has none, this room's own stay in use."
        ),
        "category": "linked",
        "default": True,
    },
    CONF_LINKED_HEATING_ORDER: {
        "label": "Heating Order",
        "description": (
            "Who heats first when this room and the main zone both need heat. The one that waits stays a "
            "little cooler than its target, and joins in if it is still cool after an hour. Only used while "
            "House Heating on the main zone is Each zone by its own order. Applies at once."
        ),
        "category": "linked",
        "default": "together",
    },
    CONF_LINKED_COOLING_ORDER: {
        "label": "Cooling Order",
        "description": (
            "Who cools first when this room and the main zone both need cooling. The one that waits stays a "
            "little warmer than its target, and joins in if it is still warm after an hour. Applies at once."
        ),
        "category": "linked",
        "default": "together",
    },
    CONF_LINKED_TURNS_WHEN_HOME: {
        "label": "Test Each Heater While Home",
        "description": (
            "Climate Advisor sometimes tests each heater or cooler on its own for about an hour, to learn what "
            "each one does, while the other zone waits. Off: only while nobody is home, which on ordinary days "
            "usually means no tests. On: also while you are home and awake, up to 4 times a day. Learning this "
            "way may take a very long time and only helps in some homes, mostly heat pumps in mild weather. The"
            " main zone may be too cool slightly more often."
        ),
        "category": "linked",
        "default": False,
    },
    CONF_LINKED_HOUSE_HEATING: {
        "label": "House Heating",
        "description": (
            "Each zone by its own order: every zone heats for itself, and who goes first is set on each room. "
            "Main zone heats the house: the rooms' own heaters stay off. Rooms heat themselves: the main "
            "equipment stays off, so spaces without their own heater get cooler. Whatever you choose, a zone "
            "still heats at its lowest safe temperature. Cooling does not change. Applies at once."
        ),
        "category": "linked",
        "default": "each_zone",
    },
    CONF_AWAKE_SCHEDULE_ENTITY: {  # Issue #2008
        "label": "Awake Schedule",
        "description": (
            "A Home Assistant schedule with the hours your household is awake. While one is set, it replaces the "
            "Wake-up Time and Bedtime, which are turned off. Hours left empty are night, with your sleep temperatures."
        ),
        "category": "schedule",
    },
    CONF_AWAY_DELAY_MINUTES: {
        "label": "Delay After Leaving",
        "description": (
            "Minutes to wait after everyone leaves before the Away temperatures, or Off, start. Coming back sooner "
            "changes nothing. Vacation starts at once. A new value counts from the next time everyone leaves."
        ),
        "category": "occupancy",
    },
    CONF_ARRIVAL_GRACE_MINUTES: {
        "label": "Arrival Window Grace",
        "description": (
            "Minutes to keep the house comfortable after an arrival window ends with nobody home. Then it goes back "
            "to the Away or Vacation temperatures."
        ),
        "category": "occupancy",
    },
    CONF_AWAKE_START_EARLY: {
        "label": "Start Early for Wake-up",
        "description": (
            "Off: heating or cooling starts at the wake-up time. On: it starts ahead, so the house is at your "
            "comfort temperature when you wake up."
        ),
        "category": "schedule",
    },
    "sleep_heat": {
        "label": "Sleep Heating Temperature",
        "description": (
            "Target temperature during sleep hours when you are home."
            " Independent from your away setback — use this to stay warmer at night"
            " than when you leave the house."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    "sleep_cool": {
        "label": "Sleep Cooling Temperature",
        "description": (
            "Target temperature during sleep hours when you are home."
            " Independent from your away setback — use this to stay cooler at night"
            " than when you leave the house."
        ),
        "category": "setpoints",
        "display_transform": "temp_abs",
    },
    "briefing_time": {
        "label": "Daily Briefing Time",
        "description": (
            "When the daily climate briefing is generated and sent."
            " Should be before wake_time so you see it when you get up."
        ),
        "category": "schedule",
    },
    "primary_engine": {
        "label": "Prediction engine",
        "description": (
            "Which prediction engine Climate Advisor uses: Standard model (v4) (default, a per-sensor model"
            " learned from your house) or v3 (the established model). It times pre-heat and pre-cool, the ceiling"
            " guard and the window-close time, and it is the main line on the Status chart and the"
            " Next 24 hours plan. While it is still learning, those decisions use their default behaviour (never the"
            " other engine) and the chart shows the schedule estimate. The Radiator / underfloor model appears here"
            " once Heating system (under Equipment) is set to radiators or underfloor. The same goes for a"
            " single room heater."
        ),
        "category": "advanced",
        "default": DEFAULT_PRIMARY_ENGINE,
    },
    "shadow_engine": {
        "label": "Comparison engine",
        "description": (
            "An optional second engine drawn as a comparison line next to the main prediction. It must differ from"
            " the prediction engine. Only the prediction engine and the comparison engine run; any other engine is"
            " switched off. The Radiator / underfloor model appears here once Heating system (under Equipment) is set"
            " to radiators or underfloor. The same goes for a single room heater."
        ),
        "category": "advanced",
        "default": DEFAULT_SHADOW_ENGINE,
    },
    "learning_enabled": {
        "label": "Enable Learning & Suggestions",
        "description": (
            "When on, Climate Advisor learns how your house heats and cools (every thermal model: v3, "
            "Standard model (v4), the heating and cooling cycle model and the radiator model) and how accurate the "
            "forecast is. When off, all of that stops: the models keep the values they have and keep "
            "predicting, and forecast bias correction is not applied. To "
            "pause only the thermal learning for a while, use the Thermal learning switch."
        ),
        "category": "advanced",
    },
    "weather_bias_enabled": {
        "category": "advanced",
        "label": "Weather Forecast Bias Correction",
        "description": (
            "Apply a location-specific correction to tomorrow's forecast based on observed forecast accuracy."
        ),
    },
    "default_tou_lead_minutes": {
        "label": "TOU Pre-conditioning Lead Time",
        "time_unit": "min",
        "description": (
            "How long before a scheduled high-cost period the system starts pre-conditioning,"
            " used until enough heat/cool cycles are observed to compute your home's actual rate."
        ),
        "category": "advanced",
    },
    "energy_rate": {
        "label": "Energy Rate",
        "description": (
            "What a kilowatt-hour costs you, in your own currency. Optional: with the heating and cooling"
            " power below it lets the Analysis tab estimate each day's cost. Left blank, no cost is shown."
        ),
        "category": "advanced",
        "no_default": True,
    },
    "heat_power_kw": {
        "label": "Heating Power",
        "description": (
            "Average electrical power your heating draws while it runs (in kW; check the nameplate or a smart plug)."
            " Optional: used with the energy rate to estimate daily cost. Left blank, no cost is shown."
        ),
        "category": "advanced",
        "no_default": True,
    },
    "cool_power_kw": {
        "label": "Cooling Power",
        "description": (
            "Average electrical power your cooling draws while it runs (in kW; check the nameplate or a smart plug)."
            " Optional: used with the energy rate to estimate daily cost. Left blank, no cost is shown."
        ),
        "category": "advanced",
        "no_default": True,
    },
    "comfort_mode_switch_min_interval_s": {
        "label": "Heat/Cool Switch Interval",
        "time_unit": "s",
        "description": (
            "Minimum wait between routine heat/cool switches, to prevent rapid back-and-forth. A real breach"
            " (indoor temp actually past a comfort edge) ignores this wait and switches immediately."
        ),
        "category": "advanced",
    },
    "comfort_deadband_hot_f": {
        "label": "Hot Day Overshoot Tolerance",
        "description": (
            "On a hot day: how many degrees past a comfort edge the house may go, right after the opposite"
            " mode ran (within the Recent Run Window), before the opposite mode is switched on. On a hot day"
            " this applies to switching to heating (the cooling side is never delayed). Going further than"
            " this switches at once. This is a tolerance, not the distance at which an edge is pre-armed (that"
            " is fixed at 2 degrees, or a third of your comfort range if smaller)."
        ),
        "category": "advanced",
        "display_transform": "temp_delta",
    },
    "comfort_deadband_warm_f": {
        "label": "Warm Day Overshoot Tolerance",
        "description": (
            "On a warm day: how many degrees past a comfort edge the house may go, right after the opposite"
            " mode ran (within the Recent Run Window), before the opposite mode is switched on. On a warm day"
            " this applies to switching to heating (the cooling side is never delayed). Going further than"
            " this switches at once. This is a tolerance, not the distance at which an edge is pre-armed (that"
            " is fixed at 2 degrees, or a third of your comfort range if smaller)."
        ),
        "category": "advanced",
        "display_transform": "temp_delta",
    },
    "comfort_deadband_mild_f": {
        "label": "Mild Day Overshoot Tolerance",
        "description": (
            "On a mild or off-classified day: how many degrees past a comfort edge the house may go, right"
            " after the opposite mode ran (within the Recent Run Window), before the opposite mode is switched"
            " on. Mild days have no favored side, so this applies to both heat and cool. Going further than"
            " this switches at once. This is a tolerance, not the distance at which an edge is pre-armed (that"
            " is fixed at 2 degrees, or a third of your comfort range if smaller)."
        ),
        "category": "advanced",
        "display_transform": "temp_delta",
    },
    "comfort_deadband_cool_f": {
        "label": "Cool Day Overshoot Tolerance",
        "description": (
            "On a cool day: how many degrees past a comfort edge the house may go, right after the opposite"
            " mode ran (within the Recent Run Window), before the opposite mode is switched on. On a cool day"
            " this applies to switching to cooling (the heating side is never delayed). Going further than"
            " this switches at once. This is a tolerance, not the distance at which an edge is pre-armed (that"
            " is fixed at 2 degrees, or a third of your comfort range if smaller)."
        ),
        "category": "advanced",
        "display_transform": "temp_delta",
    },
    "comfort_deadband_cold_f": {
        "label": "Cold Day Overshoot Tolerance",
        "description": (
            "On a cold day: how many degrees past a comfort edge the house may go, right after the opposite"
            " mode ran (within the Recent Run Window), before the opposite mode is switched on. On a cold day"
            " this applies to switching to cooling (the heating side is never delayed). Going further than"
            " this switches at once. This is a tolerance, not the distance at which an edge is pre-armed (that"
            " is fixed at 2 degrees, or a third of your comfort range if smaller)."
        ),
        "category": "advanced",
        "display_transform": "temp_delta",
    },
    "comfort_family_recency_window_min": {
        "label": "Recent Run Window",
        "time_unit": "min",
        "description": (
            'How long the heat or cool side counts as having "recently run" (equipment that actually ran,'
            " or a time-of-use, predicted-ceiling or you-initiated mode change; not every Climate Advisor"
            " write). Used by the overshoot tolerance above (a small overshoot inside"
            " this window does not flip the thermostat to the opposite mode) and by the predicted-temperature"
            " ceiling guard (which waits instead of acting on a predicted overshoot)."
        ),
        "category": "advanced",
    },
    "aggressive_savings": {
        "label": "Prefer savings over comfort",
        "description": (
            "When enabled, favors energy savings: the economizer skips AC-assisted cooling"
            " (ventilation only when windows open), and setbacks may be more aggressive."
            " When disabled, AC actively cools to comfort when outdoor temps drop."
        ),
        "category": "advanced",
    },
    "humid_overcool_enabled": {
        "label": "Humid Overcool",
        "description": (
            "When on, on a muggy day Climate Advisor lets the AC run a little longer to dry the air: while the AC"
            " is cooling and the house's dew point is 60 Fahrenheit (15.6 Celsius) or more, the thermostat is set"
            " one Fahrenheit degree below your cool temperature, two after 30 minutes if it is still humid, for at"
            " most 60 minutes per humid spell (back-to-back runs share it). The room ends about one degree cooler"
            " and drier, inside your comfort range; your temperatures do not change. Never in the sleep window,"
            " with windows open, while away, paused or during your own change. Needs a thermostat that reports"
            " when it is cooling. Off by default."
        ),
        "category": "advanced",
    },
    "emitter_overshoot_control": {
        "label": "Radiant overshoot control, alpha",
        "description": (
            "Early test feature for radiator and underfloor homes, off by default. When the heat stored in the "
            "radiators or floor would carry the room more than half a degree Fahrenheit past your temperature, the "
            "thermostat is set one degree Fahrenheit lower for a short while so the heating stops sooner; your setting "
            "comes back once the room has peaked, has fallen half a degree under it, or after 4 hours. The bedtime "
            "setback also starts a little early (three quarters of the time the room keeps warming, at most 90 "
            "minutes for radiators, 60 for underfloor), never when the room would fall more than one degree under your "
            "temperature first. Target Temperature, Heat Threshold and the heating group demand show the lowered "
            "value while it acts, also with automation off, so your own automations can follow it. Needs Heating "
            "system set to radiators or underfloor. The same goes for a single room heater."
        ),
        "category": "advanced",
    },
    "threshold_hot": {
        "label": "Hot day threshold",
        "description": (
            "Days whose forecast high is at or above this temperature are classified as Hot. Default: 85°F / 29°C."
        ),
        "category": "advanced",
        "display_transform": "temp_abs",
    },
    "threshold_warm": {
        "label": "Warm day threshold",
        "description": (
            "Days whose forecast high is at or above this temperature (but below Hot) are"
            " classified as Warm. Default: 75°F / 24°C."
        ),
        "category": "advanced",
        "display_transform": "temp_abs",
    },
    "threshold_mild": {
        "label": "Mild day threshold",
        "description": (
            "Days whose forecast high is at or above this temperature (but below Warm) are"
            " classified as Mild. Default: 60°F / 16°C."
        ),
        "category": "advanced",
        "display_transform": "temp_abs",
    },
    "threshold_cool": {
        "label": "Cool day threshold",
        "description": (
            "Days whose forecast high is at or above this temperature (but below Mild) are"
            " classified as Cool; below is Cold. Default: 45°F / 7°C."
        ),
        "category": "advanced",
        "display_transform": "temp_abs",
    },
    "briefing_notifications_enabled": {
        "label": "Daily Briefing Notifications",
        "description": (
            "On a multi-zone install, only one zone should send the scheduled daily briefing"
            " push/email — otherwise you get one copy per zone. Turn this ON for exactly one"
            " zone. Using Send briefing under Actions on the dashboard always sends, even when"
            " this is off."
        ),
        "category": "notifications",
        "sensitive": False,
        "default": True,
    },
    "push_briefing": {
        "label": "Push: Daily Briefing",
        "description": "Send a short TLDR briefing summary to your phone each morning.",
        "category": "notifications",
    },
    "push_door_window_pause": {
        "label": "Push: HVAC Paused",
        "description": "Send a push notification when HVAC is paused due to an open door or window.",
        "category": "notifications",
    },
    "push_occupancy_home": {
        "label": "Push: Welcome Home",
        "description": "Send a push notification when someone arrives home and comfort temperature is restored.",
        "category": "notifications",
    },
    "push_entity_health": {
        "label": "Push: Entity Not Found",
        "description": (
            "Send a push notification when a configured entity (thermostat, weather source,"
            " sensor, fan, toggle, or notification service) is removed or stops responding."
        ),
        "category": "notifications",
    },
    "email_briefing": {
        "label": "Email: Daily Briefing",
        "description": "Send the full daily briefing via email with complete forecast and plan details.",
        "category": "notifications",
    },
    "email_door_window_pause": {
        "label": "Email: HVAC Paused",
        "description": "Send an email when HVAC is paused due to an open door or window.",
        "category": "notifications",
    },
    "email_grace_expired": {
        "label": "Email: Grace Expired",
        "description": "Send an email when a grace period expires and normal sensor behavior resumes.",
        "category": "notifications",
    },
    "email_grace_repause": {
        "label": "Email: HVAC Re-paused",
        "description": "Email when HVAC is re-paused because a door/window is still open after grace.",
        "category": "notifications",
    },
    "email_occupancy_home": {
        "label": "Email: Welcome Home",
        "description": "Send an email when someone arrives home and comfort temperature is restored.",
        "category": "notifications",
    },
    "email_entity_health": {
        "label": "Email: Entity Not Found",
        "description": (
            "Send an email when a configured entity (thermostat, weather source, sensor,"
            " fan, toggle, or notification service) is removed or stops responding."
        ),
        "category": "notifications",
    },
    # Issue #1881: switches for notices that had none.
    "push_grace_expired": {
        "label": "Push: Grace Expired",
        "description": (
            "Send a push notification when a grace period ends. The Manual and Automation Grace Expired"
            " settings choose which grace periods notify at all."
        ),
        "category": "notifications",
    },
    "push_grace_repause": {
        "label": "Push: HVAC Re-paused",
        "description": "Send a push notification when HVAC is paused again because a door or window is still open.",
        "category": "notifications",
    },
    "push_fireplace": {
        "label": "Push: Fireplace",
        "description": (
            "Send a push notification about the fireplace: the room near or above the top of your comfort range,"
            " very hot, the fire signal lost, or the fireplace turned off. Covers every fireplace notice."
        ),
        "category": "notifications",
    },
    "email_fireplace": {
        "label": "Email: Fireplace",
        "description": "Send an email for every fireplace notice (the same notices as the push).",
        "category": "notifications",
    },
    "push_fireplace_heat": {
        "label": "Push: Fireplace Heat Alerts",
        "description": (
            "Send a push notification when the room gets too warm or very hot while the fire burns. Turn it off to stop"
            " only these alerts and keep the other fireplace notices. Needs Push: Fireplace on."
        ),
        "category": "notifications",
    },
    "email_fireplace_heat": {
        "label": "Email: Fireplace Heat Alerts",
        "description": "Send an email for the same heat alerts. Needs Email: Fireplace on.",
        "category": "notifications",
    },
    "push_hvac_output_stall": {
        "label": "Push: House Off Target",
        "description": (
            "Send a push notification when the house has been outside your comfort range for hours and"
            " heating or cooling has not run. This notice is never emailed."
        ),
        "category": "notifications",
    },
    "push_override_self_resolved": {
        "label": "Push: Brief Change Ignored",
        "description": (
            "Send a push notification when a thermostat change went back by itself within the confirmation"
            " time, so Climate Advisor did not treat it as your change."
        ),
        "category": "notifications",
    },
    "email_override_self_resolved": {
        "label": "Email: Brief Change Ignored",
        "description": "Send an email when a thermostat change went back by itself within the confirmation time.",
        "category": "notifications",
    },
    "push_indoor_blind_fan": {
        "label": "Push: Fan Without Indoor Reading",
        "description": (
            "Send a push notification when the fan runs while no indoor temperature can be read, when"
            " Climate Advisor stops it for that, and when the reading returns."
        ),
        "category": "notifications",
    },
    "email_indoor_blind_fan": {
        "label": "Email: Fan Without Indoor Reading",
        "description": "Send an email for the same fan-without-indoor-reading notices as the push.",
        "category": "notifications",
    },
    "ai_enabled": {
        "label": "Enable AI Features",
        "description": (
            "Master switch for all AI-powered features."
            " When disabled, Climate Advisor uses only its built-in coded logic."
        ),
        "category": "ai_settings",
    },
    "ai_task_entity": {
        "label": "AI Task Entity",
        "description": (
            "The Home Assistant AI Task entity that writes the investigation. Leave empty to use Home"
            " Assistant's preferred AI Task entity (Settings > System > AI). It needs a context window of"
            " at least 16k tokens and an output limit of at least 8192 tokens. Applies to all zones."
        ),
        "category": "ai_settings",
    },
    "ai_backend": {
        "label": "AI Backend",
        "description": (
            "How AI requests are sent. Home Assistant AI Task uses an AI integration in Home Assistant;"
            " Direct OpenAI-compatible endpoint calls a local server (Splash, Ollama, LM Studio) directly,"
            " with no conversation/AI integration needed. Applies to all zones."
        ),
        "category": "ai_settings",
    },
    "ai_endpoint_url": {
        "label": "Direct Endpoint Base URL",
        "description": (
            "Base URL of the OpenAI-compatible server, ending in /v1 (e.g. http://10.0.0.133:8000/v1)."
            " Used only with the Direct OpenAI-compatible endpoint backend."
        ),
        "category": "ai_settings",
    },
    "ai_endpoint_model": {
        "label": "Direct Endpoint Model",
        "description": (
            "The model id on the direct endpoint (as listed by its /v1/models), e.g. muse-glimmer-1.5-30b."
            " Used only with the Direct OpenAI-compatible endpoint backend."
        ),
        "category": "ai_settings",
    },
    "ai_endpoint_api_key": {
        "label": "Direct Endpoint API Key",
        "description": (
            "Optional key sent as a Bearer token. Leave empty for local servers that need no key."
            " Used only with the Direct OpenAI-compatible endpoint backend."
        ),
        "category": "ai_settings",
    },
    "ai_endpoint_max_tokens": {
        "label": "Direct Endpoint Max Tokens",
        "description": (
            "Maximum tokens per direct-endpoint reply. Reasoning models spend tokens thinking before"
            " answering, so keep this high (8192). Used only with the Direct OpenAI-compatible endpoint backend."
        ),
        "category": "ai_settings",
    },
    "ai_auto_requests_per_day": {
        "label": "Auto Requests Per Day",
        "description": (
            "Maximum automated/scheduled AI requests per day."
            " Limits unattended usage from features like daily plan generation."
            " Resets at midnight."
        ),
        "category": "ai_settings",
    },
    "ai_manual_requests_per_day": {
        "label": "Manual Requests Per Day",
        "description": (
            "Maximum user-triggered AI requests per day."
            " Limits on-demand usage from features like the Investigative Analysis report."
            " Resets at midnight."
        ),
        "category": "ai_settings",
    },
    "ai_investigator_enabled": {
        "label": "Enable Investigative Agent",
        "description": (
            "Enable the investigative agent, which performs deep cross-source analysis"
            " to find incongruities, data quality issues, and system errors."
            " Requires AI to be enabled and configured. Default is off."
        ),
        "category": "ai_settings",
    },
    "ai_investigator_requests_per_day": {
        "label": "Investigator Requests Per Day",
        "description": ("Maximum investigative analysis runs per day. Resets at midnight."),
        "category": "ai_settings",
    },
}

# ---------------------------------------------------------------------------
# Thermal Model Learning (Issue #61)
# ---------------------------------------------------------------------------
MIN_THERMAL_SESSION_MINUTES = 5  # ignore sessions shorter than this (was 10; Ecobee cycles 7-9 min)
MIN_THERMAL_OBSERVATIONS = 5  # min obs before model is trusted
THERMAL_MODEL_MAX_OBS = 30  # use only most recent N observations
THERMAL_K_PASSIVE_MIN = -0.5  # reject k_passive outside this range (hr⁻¹)
THERMAL_K_PASSIVE_MAX = -0.001  # upper bound: near-zero decay (extremely well-insulated house)
THERMAL_K_ACTIVE_HEAT_MIN = 0.5  # reject k_active_heat outside this range (°F/hr)
THERMAL_K_ACTIVE_HEAT_MAX = 15.0  # upper bound: physically implausible heating rate
THERMAL_K_ACTIVE_COOL_MIN = -15.0  # reject k_active_cool outside this range (°F/hr)
THERMAL_K_ACTIVE_COOL_MAX = -0.5  # upper bound (least negative): minimal cooling effect
THERMAL_MIN_R_SQUARED = 0.2  # reject observation if R² below this
THERMAL_MIN_POST_HEAT_SAMPLES = 4  # min post-heat samples to commit (Issue #130: lowered from 10, enables short cycles)
THERMAL_SAMPLE_INTERVAL_SECONDS = 60  # sampling cadence during an active HVAC run
THERMAL_MAX_ACTIVE_SAMPLES = 120  # cap on active_samples list per event
DEFAULT_TOU_LEAD_MINUTES = 45  # fallback lead time when k_active_heat/k_active_cool not yet learned (Issue #797)
# Issue #899: cap on the away/vacation TOU split-delta precondition (degrees banked below/
# above the setback edge, and degrees the band edge is temporarily widened during the TOU
# window — half the capped delta each). Also doubles as the fallback `required_delta` value
# when the home's passive thermal rate (k_passive) isn't confidently known yet — see
# scheduler.py's resolve_tou_away_vacation_phase() docstring.
TOU_SETBACK_PRECOND_MAX_DELTA_F = 6.0
# Issue #1984 (part B): a time-of-use schedule's "Lower by" (a °F difference stored on the schedule): how far a "Lower"
# high-cost period lowers heating (raises cooling). Default 4 °F (2.2 °C); the schedule editor allows 1-10 °F.
TOU_LOWER_BY_DEFAULT_F = 4.0
TOU_LOWER_BY_MIN_F = 1.0
TOU_LOWER_BY_MAX_F = 10.0
# Sleep temperatures the version 15 settings update gives a zone saved before they existed: this far from comfort.
DEFAULT_SETBACK_DEPTH_F = 4.0
DEFAULT_SETBACK_DEPTH_COOL_F = 3.0

# Conservative heat setback on cold days (shallower than normal to aid morning recovery)
COLD_DAY_SETBACK_DEPTH_F: float = 3.0

# Window opportunity: today/tomorrow low must be at or below this to open windows on a hot day
WINDOW_OPPORTUNITY_MAX_LOW_F: float = 80.0

# Thermal factor bucket boundaries (outdoor temp in °F, internal representation)
THERMAL_COLD_BUCKET_LIMIT_F: float = 60.0  # below this → "cold" regime
THERMAL_MILD_BUCKET_LIMIT_F: float = 70.0  # below this (≥ cold limit) → "mild" regime

# Thermal factor interpolation zone half-width (°F either side of each bucket boundary)
# Eliminates hard jumps when outdoor temp crosses a threshold.
THERMAL_BUCKET_INTERP_HALF_F: float = 2.0

# --- v3 Observation Type string constants ---
OBS_TYPE_PASSIVE_DECAY = "passive_decay"
# Issue #587: OBS_TYPE_VENTILATED_DECAY ("ventilated_decay") renamed to
# OBS_TYPE_VENT_WINDOW_DECAY ("vent_window_decay") — the semantics narrowed from
# fan-state-agnostic to fan-off specifically, so the string is renamed rather than
# reused (a silent redefinition under the same string would be undetectable by grep).
OBS_TYPE_VENT_WINDOW_DECAY = "vent_window_decay"
OBS_TYPE_VENT_FAN_DECAY = "vent_fan_decay"  # NEW - windows open AND fan/WHF running
# Issue #1914: windows closed, mechanical ventilation running (heat recovery / outdoor-air bypass).
OBS_TYPE_VENT_MECH_DECAY = "vent_mech_decay"
OBS_TYPE_VENT_BYPASS_DECAY = "vent_bypass_decay"
OBS_TYPE_SOLAR_GAIN = "solar_gain"
OBS_TYPE_HVAC_HEAT = "hvac_heat"
OBS_TYPE_HVAC_COOL = "hvac_cool"
# OBS_TYPE_FAN_ONLY_DECAY retired entirely (Issue #587) — k_vent was confirmed dead
# (the sole ODE consumer is always called with ventilation_active=False).

# (obs_type, required fan state) pairing shared by the trigger loop (observations_live.py
# sample), the abort/commit dispatch (_evaluate_vent_split),
# and the HVAC contamination-abandon list — single source of truth so the two vent types
# cannot silently drift apart the way nat-vent's parallel-function history did.
_VENT_SPLIT_TYPES = (
    (OBS_TYPE_VENT_WINDOW_DECAY, False),  # (obs_type, required fan state)
    (OBS_TYPE_VENT_FAN_DECAY, True),
)

# Thermal rejection reason codes (emitted in ThermalRejectionEvent)
REJECT_TOO_FEW_SAMPLES = "too_few_samples"
REJECT_SMALL_DELTA = "small_delta"
REJECT_OLS_BAD_FIT = "ols_bad_fit"
REJECT_OLS_WRONG_SIGN = "ols_wrong_sign"
REJECT_OLS_BOUNDS = "ols_bounds"
REJECT_ABANDONED = "abandoned"
REJECT_INDOOR_UNAVAILABLE = "indoor_unavailable"
REJECT_TOO_FEW_BLOCKS = "too_few_blocks"
REJECT_WINDOW_TOO_SHORT = "window_too_short"
REJECT_NO_INTERIOR_PEAK = "no_interior_peak"
REJECT_NO_K_PASSIVE = "no_k_passive"  # no closed-house k_passive yet (solar_gain subtract, HVAC run-edge; #587, #1512)
# Issue #1512: reasons that used to be free text (or a generic "abandoned"), now real persisted codes.
REJECT_NEW_SESSION = "new_session_started"  # another observation session began before this one committed
REJECT_FAN_ACTIVATED = "fan_activated"  # the fan started and contaminated the observation
# Issue #1536: the thermostat was in a heating/cooling mode without saying whether it ran (hvac_action missing or
# "fan"), so the stretch may hold unreported furnace/AC heat: not a sun or closed-house measurement
REJECT_HVAC_UNREPORTED = "hvac_unreported"
REJECT_HVAC_MODE_SWITCH = "hvac_mode_switch"  # heat <-> cool switched mid-observation
# Issue #1775: a passive/ventilation stretch that ended normally (HVAC started, a window opened or closed, the fan
# changed, the window cap): the chart-log fit already ran over it, so it is not a rejection and teaches nothing less.
REJECT_STRETCH_ENDED = "stretch_ended"
# Issue #1512/#1516: why a recorded heat/cool cycle did not (fully) feed the pooled cycle model.
REJECT_CYCLE_TOO_SHORT = "cycle_too_short"  # run shorter than THERMAL_CYCLE_MIN_RUN_MIN
REJECT_CYCLE_SIGNAL_BELOW_RESOLUTION = "cycle_signal_below_resolution"  # reading moved < 3 resolution steps
REJECT_CYCLE_EXCLUDED_WINDOW_FAN = "cycle_excluded_window_fan"  # window open / fan / nat-vent during the cycle
REJECT_CYCLE_EXCLUDED_LEARNING = (
    "cycle_excluded_learning"  # Issue #1545: thermal learning was paused / off for the cycle
)
REJECT_CYCLE_SETPOINT_CHANGE = "cycle_setpoint_change"  # setpoint changed: the run portion was too short to qualify
REJECT_CYCLE_GAP_RESTART = "cycle_gap_restart"  # Home Assistant restarted mid-cycle (only the pre-gap part is usable)
REJECT_CYCLE_THERMOSTAT_UNAVAILABLE = "cycle_thermostat_unavailable"  # thermostat unavailable/unknown mid-cycle
REJECT_CYCLE_NO_OFF_EDGE = "cycle_no_off_edge"  # no off edge and no usable run portion to end the cycle on
REJECT_CYCLE_SENSOR_SWAP = "cycle_sensor_swap"  # recorded on an earlier indoor sensor than the pool's current one

# Minimum ΔT for single-point k_active estimate (filters sensor noise / no-effect cycles)
THERMAL_HVAC_MIN_SIGNAL_F: float = 0.5
# Issue #1512/#1516: cycle recorder + store (cycle_recorder.py, cycle_store.py).
CYCLE_POST_OFF_WINDOW_S: float = (
    45 * 60
)  # a cycle keeps recording this long after the off edge (the coast), then closes
CYCLE_MAX_SAMPLES: int = 400  # readings kept per cycle (interior readings are thinned beyond this)
CYCLE_MAX_OUTDOOR: int = 200  # outdoor points kept per cycle
# Stored cycles more than this many days older than the NEWEST cycle of the same mode are pruned (a quiet season
# prunes nothing: the clock is new evidence, owner decision 2026-11-11).
CYCLE_RETENTION_DAYS: int = 90
# Issue #1512 reopened: past CYCLE_RETENTION_DAYS a cycle is evicted only when its weight in the pooled fit fell below
# this (it no longer carries real evidence); the cap evicts the lowest weight first.
CYCLE_RETAIN_MIN_WEIGHT: float = 0.01
CYCLE_MAX_STORED: int = 3000  # hard cap on stored cycles: half per mode, each mode's oldest dropped first
CYCLE_STORE_PRUNE_INTERVAL_S: float = 3600  # pruning runs at most this often
CYCLE_STORE_VERSION: int = 2  # "v" key of the cycle file (2: per-cycle decimal places; a v1 file is migrated on load)
CYCLE_STORE_SAVE_INTERVAL_S: float = 1800  # the cycle file is written at most this often (+ at HA stop / unload)
# Issue #1512 reopened: a thermostat ``fan`` that starts this soon after the burner/compressor stopped is that run's
# blower overrun (Ecobee: heating -> idle, then fan 1 s later for about 2 minutes), never an out-of-band fan start.
# Short on purpose (verification: 600 s labelled a schedule fan 7 minutes after a stop as the run's overrun).
BLOWER_OVERRUN_LINK_S: float = 60
# Owner decision 2026-11-13: a run exists only when the thermostat reports heating/cooling. A thermostat that spends
# this long (3 days) in a heating/cooling mode without reporting a run gets an occupant notice that its runtime and
# rates cannot be measured (shorter would flag a mild spell in which the heat simply never came on).
THERMOSTAT_NO_ACTION_NOTICE_S: float = 3 * 86400
# Issue #1535: an unowned 'fan' that starts from idle in a heat/cool mode (a thermostat that reports its burner /
# compressor) is re-checked this much later: a run started meanwhile makes it the blower's lead-in (never adopted as a
# ventilation session); a fan still running alone is reconciled as a genuine schedule / outside fan.
BLOWER_LEAD_IN_DEFER_S: float = 120
# Issue #1603/#1612/#1613: an occupant thermostat change (mode, setpoint, fan mode) dropped because a CA command was in
# flight (pending flags, the 3 s or 30 s windows) is re-checked this much later, and again while the guard holds.
DROPPED_CHANGE_RECHECK_S: float = 4.0
DROPPED_CHANGE_RECHECK_MAX_ATTEMPTS: int = 35  # 140 s: outlasts the 120 s confirmation window
# A setpoint change during a run ends the run; an off edge (or mode switch) this soon after it is the run's real end.
CYCLE_SETPOINT_OFF_WINDOW_S: float = 60
# Refit throttle (Pi CPU): a mode is refitted at most this often, sooner once this many new eligible cycles wait or
# when it has nothing learned yet; always once at startup (stored cycles, current prior).
CYCLE_REFIT_MIN_INTERVAL_S: float = 1800
CYCLE_REFIT_MIN_NEW_ELIGIBLE: int = 3
CYCLE_FLAG_RUNNING = 1  # sample flag bits (cycle dict contract, SPEC2 Components 1)
CYCLE_FLAG_WINDOWS = 2
CYCLE_FLAG_FAN = 4
CYCLE_FLAG_NAT_VENT = 8
CYCLE_FLAG_GAP_BEFORE = 16
CYCLE_FLAG_UNAVAILABLE = 32
CYCLE_FLAG_EXCLUDED = 64  # Issue #1545: recorded while thermal learning was excluded (paused / learning off)

# Issue #1512/#1516: constants of the pooled cycle model (cycle_model.py), ported from the validated poc2
# (est4.py / est5.py / pooled.py / shrink.py).
THERMAL_CYCLE_MIN_RUN_MIN: float = 3.0  # eligible cycle: run at least this long (minutes) ...
THERMAL_CYCLE_MOVE_STEPS: float = 3.0  # ... and the robust reading movement >= this many resolution steps
THERMAL_CYCLE_MOVE_WINDOW_AFTER_OFF_MIN: float = 3.0  # movement is measured in [on, off + this] (minutes)
THERMAL_CYCLE_COARSE_RES_F: float = 0.5  # pools with resolution >= this are "coarse" (k pinned, never grade high)
THERMAL_CYCLE_K_FREE_AFTER: int = 3  # fine pools: k pinned at the prior until this many eligible cycles
THERMAL_CYCLE_COARSE_EVID_N: int = 3  # coarse pools: variance inflated by (this/ne)^2 when ne is smaller
THERMAL_CYCLE_DEFF_FINE_MULT: float = 0.5  # calibrated deff multiplier, fine pools (coarse: 1.0)
THERMAL_CYCLE_PLATEAU_MIN: float = 10.0  # final level held >= this long before off -> effective off = first reached
THERMAL_CYCLE_MAX_FIT_CYCLES: int = 60  # at most N eligible cycles are fitted: the N with the largest weights
# Cycle weight 0.5 ** (information of the newer eligible cycles / (THERMAL_EVIDENCE_HALF_N x its own information)):
# a cycle yields to newer INFORMATION, never to the calendar (owner decision 2026-11-11, "fade only on new evidence";
# Issue #1512 reopened, owner 2026-11-12: a long accurate run keeps its value longer than a short one). With cycles
# of equal information this is the old 0.5 ** (newer eligible cycles / THERMAL_EVIDENCE_HALF_N).
# A cycle's information is the Fisher information it alone carries about q once its coast is profiled out (the
# rate-hours varying against the coast response, at THERMAL_CYCLE_INFO_TAU_MIN, per sensor noise unit).
THERMAL_CYCLE_INFO_TAU_MIN: float = 4.0
# Issue #1512 reopened: first-order sensor lag (minutes) profiled jointly with tau. The reading lags the air, so the
# rise after the on edge is delayed and its catch-up after the off edge looks like a coast; a true coast does not
# delay the start, so the two separate. Identified when its posterior sd is at most THERMAL_CYCLE_LAG_IDENT_SD_MIN.
THERMAL_CYCLE_LAGS: tuple[float, ...] = (0.0, 1.0, 2.0, 3.0, 4.5)
# ... and jointly with an edge-report delay (minutes the thermostat reports its on/off edge AFTER the equipment changed:
# a polled or cloud thermostat; the dev sim's edge_report_delay_s models one).
THERMAL_CYCLE_EDGE_DELAYS: tuple[float, ...] = (0.0, 0.5, 1.0)
THERMAL_CYCLE_LAG_IDENT_SD_MIN: float = 0.6
# Until the lag is identified, a pool whose median eligible run is shorter than THERMAL_CYCLE_LAG_RUN_MULT x
# THERMAL_CYCLE_LAG_PLAUSIBLE_MIN cannot earn "high" (the lag could hide a fifth or more of a short run's rise).
THERMAL_CYCLE_LAG_PLAUSIBLE_MIN: float = 3.0
THERMAL_CYCLE_LAG_RUN_MULT: float = 3.0
# k pinned at an unlearned (typical) prior: the q uncertainty that k's prior sd causes is added to sd_q, and when it
# is more than this share of |q| the result depends on k and grades "low" at most (Issue #1512 reopened, owner).
THERMAL_CYCLE_K_DEPEND_FRAC: float = 0.10
# A k_passive prior counts as learned when its evidence (n_eff) is at least this.
THERMAL_CYCLE_K_LEARNED_MIN_NEFF: float = 1.0
# Sensor resolution classes (Issue #1512 reopened, item 5): at or above WHOLE a sensor reports whole degrees, at or
# above HALF half degrees; in both a normal maintenance cycle moves the reading one or two steps and cannot teach the
# rate (only setback recoveries can).
# By the ACTUAL step in F (verification 2026-11-13: a 0.5 C sensor, 0.9 F, was called "whole degrees"): >= 1.35 whole
# degrees Celsius (1.8 F), >= 0.95 whole degrees F, >= 0.7 half a degree Celsius (0.9 F), >= 0.45 half degrees F.
THERMAL_CYCLE_RES_WHOLE_C_F: float = 1.35
THERMAL_CYCLE_RES_WHOLE_F: float = 0.95
THERMAL_CYCLE_RES_HALF_C_F: float = 0.7
THERMAL_CYCLE_RES_HALF_F: float = 0.45
# The cycle model's version: a fit made by an older model is not replaced until a new eligible cycle arrives, so
# nothing the decisions use moves at upgrade (the upgrade's startup refit of the same cycles is not new evidence).
THERMAL_CYCLE_MODEL_VERSION: int = 2
# Issue #1775: door / window openings whose total open time inside a cycle's window (on edge to the end of the
# 45-minute coast) is under this many seconds are ignored; once it is reached the cycle is cut where that opening
# began (what came before is kept). A fixed rule, not a user option.
THERMAL_CYCLE_DOOR_IGNORE_S: float = 120.0
THERMAL_CYCLE_TAIL_BACK_MIN: float = 120.0  # superpose earlier off-edge tails this far back (minutes)
THERMAL_CYCLE_TAUS: tuple[float, ...] = (1.5, 2.5, 4.0, 6.0, 8.0, 11.0, 15.0, 20.0)  # coast time-constant grid (min)
THERMAL_CYCLE_IRLS_ITERS: int = 5
THERMAL_CYCLE_HUBER_K: float = 1.345  # Huber threshold in sigmas
THERMAL_CYCLE_SIGMA_FLOOR_RES_FRAC: float = 0.3  # sigma floor = max(this * res, THERMAL_CYCLE_SIGMA_FLOOR_MIN_F)
THERMAL_CYCLE_SIGMA_FLOOR_MIN_F: float = 0.05
THERMAL_CYCLE_SIGMA_INIT_ADD_F: float = 0.1  # initial sigma = max(floor, 0.3 * res + this)
THERMAL_CYCLE_MAD_SCALE: float = 1.4826
# Honest-variance inflation (deff) d = a + b / (1 + (L / c) ** p), L = total run hours (p 2) / longest run hours (p 3).
THERMAL_CYCLE_DEFF_L_Q: tuple[float, float, float] = (2.0, 6.0, 0.35)
THERMAL_CYCLE_DEFF_L_K: tuple[float, float, float] = (3.0, 12.0, 1.5)
THERMAL_CYCLE_DEFF_MAX_Q: tuple[float, float, float] = (2.0, 25.0, 0.2)
THERMAL_CYCLE_DEFF_MAX_K: tuple[float, float, float] = (3.5, 10.0, 0.2)
# Hampel cleaning and the restart rule.
THERMAL_CYCLE_HAMPEL_HALF_MIN: float = 5.0  # half-window (minutes)
THERMAL_CYCLE_HAMPEL_MIN_READINGS: int = 5
THERMAL_CYCLE_HAMPEL_SIGMAS: float = 3.5  # threshold = max(this * 1.4826 * MAD, 2 * res, 0.5 F)
THERMAL_CYCLE_HAMPEL_RES_MULT: float = 2.0
THERMAL_CYCLE_HAMPEL_FLOOR_F: float = 0.5
THERMAL_CYCLE_RESTART_GAP_MIN: float = 2.5  # a gap is > max(this minutes, 2.5 x median dt)
THERMAL_CYCLE_RESTART_GAP_DT_MULT: float = 2.5
THERMAL_CYCLE_RESTART_EARLY_MIN: float = 6.0  # leading readings considered after a gap (minutes)
THERMAL_CYCLE_RESTART_LATE_MIN: float = 8.0  # reference median window after the early window (minutes)
THERMAL_CYCLE_RESTART_RES_MULT: float = 2.0  # drop if deviation > max(this * res, THERMAL_CYCLE_RESTART_FLOOR_F)
THERMAL_CYCLE_RESTART_FLOOR_F: float = 0.8
# Bounds applied after the fit.
# Issue #1512 reopened: 25 (was 15) so an oversized system (18 F/h, the dev sim's preset) is not clamped and graded high
THERMAL_CYCLE_Q_BOUNDS_HEAT: tuple[float, float] = (0.5, 25.0)  # F/h
THERMAL_CYCLE_Q_BOUNDS_COOL: tuple[float, float] = (-25.0, -0.5)
THERMAL_CYCLE_K_BOUNDS: tuple[float, float] = (-0.5, -0.001)  # 1/h
# Typical-house prior (fresh home): (mean, sd).
THERMAL_CYCLE_PRIOR_Q_HEAT: tuple[float, float] = (8.0, 5.0)
THERMAL_CYCLE_PRIOR_Q_COOL: tuple[float, float] = (-8.83, 5.5)
THERMAL_CYCLE_PRIOR_K: tuple[float, float] = (-0.03, 0.06)
THERMAL_CYCLE_PRIOR_COAST_AREA_F: tuple[float, float] = (0.0, 2.0)
# Grades (poc2 table E); er_q = 1 - postvar / priorvar.
THERMAL_CYCLE_GRADE_MED_ER: float = 0.6  # fine pools: medium needs er_q >= this and ne >= 2
THERMAL_CYCLE_GRADE_HIGH_ER: float = 0.95  # fine: high needs this and ne >= 4; coarse: medium needs this and ne >= 2
THERMAL_CYCLE_GRADE_MED_NE: int = 2
THERMAL_CYCLE_GRADE_HIGH_NE: int = 4
# ... and relative precision (Issue #1512 verification): "high" needs sd_q <= this share of |q|, "medium" the next
THERMAL_CYCLE_GRADE_HIGH_REL: float = 0.05
THERMAL_CYCLE_GRADE_MED_REL: float = 0.15
# The most evidence one cycle can count for, in reference cycles (a 10-minute run is about 1)
THERMAL_CYCLE_INFO_MAX: float = 5.0
# Solar regressor: tested in poc round 1, not shipped; OFF.
THERMAL_CYCLE_SOLAR_REGRESSOR: bool = False

# Rate ageing: k_active_heat/cool and k_passive are weighted medians of retained observations; each
# observation's weight halves for every THERMAL_EVIDENCE_HALF_N newer observations of the same rate (Issue #1523:
# no calendar clock), and legacy-method observations (no "method" key: the pre-#1512 post-fit / proxy commits)
# count THERMAL_LEGACY_OBS_WEIGHT as much.
THERMAL_LEGACY_OBS_WEIGHT: float = 0.25
# Evidence is displaced only by newer evidence, never by the passage of time alone (owner decision 2026-11-11,
# "Fade only on new evidence"). The evidence carried behind a learned rate (the pre-upgrade ``rate_prior`` count, a
# held cycle fit) keeps a share ``keep`` that halves for every THERMAL_EVIDENCE_HALF_N new informative (eligible)
# cycles that agree with it, for every THERMAL_EVIDENCE_HALF_N_CONTRADICT that contradict it, and (k_passive) for
# every THERMAL_EVIDENCE_HALF_N new passive observations. A held fit whose share fell below
# THERMAL_EVIDENCE_MIN_KEEP is dropped. The pooled cycle model weighs its cycles by the same rule, and the rate
# ageing its observations (Issue #1523).
THERMAL_EVIDENCE_HALF_N: float = 20
THERMAL_EVIDENCE_HALF_N_CONTRADICT: float = 5
THERMAL_EVIDENCE_MIN_KEEP: float = 0.01

# Thermostat swing = the thermostat's OWN hysteresis (Issue #1234): how far past the setpoint the
# room is allowed to drift before the equipment starts (heat: setpoint - indoor at the heat-on
# transition; cool: indoor - setpoint at the cool-on transition). One-sided, so heat and cool are
# independent and NOT symmetric around the setpoint. See swing.py for the pure rules.
THERMAL_SWING_DEFAULT_F: float = 1.5
# Issue #1258: a comfort deviation (incident / violation minute) is never tolerated below this many degF past the
# band edge - the historical fixed incident threshold, now the FLOOR of the swing-aware tolerance in swing.py.
COMFORT_DEVIATION_FLOOR_F: float = 0.5
# Issue #1258 (owner decision 2026-11-02): the swing-aware comfort tolerance never exceeds this many degF, so a
# mis-learned large swing cannot silence the incident, the violation minutes and the stall alert. Caps ONLY the
# comfort tolerance; the learned swing itself (swing_heat_f / swing_cool_f) is unchanged.
COMFORT_SWING_TOLERANCE_MAX_F: float = 2.5
# Issue #1678: while the remote-sensor outer loop (#1194) is correcting the room it reads (offset raised, below its
# cap, the equipment starting inside the startup wait or running in the loop's direction), the comfort detectors
# tolerate the deviation for at most this long after the raise. A furnace that runs this long without bringing the
# room back still raises the incident, the violation minutes and the stall alert.
REMOTE_CORRECTION_TOLERANCE_MAX_S: float = 45 * 60.0
# Issue #1678: distinct remote-sensor readings kept to learn the sensor's reading step (the loop's trigger reading is
# up to one step past the swing), and the bounds of the learned step (degF). Fewer than 3 distinct readings: step 0.
REMOTE_SENSOR_STEP_SAMPLES: int = 24
REMOTE_SENSOR_STEP_MIN_F: float = 0.05
REMOTE_SENSOR_STEP_MAX_F: float = 1.8
# Issue #1678: after the band steps toward the room at wake time (sleep floor -> awake floor), the comfort detectors
# allow the planned recovery for at most this long while the thermostat holds that side and is set to the new edge.
WAKE_STEP_GRACE_S: float = 30 * 60.0
THERMAL_SWING_MIN_F: float = 0.1
THERMAL_SWING_MAX_F: float = 5.0
# An on-transition within this many seconds after a setpoint (or HVAC mode) change is a jump
# commanded by CA or the occupant, not the room drifting to the thermostat's trigger point, so it
# is not a hysteresis sample. Covers the measured 2-5 s thermostat start-up latency plus margin.
THERMAL_SWING_SETPOINT_CHANGE_WINDOW_S: float = 120.0
# An on-transition within this many seconds after the previous off-transition in the same direction
# is the thermostat's hvac_action flapping (heating -> idle -> heating), not the room drifting back to
# the trigger point (a real thermostat's minimum off time is minutes), so it is not a sample.
THERMAL_SWING_REARM_WINDOW_S: float = 60.0
# Robust estimator: median of the last K accepted samples (also the retained-sample cap). A median
# ignores the occasional long-recovery outlier without an alpha to tune, and follows a changed
# thermostat setting within ~K/2 cycles (an EWMA at alpha 0.05 needs ~20+).
THERMAL_SWING_ESTIMATOR_WINDOW: int = 15
# Reading-granularity FALLBACK for the climate_fallback indoor source (the thermostat's own
# current_temperature), used only until there are enough distinct readings to infer the real
# granularity from the readings themselves (swing.infer_resolution_f: whole F -> 1.0, whole C ->
# 1.8 F, half C -> 0.9 F, finer -> 0.0). One whole degree of the configured unit, in F (x1.8 for
# Celsius). A quantised sample `setpoint - k` has its true value within +/- resolution/2.
THERMAL_SWING_WHOLE_DEGREE_RESOLUTION_F: float = 1.0
# Persisted-cache marker for the swing DEFINITION. Caches without it (or older) hold the retired
# |T_off - T_on| / 2 values, which are nulled on load so they re-learn (Issue #1234).
THERMAL_SWING_DEFINITION_VERSION: int = 2
# Issue #1477 (owner decision 2026-11-08): the stored and used swing is rounded UP to the next half degree F,
# ceil(x * 2) / 2 (1.44 -> 1.5, 1.0 -> 1.0, 1.01 -> 1.5). A swing that is too small makes CA expect the heat or AC
# sooner than the thermostat really starts; one a little too large errs toward letting the thermostat act. A °C
# install shows the same delta x 5/9 (1.5 F -> 0.83 C), no offset. The tolerance stops float noise (1.0000001)
# from rounding a whole half degree up.
THERMAL_SWING_ROUND_STEP_F: float = 0.5
THERMAL_SWING_ROUND_TOLERANCE_F: float = 1e-6
# Issue #1233: every evaluated heat/cool cycle (accepted OR rejected) is kept with its inputs so a
# homeowner can see why the learned swing is what it is. Newest N per mode; the per-reason reject
# counters are cumulative and not bounded by this window.
THERMAL_SWING_AUDIT_CAP: int = 50
# Issue #1233: coast overshoot - how far the room keeps going after the equipment STOPS (heat: peak
# above the off reading; cool: trough below it). Recorded apart from the swing, which stays the
# on-point hysteresis. Tracking ends at the next on-edge, a setpoint/mode change, or this bound.
THERMAL_COAST_MAX_S: float = 1800.0
THERMAL_COAST_MAX_F: float = 5.0  # a larger rise/fall in the window is weather or another actor, not coast
THERMAL_COAST_ESTIMATOR_WINDOW: int = 15
THERMAL_SWING_CONF_LOW: int = 1
THERMAL_SWING_CONF_MEDIUM: int = 3
THERMAL_SWING_CONF_HIGH: int = 10

# Passive decay observation thresholds
THERMAL_PASSIVE_MIN_SAMPLES = 30
THERMAL_PASSIVE_MIN_DELTA_F = 3.0
THERMAL_PASSIVE_MIN_SIGNAL_F = 0.5

# Block-averaged OLS estimator for k_passive (dual-estimator framework, Issue #146)
THERMAL_BLOCK_OLS_BLOCK_MINUTES = 60  # width of each averaging block (minutes)
THERMAL_BLOCK_OLS_MIN_BLOCKS = 6  # minimum blocks required for OLS (≥6 → ≥6h window)
THERMAL_DUAL_AGREE_REL = 0.30  # max relative disagreement for endpoint+block to "agree"
THERMAL_DUAL_OLS_GOOD = 0.50  # block-OLS R² threshold for "good" quality
THERMAL_DUAL_OLS_OK = 0.20  # block-OLS R² threshold for "ok" quality

# Chart_log endpoint estimator thresholds (replaces passive_decay consecutive-pair OLS)
# Min window duration and temperature drop for passive-only and overnight ventilated windows.
THERMAL_CHART_LOG_PASSIVE_MIN_MINUTES: int = 120  # 2h minimum window
THERMAL_CHART_LOG_PASSIVE_MIN_DT_F: float = 1.0  # at least 1°F sensor change
THERMAL_CHART_LOG_VENT_MIN_MINUTES: int = 120  # 2h minimum for overnight ventilated windows

# THERMAL_FAN_MIN_SAMPLES / THERMAL_FAN_MIN_SIGNAL_F retired (Issue #587) along with
# fan_only_decay — no remaining reference.

# Ventilated decay observation thresholds (shared by vent_window_decay and vent_fan_decay)
THERMAL_VENT_MIN_SAMPLES = 20
THERMAL_VENT_MIN_SIGNAL_F = 0.3
# Issue #1505: a fit only uses a stretch once the house has settled after the last ventilation change. Measured on
# Zone 1's chart log (Jun-Nov 2026, nights, HVAC idle, gap >= 3 F): after the fan stops the house moves AWAY from
# outdoor for the first 30 min (its own mass: k -0.25/h) and reaches the windows-only level by 90-120 min; after the
# windows close the closed-up rate reads about 2x for the first 30 min (0.053 vs 0.024/h), then settles.
THERMAL_VENT_POST_FAN_SETTLE_MINUTES: int = 120
THERMAL_POST_WINDOW_CLOSE_SETTLE_MINUTES: int = 30
# Lower trigger delta for the vent split: k_vent_window/k_vent_fan are measurable at 1°F differential.
# passive_decay needs 3°F for sufficient envelope-decay SNR; vent obs measures a different
# phenomenon (air exchange rate) where smaller differentials still carry useful signal.
THERMAL_VENTILATED_MIN_DELTA_F: float = 1.0

# Solar gain observation thresholds
THERMAL_SOLAR_MIN_SAMPLES = 20
THERMAL_SOLAR_MIN_RATE_F_PER_HR = 0.5
THERMAL_SOLAR_DAYTIME_START_H = 8
THERMAL_SOLAR_DAYTIME_END_H = 18

# Solar phase offset (learning — Issue #147)
THERMAL_SOLAR_PHASE_OFFSET_H_DEFAULT = 2  # Prior before learning (peak at 3pm)
THERMAL_SOLAR_PHASE_OFFSET_MIN = 0  # Clamp lower bound
THERMAL_SOLAR_PHASE_OFFSET_MAX = 4  # Clamp upper bound (5pm max: offset=4 → peak at local hour 17)
THERMAL_SOLAR_PHASE_MIN_ENTRIES = 3  # Min chart_log entries in window
THERMAL_SOLAR_PHASE_MIN_WINDOW_H = 4  # Min window span (hours)
THERMAL_SOLAR_PHASE_MIN_DT_F = 1.5  # Min indoor ΔT for visible peak
THERMAL_SOLAR_PHASE_ALPHA = 0.10  # EWMA alpha (slow — stable building physics)
# Issue #1524: retired as a resolver rule (the primary solar phase offset gives way only to newer AC-duty evidence,
# never to the calendar). Read once, when a cache from before #1524 is loaded, so the offset in use does not change
# at the upgrade (a primary already older than this with a qualified, fresher secondary starts fully displaced).
THERMAL_PARAM_STALE_DAYS = 90
# Issue #1524: an AC-duty phase day contradicts the primary offset when it is at least this far from it (hours);
# such a day halves the primary's share every THERMAL_EVIDENCE_HALF_N_CONTRADICT days, an agreeing one every
# THERMAL_EVIDENCE_HALF_N days.
THERMAL_SOLAR_PHASE_CONTRADICT_H = 1.0

# AC duty-cycle secondary solar phase estimator (Issue #312)
THERMAL_SOLAR_PHASE_AC_ALPHA = 0.07  # EWMA alpha (slower — less reliable signal)
THERMAL_SOLAR_PHASE_AC_MIN_OBS = 3  # Min observations before secondary is trusted
THERMAL_SOLAR_PHASE_AC_SETPOINT_MIN_F = 68.0  # Setpoint range lower bound
THERMAL_SOLAR_PHASE_AC_SETPOINT_MAX_F = 80.0  # Setpoint range upper bound
THERMAL_SOLAR_PHASE_AC_SETPOINT_STABILITY_F = 1.5  # Max allowed setpoint spread (°F)
THERMAL_SOLAR_PHASE_AC_MIN_COOL_ENTRIES = 4  # Min cool entries in 11:00-16:00 window
THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_START_H = 11  # Peak window start (inclusive)
THERMAL_SOLAR_PHASE_AC_PEAK_WINDOW_END_H = 16  # Peak window end (exclusive)
THERMAL_SOLAR_PHASE_AC_STABILITY_WINDOW_END_H = 18  # Setpoint stability check end (exclusive)
REJECT_AC_NO_COOL_SETPOINTS = "ac_no_cool_setpoints"
REJECT_AC_SETPOINT_UNSTABLE = "ac_setpoint_unstable"
REJECT_AC_SETPOINT_OUT_OF_RANGE = "ac_setpoint_out_of_range"
REJECT_AC_INSUFFICIENT_MIDDAY_ACTIVITY = "ac_insufficient_midday_activity"
REJECT_AC_NO_SETPOINT_BREACH = "ac_no_setpoint_breach"

# Shared cap across all observation types
THERMAL_MAX_OBS_SAMPLES = 200

# v3 sampling redesign (Issue #122)
# THERMAL_DECAY_MAX_WINDOW_MINUTES is deprecated — subsumed by THERMAL_ROLLING_MAX_WINDOW_MINUTES (Issue #126).
# Kept here for backward compatibility; do not use in new code.
THERMAL_DECAY_MAX_WINDOW_MINUTES: int = 60  # wall-clock limit before vent/fan obs abandon
# Renamed from THERMAL_ROLLING_WINDOW_MINUTES — minimum window before first commit attempt.
THERMAL_ROLLING_MIN_WINDOW_MINUTES: int = 30
THERMAL_ROLLING_MAX_WINDOW_MINUTES: int = 240  # 4h hard cap; subsumes THERMAL_DECAY_MAX_WINDOW_MINUTES
THERMAL_ROLLING_WINDOW_MINUTES: int = THERMAL_ROLLING_MIN_WINDOW_MINUTES  # backward-compat alias
THERMAL_ROLLING_MIN_DELTA_T_F: float = 0.2  # min total indoor ΔT to commit a short window
# THERMAL_MIN_DECAY_SAMPLES is the single source of truth for OLS sample-pair floors.
# coordinator.py pre-gates on (THERMAL_MIN_DECAY_SAMPLES + 1) to guarantee at least
# THERMAL_MIN_DECAY_SAMPLES pairs are available for OLS.  Do not change either constant
# independently — the +1 offset is intentional and must be preserved.
THERMAL_MIN_DECAY_SAMPLES: int = 4  # min OLS pairs for rolling-window decay types (vs HVAC's 10)
THERMAL_SOLAR_FACTOR_MIN_RANGE: float = 0.30  # min solar_factor variance across samples for 2-param OLS
THERMAL_K_SOLAR_MAX_F_PER_HR: float = 8.0  # upper bound for k_solar (°F/hr); physical max ~6°F/hr on clear day
THERMAL_PASSIVE_SAMPLE_INTERVAL_S: int = 300  # 5 min — passive/vent slow decay
# THERMAL_FAN_SAMPLE_INTERVAL_S retired (Issue #587) with fan_only_decay — vent_window_decay
# and vent_fan_decay both use THERMAL_PASSIVE_SAMPLE_INTERVAL_S.
THERMAL_SOLAR_SAMPLE_INTERVAL_S: int = 300  # 5 min — solar gain slow trend

# Per-type passive confidence count thresholds
THERMAL_PASSIVE_CONF_LOW = 5
THERMAL_PASSIVE_CONF_MEDIUM = 15
THERMAL_PASSIVE_CONF_HIGH = 30

# HVAC (heat + cool) confidence count thresholds; "low" starts at MIN_THERMAL_OBSERVATIONS (Issue #1277)
THERMAL_HVAC_CONF_MEDIUM = 10
THERMAL_HVAC_CONF_HIGH = 20

# Sleep temperature config keys (Issue #101)
CONF_SLEEP_HEAT = "sleep_heat"
CONF_SLEEP_COOL = "sleep_cool"
DEFAULT_SLEEP_HEAT = 64.0  # comfort_heat(68) - DEFAULT_SETBACK_DEPTH_F(4) — still holds
DEFAULT_SLEEP_COOL = 72.0  # a real, tuned installation's own value — NOT derived from
# comfort_cool + DEFAULT_SETBACK_DEPTH_COOL_F (that formula assumes a warmer/looser
# overnight setback for economizing; this household's real preference is the opposite
# direction — cooler for sleep, not warmer — so this is now an independent flat default,
# matching the confirmed-correct P3 bedtime-application behavior (Issue #435/#436
# investigation found production already applies this flat value, not the formula).

# ---------------------------------------------------------------------------
# Overnight Pre-Cool Phase (Issue #258)
# On warming-trend nights, CA applies a cooler ceiling mid-night to bank thermal mass.
# ---------------------------------------------------------------------------
PRE_COOL_POST_NAT_VENT_DELAY_MINUTES: int = 30  # delay after nat-vent window closes before AC pre-cool fires
PRE_COOL_WAKE_OFFSET_HOURS: float = 4.0  # fallback trigger: this many hours before wake_time
# Issue #558: fallback modifier used when overnight pre-cool is triggered by tomorrow's absolute
# hot-day classification rather than by a warming trend (setback_modifier stays 0 on a plateaued
# stretch of hot days, which would otherwise make compute_pre_cool_target() a no-op vs. the plain
# sleep_cool floor). Reuses the magnitude of the retired daytime hot-day catch-up offset, now
# applied only within this patient, nighttime-only mechanism.
HOT_DAY_PRE_COOL_MODIFIER: float = -2.0
# Pre-cool target floor is sleep_heat + nat_vent hysteresis (compute_pre_cool_target() in
# automation.py) — the same "+1 above the floor" convention nat_vent_temperature_check() uses
# for sleep-window fan cycling. Replaces the old comfort_heat + 2F floor (architecture-reset
# session), which left little to no headroom once DEFAULT_SLEEP_COOL was reformatted to a flat,
# cooler-than-daytime default (Issue #436).
# Retained thermal observations (Issue #1523). The 200 are shared out per kind (the observation's ``hvac_mode``), so
# one kind can never push another out: an observation leaves only when a newer observation of its OWN kind takes its
# place, never with time (owner decision 2026-11-11, "fade only on new evidence"; a quiet season of one kind prunes
# nothing). passive feeds the decisions' closed-house leak rate (k_passive), so it holds the largest share: 80 = 4 x
# THERMAL_EVIDENCE_HALF_N, by which point an observation weighs 1/16 and the 80 kept hold ~94 % of the weight.
# vent_window / vent_fan / solar rates are EWMAs in the cache (their lists are diagnostics and the #1505 re-seed);
# heat / cool observations are no longer written (the pooled cycle model learns those rates), the stored ones stay.
# A kind that held more than its share when this rule arrived keeps that many (one in, one out), never cut at once.
# Issue #1914: the mechanical ventilator's two modes (heat recovery, outdoor air) got their own shares (EWMA rates like
# the window rate, so the lists are diagnostics and their counts); the total grew by those 40.
THERMAL_OBS_CAP = 240  # the total of THERMAL_OBS_KIND_CAPS
THERMAL_OBS_KIND_CAPS: dict[str, int] = {
    "passive": 80,
    "vent_window": 40,
    "vent_fan": 30,
    "vent_mech": 20,
    "vent_bypass": 20,
    "solar": 20,
    "heat": 10,
    "cool": 10,
    "other": 10,  # any other hvac_mode (none is written today)
}

# ---------------------------------------------------------------------------
# ODE Ceiling Guard (Issue #136)
# ---------------------------------------------------------------------------
CEILING_PRECOOL_FALLBACK_MIN: int = 120  # fallback lead time when k_active_cool not learned
# Issue #247: in aggressive_savings mode, tolerate this much overshoot above comfort_cool before
# the ceiling guard escalates nat-vent -> AC (savings homes accept a small overshoot before paying
# for cooling; normal mode escalates at comfort_cool).
CEILING_ESCALATION_SAVINGS_MARGIN_F: float = 2.0

# ---------------------------------------------------------------------------
# Grace-period adopt-on-match (Issue #483)
# ---------------------------------------------------------------------------
# How close the thermostat's live setpoint must be to the setpoint select_comfort_band()
# would arm right now for a manual mode-override to be considered "matching" automation's
# current decision and adopted early (see _override_matches_current_decision() in
# automation.py). Deliberately tight -- this only exists to catch minor floating-point/
# rounding noise, not to treat a genuinely different user-chosen temperature as a match.
OVERRIDE_ADOPT_SETPOINT_TOLERANCE_F: float = 1.0

# Issue #664: the ONLY two `_start_grace_period(trigger=...)` values that mean "this grace
# exists to protect an active manual/fan override" — read by `_start_grace_period()` to set
# `_grace_protects_override`, which `coordinator._check_orphaned_grace()` uses to scope its
# self-heal to grace types that can actually BE orphaned (an override was cleared without its
# grace being cancelled alongside it). Every other grace trigger (fan-off cooldown, physical-
# drift correction, window-close resume, nat-vent-exit resume, dashboard resume) never sets
# `_manual_override_active`/`_fan_override_active` in the first place by design — treating
# their absence as "orphaned" was the root cause of #530's fan-off grace being killed within
# ~1ms of starting. A future grace-starting call site is automatically excluded here unless
# its trigger string is deliberately added to this set — if it's meant to protect a real
# override, add it; if not, leave it out. Single source of truth (Issue #664) — previously
# also hand-duplicated in override_grace_start.py's own module-level default, which risked
# silent drift since override_grace_fsm.py's call site never passed the real set explicitly.
GRACE_TRIGGERS_PROTECTING_OVERRIDE: frozenset[str] = frozenset({"fan_manual_override", "override_confirmed"})

# Issue #249 — thermostat capability detection. Home Assistant's
# ClimateEntityFeature.TARGET_TEMPERATURE_RANGE bit: when set in a climate entity's
# `supported_features`, the thermostat accepts target_temp_low/target_temp_high (dual-setpoint /
# heat_cool band). Defined locally as a stable HA flag value so automation.py need not import
# homeassistant.components.climate (which breaks the lightweight stub test environment).
CLIMATE_FEATURE_TARGET_TEMP_RANGE: int = 2

ATTR_THERMAL_HEATING_RATE = "thermal_heating_rate"
ATTR_THERMAL_COOLING_RATE = "thermal_cooling_rate"
ATTR_THERMAL_CONFIDENCE = "thermal_confidence"

# ---------------------------------------------------------------------------
# Weather Forecast Offset Learning (Issue #61)
# ---------------------------------------------------------------------------
MIN_WEATHER_BIAS_OBSERVATIONS = 7  # need a full week before applying bias
WEATHER_BIAS_MAX_OBS = 30  # use last 30 days of forecast comparisons
MIN_WEATHER_BIAS_APPLY_F = 0.5  # don't apply bias smaller than 0.5°F
MAX_WEATHER_BIAS_APPLY_F = 8.0  # cap correction at 8°F (sanity limit)
ATTR_FORECAST_HIGH_BIAS = "forecast_high_bias"
ATTR_FORECAST_LOW_BIAS = "forecast_low_bias"
ATTR_FORECAST_BIAS_CONFIDENCE = "forecast_bias_confidence"

# ---------------------------------------------------------------------------
# AI Investigator (Issue #68). Every request goes through Home Assistant AI Task (Issue #1336);
# the built-in Claude client was removed in 0.9.101 (Issue #1650).
# ---------------------------------------------------------------------------

# Config keys
CONF_AI_ENABLED = "ai_enabled"
CONF_AI_AUTO_REQUESTS_PER_DAY = "ai_auto_requests_per_day"
CONF_AI_MANUAL_REQUESTS_PER_DAY = "ai_manual_requests_per_day"
CONF_AI_INVESTIGATOR_ENABLED = "ai_investigator_enabled"
CONF_AI_INVESTIGATOR_RPD = "ai_investigator_requests_per_day"

# Defaults
DEFAULT_AI_ENABLED = False
DEFAULT_AI_AUTO_REQUESTS_PER_DAY = 5
DEFAULT_AI_MANUAL_REQUESTS_PER_DAY = 20
DEFAULT_AI_INVESTIGATOR_ENABLED = False
DEFAULT_AI_INVESTIGATOR_RPD = 3

# Retired AI settings (Issue #1650), kept ONLY for the config-entry migrations: v21 (install-wide AI settings) still
# reads the provider, the key and the reasoning effort of an entry that is older than v21, and v22 removes every
# retired key from every entry (and from its v21 backup).
CONF_AI_API_KEY = "ai_api_key"
CONF_AI_PROVIDER = "ai_provider"
CONF_AI_REASONING_EFFORT = "ai_reasoning_effort"
AI_PROVIDER_HA_AI_TASK = "ha_ai_task"
AI_PROVIDER_BUILTIN_CLAUDE = "builtin_claude"
AI_REASONING_MEDIUM = "medium"
AI_REASONING_HIGH = "high"
AI_RETIRED_KEYS: tuple[str, ...] = (
    CONF_AI_API_KEY,
    CONF_AI_PROVIDER,
    CONF_AI_REASONING_EFFORT,
    "ai_model",
    "ai_max_tokens",
    "ai_temperature",
    "ai_monthly_budget",
    "ai_investigator_model",
    "ai_investigator_reasoning_effort",
    "ai_investigator_max_tokens",
)

# Circuit breaker
AI_CIRCUIT_BREAKER_THRESHOLD = 5  # consecutive failures before tripping
AI_CIRCUIT_BREAKER_COOLDOWN_SECONDS = 300  # 5 min cooldown

# Request history cap (metadata-only deque)
AI_REQUEST_HISTORY_CAP = 50

# ---------------------------------------------------------------------------
# Bring-your-own AI provider via Home Assistant AI Task (Issue #1336)
# ---------------------------------------------------------------------------
# AI settings are install-wide: the same values are kept on every zone's config entry
# (ai_settings_sync.py) and one shared AI client serves every zone.
# The AI Task entity to use; "" = Home Assistant's preferred AI Task entity
# (Settings > System > AI).
CONF_AI_TASK_ENTITY = "ai_task_entity"
DEFAULT_AI_TASK_ENTITY = ""
AI_TASK_NAME = "Climate Advisor investigation"
AI_TASK_TIMEOUT_SECONDS = 300  # ai_task sets no timeout of its own

# Direct OpenAI-compatible endpoint backend: call a local server (Splash, Ollama, LM Studio)
# straight from HA, with no conversation/AI integration exposing an ai_task entity.
# ``ai_backend`` is a live key (unlike the retired ``ai_provider`` above, which only the
# v21/v22 migrations read). Missing/unknown backend means the default, ha_ai_task.
CONF_AI_BACKEND = "ai_backend"
DEFAULT_AI_BACKEND = AI_PROVIDER_HA_AI_TASK
AI_BACKEND_OPENAI_COMPATIBLE = "openai_compatible"
AI_PROVIDER_OPENAI_COMPATIBLE = AI_BACKEND_OPENAI_COMPATIBLE
AI_BACKENDS = (AI_PROVIDER_HA_AI_TASK, AI_BACKEND_OPENAI_COMPATIBLE)
CONF_AI_ENDPOINT_URL = "ai_endpoint_url"
CONF_AI_ENDPOINT_MODEL = "ai_endpoint_model"
CONF_AI_ENDPOINT_API_KEY = "ai_endpoint_api_key"
CONF_AI_ENDPOINT_MAX_TOKENS = "ai_endpoint_max_tokens"
DEFAULT_AI_ENDPOINT_MAX_TOKENS = 8192
AI_ENDPOINT_TIMEOUT_SECONDS = 300
AI_ENDPOINT_PING_MAX_TOKENS = 16

# Documented provider requirements (Issue #1336, docs/ai-integration.md):
# input needs a context window of at least 16k tokens; output needs an output limit of at
# least 8192 tokens at medium reasoning; a window that holds both (Ollama num_ctx) needs both.
AI_REQUIRED_CONTEXT_TOKENS = 16384
AI_REQUIRED_OUTPUT_TOKENS = 8192
AI_REQUIRED_COMBINED_TOKENS = AI_REQUIRED_CONTEXT_TOKENS + AI_REQUIRED_OUTPUT_TOKENS  # 24576

# Each zone's own AI values from before the install-wide unification (v21 migration),
# kept only when they differed from the values chosen for the whole install, so no key or
# setting is lost (the v22 migration then removes the retired keys, the Claude key included, from it).
AI_SETTINGS_BACKUP_KEY = "ai_settings_backup_1336"

# Issue #1880: the install-wide "Ambiguous zone selection" notice (Issue #1418) is deleted once no request has named
# no zone for this many days (or the install is down to one zone), so the next such request shows a new notice even
# if the old one was ignored. While such requests keep coming it is only refreshed (an ignored one stays ignored).
ISSUE_ZONE_RESOLUTION_AMBIGUOUS = "zone_resolution_ambiguous"
ZONE_AMBIGUOUS_QUIET_DAYS = 7

# Install-wide Repairs issues (fixed ids, like zone_resolution_ambiguous)
ISSUE_BUILTIN_CLAUDE_REMOVED = "builtin_claude_removed"
ISSUE_AI_SETTINGS_UNIFIED = "ai_settings_unified"

# Stable error codes for AI failures the occupant is told about (frontend i18n keys)
AI_ERROR_OUTPUT_LIMIT = "ai_output_limit"  # provider stopped at its output limit
AI_ERROR_CONTEXT_LIMIT = "ai_context_limit"  # the prompt did not fit the model's context window
AI_ERROR_NO_ENTITY = "ai_task_no_entity"  # no AI Task entity picked and no preferred one set
AI_ERROR_PROVIDER = "ai_provider_error"  # any other provider failure
AI_CUT_SHORT = "ai_report_cut_short"  # a reply that came back missing required sections

# The one AI client (and skill registry) every zone shares: hass.data[AI_SHARED_DATA_KEY] =
# {"client": ClaudeAPIClient, "skills": AISkillRegistry}. Install-wide, so not on a config entry (Issue #1639: each
# zone's coordinator is its entry's runtime_data). Removed with the last zone, like the panel.
AI_SHARED_DATA_KEY = f"{DOMAIN}_ai"

# Investigation report history (Issue #82)
INVESTIGATION_REPORT_HISTORY_CAP = 60

# Sensor attributes for AI status
ATTR_AI_STATUS = "ai_status"

# API paths for AI endpoints
API_AI_STATUS = f"{API_BASE}/ai_status"
API_AI_LIMITS = f"{API_BASE}/ai_limits"  # Issue #1336
API_AI_INVESTIGATE = f"{API_BASE}/ai_investigate"
API_INVESTIGATION_REPORTS = f"{API_BASE}/investigation_reports"
API_DELETE_REPORT = f"{API_BASE}/delete_report"


# ---------------------------------------------------------------------------------------------
# Defaults registry (#1230 R5c (DP-10)). ONE source of truth for "what is this setting's shipped
# default": CONFIG_METADATA[key]["default"], or CONFIG_METADATA[key]["no_default"] = True when none is
# meaningful (entity pickers, optional overrides, optional energy inputs). Each value below equals what the
# options form actually offers (config_flow.py ``default=`` / ``current.get(key, X)``); the dashboard's
# changed-from-default markers read only this. tests/test_config_metadata.py guards completeness.
# Keys whose literal CONFIG_METADATA entry already carries a "default" keep it.
# ---------------------------------------------------------------------------------------------
_METADATA_DEFAULTS: dict[str, Any] = {
    "comfort_heat": DEFAULT_COMFORT_HEAT,
    "comfort_cool": DEFAULT_COMFORT_COOL,
    "setback_heat": DEFAULT_SETBACK_HEAT,
    "setback_cool": DEFAULT_SETBACK_COOL,
    "sleep_heat": DEFAULT_SLEEP_HEAT,
    "sleep_cool": DEFAULT_SLEEP_COOL,
    "temp_unit": DEFAULT_TEMP_UNIT,
    "outdoor_temp_source": TEMP_SOURCE_WEATHER_SERVICE,
    "indoor_temp_source": TEMP_SOURCE_CLIMATE_FALLBACK,
    "sensor_polarity_inverted": False,
    CONF_AWAKE_START_EARLY: False,
    CONF_AWAY_DELAY_MINUTES: OCCUPANCY_SETBACK_MINUTES,
    CONF_ARRIVAL_GRACE_MINUTES: DEFAULT_ARRIVAL_GRACE_MINUTES,
    "manual_grace_notify": False,
    "automation_grace_notify": True,
    "fan_mode": DEFAULT_FAN_MODE,
    "nat_vent_soft_start_enabled": DEFAULT_NAT_VENT_SOFT_START_ENABLED,
    "humid_air_guard_enabled": DEFAULT_HUMID_AIR_GUARD_ENABLED,
    "humid_air_guard_ceiling_f": DEFAULT_HUMID_AIR_GUARD_CEILING_F,
    "home_toggle_invert": False,
    "vacation_toggle_invert": False,
    "guest_toggle_invert": False,
    "wake_time": "06:30:00",
    "sleep_time": "22:30:00",
    "briefing_time": "06:00:00",
    "primary_engine": DEFAULT_PRIMARY_ENGINE,
    "shadow_engine": DEFAULT_SHADOW_ENGINE,
    "learning_enabled": True,
    "weather_bias_enabled": True,
    "default_tou_lead_minutes": DEFAULT_TOU_LEAD_MINUTES,
    "aggressive_savings": False,
    "humid_overcool_enabled": DEFAULT_HUMID_OVERCOOL_ENABLED,
    "emitter_overshoot_control": DEFAULT_EMITTER_OVERSHOOT_CONTROL,
    "comfort_mode_switch_min_interval_s": 600,
    "comfort_deadband_hot_f": DEFAULT_COMFORT_DEADBAND_HOT_F,
    "comfort_deadband_warm_f": DEFAULT_COMFORT_DEADBAND_WARM_F,
    "comfort_deadband_mild_f": DEFAULT_COMFORT_DEADBAND_MILD_F,
    "comfort_deadband_cool_f": DEFAULT_COMFORT_DEADBAND_COOL_F,
    "comfort_deadband_cold_f": DEFAULT_COMFORT_DEADBAND_COLD_F,
    "comfort_family_recency_window_min": DEFAULT_COMFORT_FAMILY_RECENCY_WINDOW_MIN,
    "threshold_hot": DEFAULT_THRESHOLD_HOT,
    "threshold_warm": DEFAULT_THRESHOLD_WARM,
    "threshold_mild": DEFAULT_THRESHOLD_MILD,
    "threshold_cool": DEFAULT_THRESHOLD_COOL,
    "push_briefing": True,
    "push_door_window_pause": True,
    "push_occupancy_home": True,
    "push_entity_health": True,
    "email_briefing": True,
    "email_door_window_pause": True,
    "email_grace_expired": True,
    "email_grace_repause": True,
    "email_occupancy_home": True,
    "email_entity_health": True,
    "push_grace_expired": True,  # Issue #1881
    "push_grace_repause": True,
    "push_fireplace": True,
    "email_fireplace": True,
    "push_fireplace_heat": True,  # Issue #1897
    "email_fireplace_heat": True,
    "push_hvac_output_stall": True,
    "push_override_self_resolved": True,
    "email_override_self_resolved": True,
    "push_indoor_blind_fan": True,
    "email_indoor_blind_fan": True,
    "ai_enabled": DEFAULT_AI_ENABLED,
    "ai_backend": DEFAULT_AI_BACKEND,
    "ai_endpoint_max_tokens": DEFAULT_AI_ENDPOINT_MAX_TOKENS,
    "ai_auto_requests_per_day": DEFAULT_AI_AUTO_REQUESTS_PER_DAY,
    "ai_manual_requests_per_day": DEFAULT_AI_MANUAL_REQUESTS_PER_DAY,
    "ai_investigator_enabled": DEFAULT_AI_INVESTIGATOR_ENABLED,
    "ai_investigator_requests_per_day": DEFAULT_AI_INVESTIGATOR_RPD,
    "hvac_season": DEFAULT_HVAC_SEASON,
    CONF_FIREPLACE_OFF_WHEN_AWAY: DEFAULT_FIREPLACE_OFF_WHEN_AWAY,
    CONF_FIREPLACE_BLOWER_CIRCULATION: DEFAULT_FIREPLACE_BLOWER_CIRCULATION,
    CONF_FIREPLACE_HEAT_HOLD: DEFAULT_FIREPLACE_HEAT_HOLD,
    CONF_ROOM_IDLE_MARGIN_F: DEFAULT_ROOM_IDLE_MARGIN_F,  # config_flow._DELTA_FIELDS_F (a degF delta; test-guarded)
    CONF_BLOWER_BALANCE_LEARNING: DEFAULT_BLOWER_BALANCE_LEARNING,
    CONF_BLOWER_BALANCE_RUNS: DEFAULT_BLOWER_BALANCE_RUNS,
    CONF_BLOWER_BALANCE_START_SPREAD_F: DEFAULT_BLOWER_BALANCE_START_SPREAD_F,  # config_flow._DELTA_FIELDS_F
    CONF_BLOWER_TRIALS_WHEN_HOME: DEFAULT_BLOWER_TRIALS_WHEN_HOME,
}
_METADATA_NO_DEFAULT: frozenset[str] = frozenset(
    {
        "weather_entity",
        "climate_entity",
        "vacation_heat",
        "vacation_cool",
        CONF_SAFETY_HEAT,
        CONF_SAFETY_COOL,
        "cool_lockout_outdoor_temp",
        "heat_lockout_outdoor_temp",
        "notify_service",
        "sleep_indoor_temp_entity",
        CONF_INDOOR_HUMIDITY_ENTITY,
        CONF_SLEEP_INDOOR_HUMIDITY_ENTITY,
        CONF_OUTDOOR_HUMIDITY_ENTITY,
        CONF_SUNLIGHT_FORECAST_ENTITY,
        "door_window_sensors",
        "fan_entity",
        "fan_remote_entity",
        "fan_state_entity",
        "home_toggle_entity",
        "vacation_toggle_entity",
        "guest_toggle_entity",
        CONF_LINKED_MAIN_ZONE,  # Issue #1986
        "ai_task_entity",
        "ai_endpoint_url",
        "ai_endpoint_model",
        "ai_endpoint_api_key",
        CONF_FIREPLACE_ENTITY,
        CONF_FIREPLACE_ROOM_SENSOR,
        CONF_OUTDOOR_AIR_BLOCK_ENTITY,
        CONF_VENTILATION_ENTITY,  # Issue #1914
        CONF_VENTILATION_OUTDOOR_AIR_ENTITY,
        CONF_VENTILATION_LEVEL_ENTITY,
        CONF_AWAKE_SCHEDULE_ENTITY,  # Issue #2008
        CONF_HEATING_OUTPUT_ENTITY,  # Issue #1987
    }
)
for _key, _default in _METADATA_DEFAULTS.items():
    CONFIG_METADATA[_key].setdefault("default", _default)
for _key in _METADATA_NO_DEFAULT:
    CONFIG_METADATA[_key]["no_default"] = True
del _key, _default

# Per-room demand decision (Issue #1353, R3a PR 2; room_demand.py). All margins are internal degrees F deltas:
# 0.5 F is about 0.28 C, shown as 0.3 C; no Celsius maths happens in the decision.
# A room enters heat_needed/cool_needed only when this far past the band edge in force.
ROOM_ENTER_MARGIN_F = 0.5
# A latched room is released to satisfied only once it is this far back inside the edge.
ROOM_RELEASE_MARGIN_F = 0.5
# Minimum time a state is held after it is entered, before any change (a direct heat<->cool flip included).
ROOM_MIN_HOLD_MINUTES = 10
# A room sensor not reported for more than this long is treated as unavailable (the same 120 min as the remote
# offset sensors; exactly this long is still fresh).
ROOM_STALE_MINUTES: float = REMOTE_OFFSET_FRESHNESS_MINUTES
# A room's last held state (and when it was entered) is remembered through an unavailable / silent period of up to
# this many minutes, so a short sensor dropout (a battery blip, a radio gap) does not wipe the hysteresis and the
# minimum hold. Exactly this long is still remembered; longer and the room starts fresh. Minutes, no temperature unit.
ROOM_DROPOUT_GRACE_MINUTES = 15

# Register balance advice (Issue #1353, R3a PR 5; room_balance.py). Display only: it never moves a register.
# The window the advice looks back over.
ROOM_BALANCE_WINDOW_DAYS = 7
# A season (heating or cooling) needs at least this many observed hours in the window before a room gets advice.
ROOM_BALANCE_MIN_HOURS = 6.0
# A room whose mean offset from the main sensor, while the system runs, is this far or farther from it gets a hint:
# 1.5 F internally; 0.8 C is the same limit as shown in a Celsius zone (the number the balancing guide quotes).
ROOM_BALANCE_LIMIT_F = 1.5
ROOM_BALANCE_LIMIT_C = 0.8
# Two consecutive chart rows further apart than this are a gap (a restart, an outage): that stretch is not counted.
ROOM_BALANCE_MAX_GAP_MINUTES = 60
# Width of one point of a room's sparkline.
ROOM_BALANCE_TREND_STEP_MINUTES = 180
# Issue #1353 step 4 (#1587): a heating or cooling run this long or longer is a LONG run. Long runs (cold days)
# show about twice the offset of short ones for a room near or far from the air handler, so the advice keeps the
# time-weighted mean over every run (stable across the weather) and uses the split only to say why a room is off:
# a gap that grows on long runs points at distance / duct length, one that stays the same points at the register.
ROOM_BALANCE_LONG_RUN_MINUTES = 15
# The long-run offset counts as "grows" at this multiple of the short-run offset (same sign), once each regime has this
# many observed hours.
ROOM_BALANCE_GROWTH_RATIO = 1.5
ROOM_BALANCE_REGIME_MIN_HOURS = 1.0
# At most this many register suggestions at a time (change one or two, then give it a week).
ROOM_BALANCE_MAX_SUGGESTIONS = 2
# Issue #1930: the register advice comes from how far a room sits from its own target BETWEEN heating (or cooling) runs
# over the window, time weighted (0 inside the target). A room this far below (or above) it on average gets a hint:
# 0.5 F internally, 0.3 C as shown in a Celsius zone. Smaller than the heating-time limit because the room's own
# target already absorbs the normal drift.
ROOM_BALANCE_BETWEEN_LIMIT_F = 0.5
ROOM_BALANCE_BETWEEN_LIMIT_C = 0.3
# The between-runs numbers over the last 24 hours need this many observed hours (the 7-day ones need
# ROOM_BALANCE_MIN_HOURS) before they are shown as more than "learning".
ROOM_BALANCE_BETWEEN_MIN_HOURS_24H = 6.0
# The Rooms timeline (strips, heating runs, steering line) covers the last this many hours.
ROOM_BALANCE_DAY_HOURS = 24
