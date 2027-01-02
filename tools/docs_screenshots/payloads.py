"""The README screenshots' data: one made-up house (zone "Main floor", four rooms) through a simulated winter week.

Nothing here comes from a real home. The past week is a small physics simulation (seeded, so every run is identical);
the plan ahead is the real ``operation_timeline.build_timeline`` on that house, the Rooms section is the real
``room_balance.build_room_balance``, and every sentence the backend would send is rendered from the real message
catalog (``i18n.Msg``). The rest are hand-built answers in the shapes ``api.py`` returns, sized to the same house.

Usage (from the repository root):
    python tools/docs_screenshots/payloads.py OUT_DIR
    node tools/docs_screenshots/shoot.cjs custom_components/climate_advisor/frontend OUT_DIR docs/screenshots
    python tools/docs_screenshots/assistant_demo.py OUT_DIR       (the assistant demo GIF, from the same house)
    node tools/docs_screenshots/assistant_demo.cjs OUT_DIR docs/screenshots

OUT_DIR gets one JSON file per API answer: ``<endpoint>.json``, or ``<endpoint>.<key>-<value>[.<key>-<value>].json``
(query keys sorted, ``entry_id`` left out) when the dashboard asks the same endpoint with different queries.
"""

import json
import math
import random
import sys
from datetime import UTC, datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, "tests")
import conftest  # noqa: E402, F401  (the Home Assistant stubs)

from custom_components.climate_advisor import i18n  # noqa: E402
from custom_components.climate_advisor import operation_timeline as ot  # noqa: E402
from custom_components.climate_advisor import room_balance as rb  # noqa: E402
from custom_components.climate_advisor import timeline_surfaces as tsurf  # noqa: E402
from custom_components.climate_advisor.awake_schedule import AWAKE_WEEK_KEY  # noqa: E402
from custom_components.climate_advisor.comfort_periods import LivePeriods, stored_periods  # noqa: E402
from custom_components.climate_advisor.schedule_week import build_schedule_week  # noqa: E402
from custom_components.climate_advisor.week_schedule import WEEKDAYS, week_from_response  # noqa: E402

# ------------------------------------------------------------------------------------------------ the past week
# This block is the Rooms screenshot's simulation, unchanged (same seed, same random draws in the same order), so the
# Rooms picture stays the same; it also records every 5-minute step for the chart.
random.seed(7)
TZ = -6  # local = UTC-6 (the page runs in America/Chicago)
NOW = datetime(2026, 1, 15, 22, 0, tzinfo=UTC)  # 4 PM local, a Thursday
MAIN = "sensor.thermostat"
LIV, KIT, BED, OFF = "liv0" * 8, "kit0" * 8, "bed0" * 8, "off0" * 8
ROOMS = [
    {"id": LIV, "name": "Living room", "sensor": "sensor.living_room", "priority": "high"},
    {"id": KIT, "name": "Kitchen", "sensor": "sensor.kitchen"},
    {"id": BED, "name": "Bedroom", "sensor": "sensor.bedroom", "target_offset": -2.0},
    {"id": OFF, "name": "Office", "sensor": "sensor.office"},
]
# room offset from the main sensor: (between runs, while heating)
OFFS = {LIV: (-2.1, 0.1), KIT: (0.3, 0.6), BED: (-1.2, -0.2), OFF: (-2.6, 1.7)}


def local_h(t):
    return ((t.hour + TZ) % 24) + t.minute / 60


def band(t):
    h = local_h(t)
    day = 6.5 <= h < 22
    return (68.0, 74.0) if day else (65.0, 74.0)


def steer(t, rooms_low):
    h = local_h(t)
    if h >= 22 or h < 6.5:
        return ("bedroom", [BED], 1.0)
    if 8 <= h < 22 and rooms_low:
        return ("rooms", [LIV, KIT], 1.5 if 15 <= h < 21 else 1.0)
    return None


def outdoor_at(t):
    return 30 + 10 * math.sin((local_h(t) - 9) / 24 * 2 * math.pi)


rows, history, trace = [], [], []
start = NOW - timedelta(days=7)
t, T, heating = start, 68.4, False
step = timedelta(minutes=5)
last_row = None
while t <= NOW:
    lo, hi = band(t)
    outdoor = 30 + 10 * math.sin((local_h(t) - 9) / 24 * 2 * math.pi)
    s = steer(t, True)
    push = s[2] if s else 0.0
    setpoint = lo + push
    if heating and setpoint + 0.6 <= T:
        heating = False
    elif not heating and setpoint - 0.4 >= T:
        heating = True
    T += (0.22 if heating else 0) - (T - outdoor) * 0.0022 + random.uniform(-0.02, 0.02)
    trace.append({"t": t, "T": T, "heating": heating, "setpoint": setpoint, "lo": lo, "hi": hi, "push": push})
    if last_row is None or t - last_row >= timedelta(minutes=30):
        temps = {}
        for rid, (idle, heat) in OFFS.items():
            temps[rid] = round(T + (heat if heating else idle) + random.uniform(-0.15, 0.15), 1)
        row = {
            "ts": t.isoformat(),
            "hvac": "heating" if heating else "idle",
            "indoor_sensors": {MAIN: round(T, 1)},
            "room_temps": temps,
            "lower": lo,
            "upper": hi,
            "occupancy": "home",
            "setpoint": round(setpoint, 1),
        }
        if s and s[0] in ("rooms", "bedroom"):
            row["steer_by"] = {"ids": s[1], "push_f": s[2]}
        rows.append(row)
        if t >= NOW - timedelta(hours=24):
            history.append({"ts": t.isoformat(), "setpoint": round(setpoint, 1), "push": push})
        last_row = t
    t += step

# ------------------------------------------------------------------------------------------------ Rooms (real builder)
live = {}
for rid, (idle, heat) in OFFS.items():
    temp = round(T + (heat if heating else idle), 1)
    room = next(r for r in ROOMS if r["id"] == rid)
    off = room.get("target_offset", 0.0)
    lo, hi = band(NOW)
    live[rid] = rb.LiveRoom(
        state="ok", temp_f=temp, target_low_f=lo + off, target_high_f=hi + off, in_use=True, minutes_outside_target=None
    )
p = rb.build_room_balance(
    rows=rows,
    rooms=ROOMS,
    main_entity=MAIN,
    live=live,
    unit="fahrenheit",
    now=NOW,
    zone_hvac_action="heating" if heating else "idle",
)
# who steers now (Living room and Kitchen, below their target); the assistant demo reads the same inputs
STEERING_NOW_INPUTS = rb.SteeringNowInputs(
    who=("rooms", (LIV, KIT), 1.5),
    occupancy="home",
    loop_context="rooms:heat",
    loop_comfort_target_f=68.0,
    loop_commanded_f=69.5,
    loop_offset_f=1.5,
    loop_reading_f=None,
    rooms_reading_f=67.4,
    rooms_target_f=68.0,
    rooms_comfort_target_f=68.0,
    rooms_reason=None,
    wake_time="06:30:00",
)
p["steering_now"] = rb.steering_now(STEERING_NOW_INPUTS, "fahrenheit")
p.update({"heating_system": "forced_air", "bedroom_room_id": BED, "wake_time": "06:30:00"})
p["blower_balance"] = {
    "learning": True,
    "context": "heating|closed|after_run",
    "trial": None,
    "trials_today": 0,
    "runs_needed": 5,
    "runs": True,
    "would_help": True,
    "balancing": False,
    "verdicts": {
        "heating|closed|after_run": {"verdict": "helps", "runs": 7, "mean_f": 0.9, "vacation_only": False},
        "heating|closed|30_120": {"verdict": "helps", "runs": 5, "mean_f": 0.6, "vacation_only": False},
        "heating|closed|longer": {"verdict": "no_help", "runs": 6, "mean_f": 0.1, "vacation_only": False},
        "heating|open|after_run": {"verdict": "unknown", "runs": 2, "mean_f": 0.4, "vacation_only": False},
    },
}
p["steering"] = {
    "active": True,
    "reason": None,
    "loop_state": "tracking",
    "group": "heating",
    "comfort_target": 68.0,
    "setpoint": 69.5,
    "offset": 1.5,
    "groups": {
        "heating": {"average": 67.4, "target": 68.0, "active_ids": [LIV, KIT], "used_ids": [LIV, KIT]},
        "cooling": {"average": None, "target": 76.0, "active_ids": [], "used_ids": []},
    },
    "rooms": [{"id": LIV, "drives": "heat"}, {"id": KIT, "drives": "heat"}, {"id": BED, "drives": "both"}],
    "history": {
        "hours": 24,
        "start": (NOW - timedelta(hours=24)).isoformat(),
        "end": NOW.isoformat(),
        "points": history,
    },
}
ROOMS_PAYLOAD = p

# ------------------------------------------------------------------------------------------------ the rest of the house
# Everything below draws from its own generator, so it never changes the Rooms data above.
rng = random.Random(11)
LOCAL = timezone(timedelta(hours=TZ))
NOW_L = NOW.astimezone(LOCAL)
UNIT = "fahrenheit"
ZONE = "main_floor"
SYM = "°F"
WAKE, SLEEP, BRIEFING = time(6, 30), time(22, 0), time(6, 0)
VERSION = json.loads(Path("custom_components/climate_advisor/manifest.json").read_text(encoding="utf-8"))["version"]
SERVICE_BIAS = 2.0  # the weather service forecasts this much warmer than the house's own outdoor sensor
# Yesterday someone aired the house out: a window open for 40 minutes around midday, between two heating runs
WINDOW_OPEN = (datetime(2026, 1, 14, 18, 35, tzinfo=UTC), datetime(2026, 1, 14, 19, 15, tzinfo=UTC))
HUM_IN, HUM_OUT = 34.0, 62.0
SENSOR_META = [
    {
        "id": MAIN,
        "name": "Hallway",
        "role": "thermostat",
        "role_code": "thermostat",
        "role_msg": {"key": "status.sensor_role.thermostat", "params": {}},
        "primary": True,
    }
]
BEDROOM_SENSOR = {  # the zone's bedroom sensor (the Bedroom room's own sensor), on the Status tab only
    "id": "sensor.bedroom",
    "name": "Bedroom",
    "role": "bedroom sensor",
    "role_code": "bedroom_sensor",
    "role_msg": {"key": "status.sensor_role.bedroom_sensor", "params": {}},
    "primary": False,
}
THERMAL = {  # what the learner holds for this house (degrees F per hour), matching the simulation above
    "k_passive": -0.027,
    "k_active_heat": 3.4,
    "k_active_cool": -4.2,
    "k_solar": 0.35,
    "solar_phase_offset_h": 1.5,
    "k_vent_window": -0.11,
    "confidence": "high",
    "confidence_k_passive": "high",
    "observation_count_heat": 64,
    "observation_count_cool": 0,
    "observation_count_passive": 87,
    "observation_count_vent_window": 9,
    "observation_count_solar": 31,
    "swing_heat_f": 0.5,
}


def loc(t):
    return t.astimezone(LOCAL)


def iso(t):
    return loc(t).replace(microsecond=0).isoformat()


def r1(v):
    return None if v is None else round(v, 1)


def msg_text(msg):
    return ot.render_msg(msg, "en")


def temp(f, d=0):
    return i18n.Temp(f, UNIT, d)


def hourly_forecast(hours):
    """The weather service's hourly forecast from now (the same daily swing, a bit warmer, cooling off by Saturday)."""
    out = []
    for i in range(hours):
        at = NOW + timedelta(hours=i)
        drift = -min(i, 48) * 0.06  # a colder spell coming in
        out.append((loc(at), round(outdoor_at(at) + SERVICE_BIAS + drift, 1)))
    return out


# ------------------------------------------------------------------------------------------------ the plan ahead
def band_at(at, occ):
    h = at.hour + at.minute / 60
    if 6.5 <= h < 22:
        return ot.BandSpec(68.0, 74.0, "floor", "comfort")
    return ot.BandSpec(65.0, 74.0, "floor", "sleep")


FORECAST = hourly_forecast(7 * 24)
snap = ot.TimelineSnapshot(
    now=NOW_L,
    unit=UNIT,
    zone=ZONE,
    wake_time=WAKE,
    sleep_time=SLEEP,
    band_at=band_at,
    day_modes={(NOW_L + timedelta(days=i)).date(): "heat" for i in range(8)},
    day_type="cold",
    briefing_time=BRIEFING,
    indoor=round(T, 1),
    indoor_primary=round(T, 1),
    outdoor=round(outdoor_at(NOW), 1),
    thermostat_mode="heat",
    hourly=FORECAST,
    forecast_age_h=0.4,
    thermal_model=THERMAL,
    comfort_cool=74.0,
)
TL = ot.build_timeline(snap)
timeline = tsurf.timeline_api_payload(ot.to_dict(TL), ot.detail_dict(TL), UNIT, lambda v, u: round(v, 1), "en")
timeline["current_hold"] = None
timeline["strips"] = tsurf.strip_spans(TL, NOW_L, "en")
PLAN_PATH = [
    (datetime.fromisoformat(p["ts"]), p["temp_f"]) for p in timeline["path"] if p.get("sensor", "_ca") == "_ca"
]


def plan_temp(at):
    """The plan path's temperature nearest ``at`` (None past its end)."""
    best = None
    for ts, v in PLAN_PATH:
        if abs((ts - at).total_seconds()) <= 450:
            best = v
    return best


# ------------------------------------------------------------------------------------------------ chart rows (the log)
def chart_rows(since):
    """The chart log as the backend writes it: a row at every heating change and at least every 30 minutes."""
    out, last, prev = [], None, None
    for k, s in enumerate(trace):
        t0 = s["t"]
        if t0 < since:
            continue
        win = WINDOW_OPEN[0] <= t0 < WINDOW_OPEN[1]
        if not (last is None or t0 - last >= timedelta(minutes=30) or (s["heating"], win) != prev):
            continue
        out_f = outdoor_at(t0) + math.sin(k / 7.0) * 0.4
        svc = outdoor_at(t0) + SERVICE_BIAS
        pred4 = s["T"] + 0.4 * math.sin(k / 11.0) - (0.3 if s["heating"] else -0.1)
        row = {
            "ts": iso(t0),
            "hvac": "heating" if s["heating"] else "idle",
            "fan": False,
            "indoor": r1(s["T"]),
            "outdoor": r1(out_f),
            "pred_outdoor": r1(svc),
            "pred_indoor": r1(pred4),
            "setpoint": r1(s["setpoint"]),
            "fan_running": False,
            "nat_vent_active": False,
            "lower": s["lo"],
            "upper": s["hi"],
            "nat_vent_target": None,
            "windows_open": win,
            "windows_recommended": False,
            "windows_planned": False,
            "occupancy": "home",
            "override": False,
            "humidity": r1(HUM_IN + 2 * math.sin(k / 40.0)),
            "outdoor_humidity": r1(HUM_OUT + 10 * math.sin(k / 30.0)),
        }
        out.append(row)
        last, prev = t0, (s["heating"], win)
    return out


RANGE_HOURS = {"6h": 6, "12h": 12, "24h": 24, "3d": 72, "7d": 168}


def thermal_model():
    lh = {
        "passive_decay": {"attempts": 120, "committed": 87, "skipped": 6, "ended": 27, "rejections": {"poor_fit": 6}},
        "solar_gain": {"attempts": 44, "committed": 31, "skipped": 13, "rejections": {"insufficient_decay": 13}},
        "hvac_heat": {"attempts": 79, "committed": 64, "skipped": 15, "rejections": {"hvac_run_too_short": 15}},
        "vent_window_decay": {"attempts": 14, "committed": 9, "skipped": 0, "ended": 5, "rejections": {}},
    }
    return {
        "confidence": "high",
        "confidence_k_passive": "high",
        "observation_count_heat": THERMAL["observation_count_heat"],
        "observation_count_cool": 0,
        "observation_count_passive": THERMAL["observation_count_passive"],
        "observation_count_vent_window": THERMAL["observation_count_vent_window"],
        "observation_count_vent_fan": 0,
        "observation_count_solar": THERMAL["observation_count_solar"],
        "heating_rate": THERMAL["k_active_heat"],
        "cooling_rate": abs(THERMAL["k_active_cool"]),
        "unit": UNIT,
        "k_passive": THERMAL["k_passive"],
        "k_vent_window": THERMAL["k_vent_window"],
        "k_vent_fan": None,
        "k_solar": THERMAL["k_solar"],
        "solar_phase_offset_h": THERMAL["solar_phase_offset_h"],
        "avg_r_squared_passive": 0.82,
        "last_observation_date": NOW_L.date().isoformat(),
        "swing_heat": 0.5,
        "swing_cool": 1.5,
        "swing_heat_raw": 0.5,
        "swing_heat_measured": True,
        "swing_cool_measured": False,
        "observation_count_swing_heat": 41,
        "observation_count_swing_cool": 0,
        "confidence_swing_heat": "high",
        "confidence_swing_cool": "none",
        "learning_health": lh,
    }


def chart_data(range_str):
    hours = RANGE_HOURS[range_str]
    log = chart_rows(NOW - timedelta(hours=hours))
    ahead = [NOW + timedelta(minutes=15 * i) for i in range(1, 4 * 48 + 1)]
    hourly_ahead = [NOW + timedelta(hours=i) for i in range(0, 120)]
    fc = dict((ts, v) for ts, v in FORECAST)
    # v4's 4 h-ahead (and other leads') predictions of the past: the reading, missed by a little
    hours_past = [s for s in trace if s["t"] >= NOW - timedelta(hours=hours) and s["t"].minute == 0]
    past = {}
    for lead, amp in (("1h", 0.2), ("4h", 0.35), ("12h", 0.6), ("24h", 0.8)):
        past[lead] = [
            {"ts": iso(s["t"]), "temp": r1(s["T"] - 0.2 + amp * math.sin(k / 3.0 + len(lead)))}
            for k, s in enumerate(hours_past)
        ]
    fut = [{"ts": iso(a), "temp": plan_temp(a)} for a in ahead if plan_temp(a) is not None]
    # no plan: the house drifts toward the outdoor temperature with nothing running
    base, tb = [], T
    for a in ahead:
        tb += (outdoor_at(a) - tb) * (-THERMAL["k_passive"]) * 0.25
        base.append({"ts": iso(a), "temp": r1(tb)})
    corrected_past = [{"ts": e["ts"], "temp": r1(e["pred_outdoor"] - SERVICE_BIAS + 0.2)} for e in log]
    corrected_fut = [{"ts": iso(a), "temp": r1(fc[loc(a)] - SERVICE_BIAS + 0.2)} for a in hourly_ahead if loc(a) in fc]
    target_band = [{"ts": iso(a), "lower": band_at(loc(a), "home").floor, "upper": 74.0} for a in hourly_ahead]
    runs_at = set()
    for r in timeline["detail"]["runs"]:
        a, b = datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"])
        for a2 in hourly_ahead:
            if a <= loc(a2) < b:
                runs_at.add(a2)
    return {
        "predicted_indoor": [{"ts": iso(a), "temp": r1((plan_temp(a) or 68) + 0.3)} for a in ahead[::2]],
        "forecast_outdoor": [{"ts": iso(a), "temp": fc[loc(a)]} for a in hourly_ahead if loc(a) in fc],
        "actual_outdoor": [{"time": e["ts"], "temp": e["outdoor"]} for e in log],
        "actual_indoor": [{"time": e["ts"], "temp": e["indoor"]} for e in log],
        "current_hour": NOW_L.hour + NOW_L.minute / 60,
        "thermal_model": thermal_model(),
        "state_log": log,
        "target_band": target_band,
        "predicted_setpoint": [{"ts": iso(a), "setpoint": band_at(loc(a), "home").floor} for a in hourly_ahead],
        "historical_setpoint": [{"ts": e["ts"], "setpoint": e["setpoint"]} for e in log],
        "defense_lines": [{"ts": iso(a), "heat": band_at(loc(a), "home").floor, "cool": 74.0} for a in hourly_ahead],
        "predicted_activity": [
            {"ts": iso(a), "hvac_mode": "heat", "fan_active": False, "windows_recommended": False} for a in hourly_ahead
        ],
        "effective_target_history": [{"ts": e["ts"], "target": e["lower"]} for e in log],
        "effective_target_forecast": [{"ts": iso(a), "target": band_at(loc(a), "home").floor} for a in hourly_ahead],
        "commanded_setpoint_history": [{"ts": e["ts"], "target": e["setpoint"]} for e in log],
        "indoor_sensors": SENSOR_META,
        "actual_indoor_sensors": {MAIN: [{"time": e["ts"], "temp": e["indoor"]} for e in log]},
        "v4": {
            "ready": True,
            "reason": "ok",
            "scores": {"v4_best_rows": 5, "scored_rows": 6, "rows": 6},
            "model": {"confidence": "medium", "fitted_at": iso(NOW - timedelta(hours=9))},
            "leads": ["1h", "4h", "12h", "24h"],
            "sensors": ["_ca", MAIN],
            "future": {"_ca": fut, MAIN: fut},
            "future_at": iso(NOW - timedelta(minutes=4)),
            "baseline": {"_ca": base, MAIN: base},
            "past": {"_ca": past, MAIN: past},
            "breaks": {"_ca": []},
            "corrected_outdoor": {"past": corrected_past, "future": corrected_fut},
        },
        "ca_swaps": [],
        "prediction_engines": {
            "primary": "v4",
            "shadow": None,
            "engines": [
                {
                    "id": "v3",
                    "label": "v3",
                    "running": True,
                    "primary": False,
                    "shadow": False,
                    "usable": True,
                    "confidence": "high",
                },
                {
                    "id": "v4",
                    "label": "v4",
                    "running": True,
                    "primary": True,
                    "shadow": False,
                    "usable": True,
                    "confidence": "medium",
                },
            ],
            "primary_state": "ready",
            "fallback": False,
            "fitting": False,
            "text": "",
            "control": {"engine": "v4", "source": "v4", "ready": True, "text": ""},
        },
        "schedule_estimate": [],
        "outdoor_humidity_forecast": [{"ts": iso(a), "value": 65.0} for a in hourly_ahead],
        "outdoor_feelslike_forecast": [],
        "capabilities": {
            "v4_running": True,
            "outdoor_sensor": True,
            "fan": False,
            "door_sensors": True,
            "occupancy": True,
            "humidity_indoor": True,
            "humidity_outdoor": True,
        },
        "unit": UNIT,
    }


# ------------------------------------------------------------------------------------------------ days and runs
def day_stats(day):
    """One local day of the simulation: heating minutes and runs, average indoor, minutes below the band."""
    pts = [s for s in trace if loc(s["t"]).date() == day]
    heat = sum(5 for s in pts if s["heating"])
    runs, prev = [], False
    for s in pts:
        if s["heating"] and not prev:
            runs.append(0)
        if s["heating"]:
            runs[-1] += 5
        prev = s["heating"]
    below = sum(5 for s in pts if s["T"] < s["lo"] - 0.5)
    outs = [outdoor_at(s["t"]) for s in pts]
    return {
        "heat_min": heat,
        "runs": runs,
        "avg": round(sum(s["T"] for s in pts) / len(pts), 1) if pts else None,
        "below": below,
        "hi": round(max(outs)) if outs else None,
        "lo": round(min(outs)) if outs else None,
    }


TODAY, YDAY, TMRW = NOW_L.date(), NOW_L.date() - timedelta(days=1), NOW_L.date() + timedelta(days=1)


def day_record(day, stats, today=False):
    return {
        "date": day.isoformat(),
        "day_type": "cold",
        "trend_direction": "cooling" if today else "stable",
        "windows_recommended": False,
        "window_open_time": None,
        "window_close_time": None,
        "hvac_mode_recommended": "heat",
        "windows_physically_opened": day == YDAY,
        "window_physical_open_time": iso(WINDOW_OPEN[0]) if day == YDAY else None,
        "window_physical_close_time": iso(WINDOW_OPEN[1]) if day == YDAY else None,
        "windows_opened": False,
        "window_open_actual_time": None,
        "window_close_actual_time": None,
        "hvac_runtime_minutes": float(stats["heat_min"]),
        "hvac_heat_runtime_minutes": float(stats["heat_min"]),
        "hvac_cool_runtime_minutes": 0.0,
        "thermostat_fan_only_runtime_minutes": 0.0,
        "occupancy_away_minutes": 0.0 if today else 95.0,
        "occupancy_mode": "home",
        "door_window_pause_events": 0,
        "manual_overrides": 0,
        "override_details": [],
        "avg_indoor_temp": None if today else stats["avg"],
        "comfort_violations_minutes": float(stats["below"]),
        "estimated_cost": None if today else round(stats["heat_min"] / 60 * 0.62, 2),
        "suggestion_sent": [],
        "suggestion_response": None,
        "forecast_high_f": stats["hi"] + 1 if stats["hi"] is not None else None,
        "forecast_low_f": stats["lo"] + 1 if stats["lo"] is not None else None,
        "observed_high_f": None if today else stats["hi"],
        "observed_low_f": None if today else stats["lo"],
        "setback_heat_applied_f": None if today else 65.0,
        "setback_cool_applied_f": None,
        "setback_depth_f": None if today else 3.0,
        "setback_skipped_reason": None,
        "pre_condition": True,
    }


Y_STATS, T_STATS = day_stats(YDAY), day_stats(TODAY)
WEEK = [day_stats(NOW_L.date() - timedelta(days=i)) for i in range(1, 7)]
AVG_RUNTIME = round(sum(d["heat_min"] for d in WEEK) / len(WEEK), 1)


def learning():
    bias = i18n.Msg(
        "learning.suggestion.forecast_bias_significant", delta=i18n.TempDelta(2.0, UNIT, 1), direction="higher"
    )
    tmrw = [d for d in timeline["detail"]["days"] if d.get("date") == TMRW.isoformat()]
    hi = tmrw[0].get("expected_high") if tmrw else None
    lo = tmrw[0].get("expected_low") if tmrw else None
    return {
        "today_record": day_record(TODAY, T_STATS, today=True),
        "yesterday_record": day_record(YDAY, Y_STATS),
        "tomorrow_plan": {
            "date": TMRW.isoformat(),
            "day_type": "cold",
            "trend_direction": "cooling",
            "hvac_mode": "heat",
            "windows_recommended": False,
            "window_open_time": None,
            "window_close_time": None,
            "pre_condition": True,
            "expected_high": hi if hi is not None else 38.0,
            "expected_low": lo if lo is not None else 19.0,
        },
        "today_live": {
            "observed_high_f": round(max(outdoor_at(s["t"]) for s in trace if loc(s["t"]).date() == TODAY), 1),
            "observed_low_f": round(min(outdoor_at(s["t"]) for s in trace if loc(s["t"]).date() == TODAY), 1),
            "avg_indoor_f": T_STATS["avg"],
            "windows_recommended_now": False,
            "forecast_windows_recommended": False,
            "plan_windows": [],
        },
        "suggestions": [{"key": "forecast_bias_significant", "text": msg_text(bias), "text_msg": bias.to_wire()}],
        "compliance": {
            "status": "active",
            "days_recorded": 46,
            "window_days": 14,
            "window_compliance": 1.0,
            "window_compliance_denominator": 2,
            "avg_daily_hvac_runtime_minutes": AVG_RUNTIME,
            "avg_daily_thermostat_fan_only_runtime_minutes": 0.0,
            "comfort_score": 0.96,
            "total_manual_overrides": 3,
            "pending_suggestions": 1,
        },
        "comfort_range_low": 68.0,
        "comfort_range_high": 74.0,
        "cost_configured": True,
        # Issue #2179: a week of the comfort periods in the week calendar, and the blower balancing of the Rooms picture
        "features_week": {
            "since": iso(NOW - timedelta(days=46)),
            "rows": [
                {"id": "comfort_period", "times": 8, "now": False, "minutes": 1860, "ran_min": 640},
                {
                    "id": "start_early",
                    "times": 7,
                    "now": False,
                    "minutes": 310,
                    "ran_min": 285,
                    "ready": 6,
                    "checked": 7,
                },
                {"id": "blower_balancing", "times": 9, "now": False},
            ],
        },
        "second_thermostat": None,
        "whole_house_fan": False,
        "unit": UNIT,
    }


def engines():
    def row(key, kind, value, source="v4"):
        return {"key": key, "kind": kind, "value": value, "source": source}

    return {
        "k_passive": {"active": True, "value": THERMAL["k_passive"], "confidence": "high"},
        "k_solar": {"active": True, "value": THERMAL["k_solar"], "confidence": "medium"},
        "solar_phase_offset_h": {"active": True, "value": THERMAL["solar_phase_offset_h"]},
        "k_vent_window": {"active": True, "value": THERMAL["k_vent_window"]},
        "k_vent_fan": {"active": False, "value": None},
        "k_active_hvac": {"active": True, "value": {"heat": 3.4, "cool": -4.2}, "confidence": "high"},
        "ode_version": "v3",
        "physics_eligible": True,
        "physics_eligible_reason": "k_passive + confidence=high",
        "unit": UNIT,
        "v4": {"confidence": "ok", "span_days": 30, "prediction_engines": {"primary": "v4", "shadow": "v3"}},
        "decisions": [
            row("confidence", "grade", "high"),
            row("k_passive", "per_hour", -0.028),
            row("k_active_heat", "rate", 3.5),
            row("k_active_cool", "rate", None, "none"),
            row("k_solar", "rate", 0.35),
            row("solar_phase_offset_h", "hours", 1.5),
            row("k_vent_window", "per_hour", -0.11),
            row("k_vent_fan", "per_hour", None, "none"),
            {
                "key": "cycle_heat",
                "mode": "heat",
                "kind": "cycle",
                "source": "cycle",
                "q": 3.4,
                "sd_q": 0.3,
                "grade": "high",
                "coast_area_f": 0.4,
                "k_p_cycle": -0.027,
                "ne": 64,
                "n_cycles": 71,
                "resolution_f": 0.1,
                "applied": True,
                "coarse_sensor": None,
            },
        ],
    }


def control_quality(window_days):
    stats = [T_STATS] if window_days == 1 else WEEK
    runs = [r for d in stats for r in d["runs"]]
    heat = sum(d["heat_min"] for d in stats)
    runs_sorted = sorted(runs)
    median = runs_sorted[len(runs_sorted) // 2] if runs_sorted else None
    return {
        "samples": {
            "mode_changes": 2 * window_days,
            "chart_entries": 70 * window_days,
            "coverage_hours": 24.0 * window_days,
        },
        "misarmed": {"minutes": 0.0, "episodes": 0, "longest_minutes": 0.0, "percent_of_window": 0.0},
        "mode_changes": {"count": 0, "per_day": 0.0, "edge_to_armed_latency_s": {"median": None, "max": None, "n": 0}},
        "runtime": {
            "heating": {
                "minutes": float(heat),
                "runs": len(runs),
                "median_run_minutes": median,
                "short_runs_lt_10m": sum(1 for r in runs if r < 10),
            },
            "cooling": {"minutes": 0.0, "runs": 0, "median_run_minutes": None, "short_runs_lt_10m": 0},
        },
        "run_context": {
            "cooling_minutes_house_gaining_heat": 0.0,
            "cooling_minutes_passive_loss": 0.0,
            "heating_minutes_house_losing_heat": float(heat),
            "heating_minutes_passive_gain": 0.0,
        },
        "would_have_deferred": {"cooling_minutes": 0.0, "heating_minutes": 0.0},
        "prediction_error": {
            "horizons": {
                "30m": {"mean_abs_f": 0.3, "mean_signed_f": 0.1, "n": 46},
                "60m": {"mean_abs_f": 0.4, "mean_signed_f": 0.1, "n": 45},
                "120m": {"mean_abs_f": 0.6, "mean_signed_f": -0.1, "n": 43},
            },
            "archive_lead": {"mean_abs_f": 0.8, "mean_signed_f": -0.2, "n": 41},
        },
        "settling_guard": {
            "hold_episodes": 0,
            "hold_minutes_total": 0.0,
            "median_hold_minutes": None,
            "outcomes": {"recovered": 0, "switched": 0, "lapsed": 0, "open": 0},
            "recovered_share": None,
            "max_depth_f": None,
            "holds_by_zone": {"breach": 0, "margin": 0, "unknown": 0},
            "holds_by_model_confidence": {"none": 0, "low": 0, "medium": 0, "high": 0, "unknown": 0},
            "mode_writes": {"by_reason": {"selector": 1}},
        },
    }


def event_log(hours):
    events = []
    for s, nxt in zip(trace, trace[1:], strict=False):
        if s["t"] < NOW - timedelta(hours=hours):
            continue
        if nxt["heating"] != s["heating"]:
            events.append(
                {
                    "time": iso(nxt["t"]),
                    "type": "hvac_action_changed",
                    "from_action": "heating" if s["heating"] else "idle",
                    "to_action": "heating" if nxt["heating"] else "idle",
                    "indoor_f": r1(nxt["T"]),
                    "outdoor_f": r1(outdoor_at(nxt["t"])),
                }
            )
    return {
        "events": events,
        "total": len(events),
        "hours": hours,
        "is_truncated": False,
        "oldest_available": iso(NOW - timedelta(days=7)),
        "diagnostics": {
            "version": VERSION,
            "control_quality": {
                "schema": 3,
                "generated_at": NOW.isoformat(),
                "temp_unit": UNIT,
                "windows": {"24h": control_quality(1), "7d": control_quality(7)},
            },
            "promise_stats": {},
        },
    }


# ------------------------------------------------------------------------------------------------ status
def status():
    first = next(s for s in TL.steps if s.ts > NOW_L and s.kind.value != "briefing_send")
    nxt = tsurf.next_automation_label_msg(first, UNIT)
    keep = i18n.Msg("status.next_action.keep_closed_hold_heat", outdoor=temp(round(outdoor_at(NOW))), floor=temp(68))
    when = i18n.Msg("status.clock", t=i18n.Time(first.ts))
    auto = i18n.Msg("status.auto.active")
    contacts = [
        {
            "entity_id": "binary_sensor.front_door",
            "friendly_name": "Front door",
            "open": False,
            "unreadable": False,
            "last_reading": "closed",
            "treated_as": "closed",
        },
        {
            "entity_id": "binary_sensor.back_door",
            "friendly_name": "Back door",
            "open": False,
            "unreadable": False,
            "last_reading": "closed",
            "treated_as": "closed",
        },
        {
            "entity_id": "binary_sensor.windows",
            "friendly_name": "Windows",
            "open": False,
            "unreadable": False,
            "last_reading": "closed",
            "treated_as": "closed",
        },
    ]
    return {
        "version": VERSION,
        "language": "en",
        "day_type": "cold",
        "trend_direction": "cooling",
        "trend_magnitude": 2.6,
        "hvac_mode": "heat",
        "hvac_action": "heating" if heating else "idle",
        "hvac_runtime_today": float(T_STATS["heat_min"]),
        "current_setpoint": 69.5,
        "target_temp_low": None,
        "target_temp_high": None,
        "indoor_temp": r1(T),
        # the bedroom sensor's reading is a line on the Room steering card
        "indoor_sensors_now": {MAIN: r1(T), BEDROOM_SENSOR["id"]: rows[-1]["room_temps"][BED]},
        "indoor_sensors_meta": [*SENSOR_META, BEDROOM_SENSOR],
        "indoor_sensors_now_at": NOW.isoformat(),
        "weather_service_now": r1(outdoor_at(NOW) + SERVICE_BIAS),
        "sleep_indoor_sensor_active": False,
        "outdoor_temp": r1(outdoor_at(NOW)),
        "unit": UNIT,
        "automation_status": msg_text(auto),
        "status_code": "active",
        "automation_status_msg": auto.to_wire(),
        "invariant_violations": [],
        "promise_summary": {"promises": [], "total_hits": 0, "misses": []},
        "hvac_control_issues": [],
        "entity_health_issues": [],
        "compliance_score": 0.96,
        "next_action": msg_text(keep),
        "next_action_msg": keep.to_wire(),
        "next_action_code": "keep_closed_hold_heat",
        "next_automation_action": msg_text(nxt) if nxt else "",
        "next_automation_action_msg": nxt.to_wire() if nxt else None,
        "next_automation_time": msg_text(when),
        "next_automation_time_msg": when.to_wire(),
        "automation_enabled": True,
        "occupancy_mode": "home",
        "fan_status": "disabled",
        "fan_status_code": "disabled",
        "fan_status_msg": {"key": "status.fan_status.disabled", "params": {}},
        "whf_status": None,
        "hvac_fan_status": None,
        "contact_status": "all closed",
        "contact_status_code": "all_closed",
        "contact_status_msg": {"key": "status.contact.all_closed", "params": {}},
        "contact_sensors": contacts,
        "manual_override_active": False,
        "fan_override_active": False,
        "grace_active": False,
        "fan_off_hold_active": False,
        "fan_remote_timer_hours": None,
        "fan_remote_timer_ends": None,
        "fan_remote_speed": None,
        "paused_by_door": False,
        "pause_suppressed_classification": False,
        "pause_suppressed_classification_text": None,
        "ca_target_heat": 68.0,
        "ca_target_cool": 74.0,
        "humid_air_guard": None,
        "outdoor_air_block": None,
        "remote_offset": {
            "state": "active",
            "mode": "heat",
            "comfort_target": 68.0,
            "commanded": 69.5,
            "offset_applied_f": 1.5,
            "offset_active": True,
            "expected_setpoint": 69.5,
            "unit": UNIT,
            "text": None,
        },
        # Issue #1939: the Room steering card, from the real shaping of the Rooms payload's steering_now (daytime: the
        # living room and kitchen steer)
        "steering": rb.status_steering(
            ROOMS_PAYLOAD["steering_now"], {r["id"]: r["name"] for r in ROOMS}, ROOMS_PAYLOAD["wake_time"]
        ),
        "nat_vent_active": False,
        "nat_vent_ac_assist": False,
        "nat_vent_target": None,
        "nat_vent_on_threshold": None,
        "nat_vent_off_threshold": None,
        "pre_cool_status": None,
        "coordinator_healthy": True,
        "zone_count": 1,
        "zones": [{"entry_id": ZONE, "title": "Main floor"}],
    }


def night_strategy():
    """Tonight's bedroom plan (NightStrategy.to_dict shape, display unit): windows stay shut on a cold night."""
    start_n = NOW_L.replace(hour=22, minute=0)
    end_n = start_n + timedelta(hours=8, minutes=30)

    def path(base, amp):
        return [
            [(start_n + timedelta(minutes=15 * i)).isoformat(), round(base + amp * math.cos(i / 34 * math.pi), 2)]
            for i in range(35)
        ]

    def opt(key, label, cls, base, amp, heat, score, actions, note=""):
        return {
            "key": key,
            "label": label,
            "class": cls,
            "bedroom_low_f": round(base - amp, 1),
            "bedroom_high_f": round(base + amp, 1),
            "bedroom_wake_f": round(base + amp - 0.3, 1),
            "discomfort_fh": 0.0 if cls == "closed" else 1.8,
            "heat_min": heat,
            "cool_min": 0,
            "hvac_minutes": heat,
            "score": score,
            "confidence": "high",
            "n_actions": len(actions),
            "runs": True,
            "note": note,
            "actions": actions,
            "path": path(base, amp),
        }

    closed = opt("closed", "Keep closed", "closed", 65.8, 0.8, 52, 0.92, [])
    return {
        "schema_version": 1,
        "unit": UNIT,
        "start": start_n.isoformat(),
        "end": end_n.isoformat(),
        "floor_f": 65.0,
        "ceiling_f": 74.0,
        "target_sensor": "sensor.bedroom",
        "fan_mode": "disabled",
        "recommended": "closed",
        "show_numbers": True,
        "source_model": "v4",
        "source_note": "From the Standard model (v4). Tonight's bedroom plan is always built on the Standard model "
        "(v4)'s learned rates, whichever prediction model the Status chart shows.",
        "headline": "Keep the windows closed tonight; Climate Advisor keeps the bedroom at 65°F.",
        "tradeoffs": [],
        "options": [closed],
    }


def investigation_reports():
    def rep(when, focus, data):
        return {
            "timestamp": iso(when),
            "report_type": "investigation",
            "focus": focus,
            "result": {"success": True, "source": "ai", "data": data},
        }

    week = rep(
        NOW - timedelta(hours=3, minutes=12),
        "How did the house do this week?",
        {
            "activity_summary": (
                "A cold, steady week: outdoor temperatures ran from about 20°F at night to 40°F in the afternoon, "
                "and the heating kept the house inside its comfort range almost all of the time.\n"
                f"- The furnace ran about {AVG_RUNTIME:.0f} minutes a day on average, in short, even runs.\n"
                "- Each night at 10:00 PM the house moved to the sleep band (65°F to 74°F) and the bedroom was "
                "held there; each morning it was back at 68°F by 6:30 AM.\n"
                "- During the day the living room and kitchen steered the thermostat 1 to 1.5°F above its setting, "
                "because those rooms sit cooler than the hallway between runs.\n"
                "- A window was open for 40 minutes on Wednesday around midday, between two heating runs, so the "
                "heating did not need to pause. Nobody changed the thermostat by hand, and no promise was missed."
            ),
            "incongruities": (
                "Nothing contradicts the plan. The hallway reading and the room sensors agree once their known offsets "
                "are taken into account, and every bedtime and wake-up change happened at its scheduled time."
            ),
            "data_quality": (
                "- All four room sensors reported every few minutes all week; none dropped out.\n"
                "- The weather service forecast about 2°F warmer than the outdoor sensor measured. "
                "Climate Advisor already corrects for this, so the pre-heat timing is not affected.\n"
                "- The house model has 87 quiet-house measurements and 64 heating runs behind it, enough to "
                "predict the next few hours to within about half a degree."
            ),
            "errors_warnings": "No errors. No warnings that need attention.",
            "hypotheses": (
                "1. The office warms faster than the rest of the house while the heat runs (about 1.7°F above the "
                "hallway), most likely because its register delivers more air than the room needs.\n"
                "2. The living room stays cooler between runs because it has the most window area; it loses heat "
                "faster once the furnace stops."
            ),
            "recommended_actions": (
                "- Open the living room register a little more, and close the office register by about a quarter. "
                "Change one at a time and give each a week.\n"
                "- Nothing else to change: the comfort range and the bedtime setback are working as intended."
            ),
            "assumptions": (
                "Confidence: high. Based on seven days of readings with no gaps. The register advice assumes the "
                "furnace blower speed stays as it is."
            ),
        },
    )
    older = rep(
        NOW - timedelta(days=6, hours=2),
        "",
        {
            "activity_summary": "A mild start to the week; the heating ran mostly overnight and early morning.",
            "recommended_actions": "Nothing to do.",
        },
    )
    return [week, older]


def _weekly(**days):
    """A Home Assistant schedule helper's week: ``mon=("09:00", "16:00")``, one block a day."""
    blocks = {name[:3]: [] for name in WEEKDAYS} | {d: [{"from": a, "to": b}] for d, (a, b) in days.items()}
    return week_from_response({name: blocks[name[:3]] for name in WEEKDAYS})


def schedule_week():
    """The calendar, from the real builder. No period falls inside the charts (Monday 4 PM to Friday 4 PM), whose
    comfort range is the normal one, and the awake hours on those days are the ones the charts use."""
    weekday, friday = (6 * 3600 + 1800, 22 * 3600), (6 * 3600 + 1800, 23 * 3600 + 1800)
    saturday, sunday = (8 * 3600, 23 * 3600 + 1800), (8 * 3600, 22 * 3600)
    awake = ((weekday,),) * 4 + ((friday,), (saturday,), (sunday,))  # Monday first, seconds after midnight
    weeks = {
        "schedule.movie_night": _weekly(fri=("19:00", "23:00"), sat=("20:00", "23:00")),
        "schedule.weekend_morning": _weekly(sat=("08:00", "11:00"), sun=("08:00", "11:00")),
        "schedule.home_office": _weekly(mon=("09:00", "16:00")),
    }
    periods = [
        {"id": "movie", "name": "Movie night", "entity": "schedule.movie_night", "heat": 71.0, "cool": 74.0},
        {"id": "weekend", "name": "Weekend morning", "entity": "schedule.weekend_morning", "heat": 70.0, "cool": 75.0},
        {"id": "office", "name": "Home office", "entity": "schedule.home_office", "heat": 70.0, "cool": 75.0},
    ]
    live = LivePeriods(
        stored_periods({"comfort_periods": periods}),
        clock=lambda: NOW_L,
        on=dict.fromkeys(weeks, False),
        weeks=weeks,
    )
    config = {"temp_unit": UNIT, "comfort_heat": 68.0, "comfort_cool": 74.0, "sleep_heat": 65.0, "sleep_cool": 74.0}
    return build_schedule_week({**config, AWAKE_WEEK_KEY: awake}, live, NOW_L)


def main(out_dir):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    answers = {
        "zones": {"zones": [{"entry_id": ZONE, "title": "Main floor"}], "zone_count": 1, "version": VERSION},
        "status": status(),
        "settings_extra": {
            "changed": {},
            "schedules": [],
            "github": {"configured": False},
            "reload_needed": False,
            "schedule_week": schedule_week(),
        },
        "timeline": timeline,
        "night_strategy": night_strategy(),
        "briefing": {
            "briefing": (
                "Your Home Climate Plan for Today\n\n"
                "  Day Type: Cold (40°F)\n  HVAC Mode: Heat, comfort band 68–74°F\n  Windows: Keep closed\n"
                "  Bedtime Setback: 65°F from 10:00 PM\n  Tomorrow: A little colder (38°F)\n\n"
                "A cold day: keep the windows closed and let the heating hold 68°F. "
                "At bedtime the house eases down to 65°F and is warm again by 6:30 AM."
            ),
            "briefing_sent_today": True,
            "verbosity": "normal",
        },
        "chart_data.range-24h": chart_data("24h"),
        "chart_data.range-3d": chart_data("3d"),
        "chart_data.range-6h": chart_data("6h"),
        "learning": learning(),
        "engines": engines(),
        "event_log.hours-2": event_log(2),
        "ai_status": {
            "status": {
                "status": "active",
                "error_count": 0,
                "total_requests": 37,
                "last_request_time": iso(NOW - timedelta(hours=3)),
                "circuit_breaker_state": "closed",
                "auto_requests_today": 0,
                "manual_requests_today": 0,
                "investigator_requests_today": 1,
                "investigator_requests_limit": 10,
                "investigator_enabled": True,
            },
            "recent_requests": [],
        },
        "investigation_reports": investigation_reports(),
        "prediction_accuracy.lead-4h.range-24h": {
            "primary_engine": "v4",
            "unit": UNIT,
            "stats": {"v4_mae": 0.5, "v4_bias": -0.1, "v3_mae": 0.8, "v3_bias": 0.2, "n": 24},
        },
        "rooms": ROOMS_PAYLOAD,
    }
    for name, body in answers.items():
        (out / f"{name}.json").write_text(json.dumps(body, default=str, ensure_ascii=False), encoding="utf-8")
    print(f"{len(answers)} answers in {out}")  # noqa: T201


if __name__ == "__main__":
    main(sys.argv[1])
