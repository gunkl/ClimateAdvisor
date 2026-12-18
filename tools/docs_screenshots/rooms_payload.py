"""The README's Rooms screenshot data: a made-up four-room house, a simulated week of heating, through the real
``room_balance.build_room_balance`` (nothing from a real home).

Usage (from the repository root):
    python tools/docs_screenshots/rooms_payload.py OUT.json
    node tools/docs_screenshots/shoot_rooms.cjs custom_components/climate_advisor/frontend OUT.json \
        docs/screenshots/rooms.png
Run by the nightly docs refresh (.github/workflows/docs-refresh.yml). Deterministic: same code, same picture.
"""

import json
import math
import random
import sys
from datetime import UTC, datetime, timedelta

sys.path.insert(0, ".")
sys.path.insert(0, "tests")
import conftest  # noqa: E402, F401  (the Home Assistant stubs)

from custom_components.climate_advisor import room_balance as rb  # noqa: E402

random.seed(7)
TZ = -6  # local = UTC-6 (the page runs in America/Chicago)
NOW = datetime(2026, 1, 15, 22, 0, tzinfo=UTC)  # 4 PM local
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


rows, history = [], []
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
p["steering_now"] = rb.steering_now(
    rb.SteeringNowInputs(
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
    ),
    "fahrenheit",
)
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
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump(p, fh, default=str)
print(  # noqa: T201
    {r["name"]: (r.get("heating") or {}).get("advice") for r in p["rooms"]},
    [(s["room"], s["advice"], s.get("caution")) for s in p["suggestions"]],
)
