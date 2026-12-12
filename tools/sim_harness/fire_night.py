"""fire_night - a fireplace evening in a two-node house, for Issue #1545 (fireplace / wood stove).

Physical plant only: the second thermal node (``world.BedroomNode``'s role in #1194 e) is the FIRE ROOM here.  The
fire heats that room; the room and the hallway (the main sensor, where the thermostat is) exchange heat both ways,
much faster while the furnace blower circulates.  Nothing here is Climate Advisor logic.

Calibrated to the maintainer's two November evenings (issue #1545): the fire room reached about 77 F while the hallway
sat at 67-69 F (a steady gap of about 8-10 F with no circulation) and the gap passed ~2 F about 30 minutes after the
fire was lit.  ``q_fire_f_hr`` / ``k_couple_per_hr`` set that gap; ``k_blower_per_hr`` is the extra exchange the blower
gives (a whole-house air change through the returns in about 20 minutes).

Three uses:

* ``sweep()``: the blower thresholds (start gap, stop gap, dwell) over a set of fires, plant only, with the policy
  ``fireplace.circulation_next`` -- blower starts per fire, the shortest on and off runs, the fire room's peak and the
  heat moved to the hallway.  ``python -m tools.sim_harness.fire_night sweep``.
* ``tail_hours()``: how long after the fire goes out the fire room takes to come back within 1 F of the hallway with
  no blower (the learning tail without a room sensor).  ``python -m tools.sim_harness.fire_night tail``.
* ``run_fire_night(spec)``: a closed-loop evening against the REAL coordinator and engine (fakehass), recording the
  realised events as an ordinary scenario (``tools/simulations/pending/fireplace_1545_*.json``).
"""

from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tools.sim_harness.world import HouseParams, ToyHouse

CLIMATE_ENTITY = "climate.test_thermostat"
SIGNAL_ENTITY = "switch.fireplace"
ROOM_ENTITY = "sensor.fireplace_room_temp"


@dataclass(frozen=True)
class FireParams:
    """The fire room and its exchange with the hallway (1/hr rates, F/hr heat)."""

    q_fire_f_hr: float = 5.0  # heat the fire puts into its room
    k_couple_per_hr: float = 0.42  # passive room <-> hallway exchange (doorways)
    k_blower_per_hr: float = 3.0  # extra exchange while the blower circulates
    k_env_per_hr: float = 0.05  # the room's own loss to outdoors (as the rest of the house)
    volume_ratio: float = 0.35  # fire room volume / hallway (rest of the house) volume
    sensor_step_f: float = 0.18  # the room sensor reports in 0.1 C steps


@dataclass
class FirePlant:
    """Hallway (``ToyHouse``) plus the fire room, stepped one minute at a time."""

    house: ToyHouse
    fire: FireParams
    room_f: float
    fire_on: bool = False
    blower_on: bool = False

    def step(self, minutes: float, outdoor_f: float) -> None:
        dt = minutes / 60.0
        k = self.fire.k_couple_per_hr + (self.fire.k_blower_per_hr if self.blower_on else 0.0)
        hall = self.house.indoor_f
        to_room = k * (hall - self.room_f) + self.fire.k_env_per_hr * (outdoor_f - self.room_f)
        if self.fire_on:
            to_room += self.fire.q_fire_f_hr
        # what leaves the room warms the hallway in proportion to the volumes
        self.house.step(minutes, outdoor_f, 0.0, False)
        self.house.indoor_f += self.fire.volume_ratio * k * (self.room_f - hall) * dt
        self.room_f += to_room * dt

    def room_reading(self) -> float:
        step = self.fire.sensor_step_f
        return round(round(self.room_f / step) * step, 2) if step > 0 else self.room_f


FIRE_HOUSE = HouseParams(
    k_env_per_hr=0.05,
    solar_f_hr=0.0,
    heat_gain_f_hr=5.0,
    cool_gain_f_hr=5.0,
    swing_f=1.0,
    overshoot_f=0.0,
    whole_degree=False,
)

# The fires the thresholds are judged on: a small, a typical (the calibration) and a big fire, a leaky and a tight room.
FIRES: dict[str, FireParams] = {
    "small": FireParams(q_fire_f_hr=2.5),
    "typical": FireParams(),
    "big": FireParams(q_fire_f_hr=8.0),
    "open_plan": FireParams(k_couple_per_hr=1.0, volume_ratio=0.6),
    "closed_room": FireParams(k_couple_per_hr=0.25, volume_ratio=0.2),
}


@dataclass
class SweepResult:
    start_gap_f: float
    stop_gap_f: float
    dwell_s: float
    fire: str
    blower_starts: int
    min_on_min: float | None
    min_off_min: float | None
    blower_min: int
    room_peak_f: float
    mean_gap_f: float
    hall_gain_f: float  # hallway at the fire's end minus the same evening with no blower


def _play(
    fire: FireParams,
    *,
    start_gap_f: float | None,
    stop_gap_f: float | None,
    dwell_s: float,
    fire_hours: float = 4.0,
    after_hours: float = 2.0,
    hall_start_f: float = 66.0,
    outdoor_f: float = 40.0,
    setpoint_f: float = 62.0,
) -> tuple[list[tuple[int, bool]], float, float, float, float]:
    """One evening, plant only.

    Returns (blower toggles, room peak, mean gap while burning, hall at fire end, minutes)."""
    from custom_components.climate_advisor import fireplace as fp  # noqa: PLC0415  (pure module, no HA)

    house = ToyHouse(FIRE_HOUSE, hall_start_f)
    plant = FirePlant(house, fire, room_f=hall_start_f - 0.5, fire_on=True)
    t0 = datetime(2026, 11, 20, 18, 0, tzinfo=UTC)
    toggles: list[tuple[int, bool]] = []
    changed_at: datetime | None = None
    peak, gap_sum, n_burn, hall_end = -1e9, 0.0, 0, hall_start_f
    total = int((fire_hours + after_hours) * 60)
    for m in range(total):
        now = t0 + timedelta(minutes=m)
        if m == int(fire_hours * 60):
            plant.fire_on = False
            hall_end = house.indoor_f
            if plant.blower_on:  # circulation follows the signal: it stops when the fire ends
                plant.blower_on = False
                toggles.append((m, False))
        house.decide_action("heat", setpoint_f)
        if start_gap_f is not None and stop_gap_f is not None and plant.fire_on:
            gap = plant.room_reading() - round(house.reported_f(), 1)
            orig = (fp.CIRC_START_GAP_F, fp.CIRC_STOP_GAP_F)
            fp.CIRC_START_GAP_F, fp.CIRC_STOP_GAP_F = start_gap_f, stop_gap_f
            try:
                want = fp.circulation_next(plant.blower_on, gap, now=now, changed_at=changed_at, dwell_s=dwell_s)
            finally:
                fp.CIRC_START_GAP_F, fp.CIRC_STOP_GAP_F = orig
            if want != plant.blower_on:
                plant.blower_on = want
                changed_at = now
                toggles.append((m, want))
        plant.step(1, outdoor_f)
        if plant.fire_on:
            peak = max(peak, plant.room_f)
            gap_sum += plant.room_f - house.indoor_f
            n_burn += 1
    return toggles, peak, gap_sum / max(1, n_burn), hall_end, float(total)


def _runs(toggles: list[tuple[int, bool]], end: int) -> tuple[list[int], list[int]]:
    on, off = [], []
    last_on: int | None = None
    last_off: int | None = None
    for m, state in toggles:
        if state:
            last_on = m
            if last_off is not None:
                off.append(m - last_off)
        else:
            last_off = m
            if last_on is not None:
                on.append(m - last_on)
                last_on = None
    if last_on is not None:
        on.append(end - last_on)
    return on, off


def sweep(
    starts: tuple[float, ...] = (2.0, 3.0, 4.0),
    stops: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0),
    dwells: tuple[float, ...] = (0.0, 600.0),
) -> list[SweepResult]:
    """Every (start, stop, dwell) over every fire in ``FIRES``."""
    out: list[SweepResult] = []
    for name, fire in FIRES.items():
        _t, _p, _g, hall_none, _n = _play(fire, start_gap_f=None, stop_gap_f=None, dwell_s=0)
        for start in starts:
            for stop in stops:
                if stop >= start:
                    continue
                for dwell in dwells:
                    toggles, peak, gap, hall_end, _total = _play(
                        fire, start_gap_f=start, stop_gap_f=stop, dwell_s=dwell
                    )
                    on, off = _runs(toggles, 240)
                    out.append(
                        SweepResult(
                            start,
                            stop,
                            dwell,
                            name,
                            sum(1 for _m, s in toggles if s),
                            min(on) if on else None,
                            min(off) if off else None,
                            sum(on),
                            round(peak, 1),
                            round(gap, 2),
                            round(hall_end - hall_none, 2),
                        )
                    )
    return out


def tail_hours(fire: FireParams, *, fire_hours: float = 4.0, within_f: float = 1.0) -> float:
    """Hours after the fire goes out until the fire room is back within ``within_f`` of the hallway (no blower)."""
    house = ToyHouse(FIRE_HOUSE, 66.0)
    plant = FirePlant(house, fire, room_f=65.5, fire_on=True)
    for _m in range(int(fire_hours * 60)):
        house.decide_action("heat", 62.0)
        plant.step(1, 40.0)
    plant.fire_on = False
    for m in range(1, 24 * 60):
        house.decide_action("heat", 62.0)
        plant.step(1, 40.0)
        if plant.room_f - house.indoor_f <= within_f:
            return m / 60.0
    return math.inf


# ---------------------------------------------------------------------------------------------------------------------
# Closed loop against the real coordinator (pending scenarios)
# ---------------------------------------------------------------------------------------------------------------------


@dataclass
class FireNightSpec:
    name: str = "fireplace_1545_evening_switch_hvac_fan"
    fan_mode: str = "hvac_fan"
    signal_entity: str = SIGNAL_ENTITY
    room_sensor: bool = True
    fire: FireParams = field(default_factory=FireParams)
    start: datetime = datetime(2026, 11, 20, 17, 30, tzinfo=UTC)
    light_after_min: int = 30
    fire_minutes: int = 240
    after_minutes: int = 60
    hall_start_f: float = 68.0
    outdoor_f: float = 42.0
    unit: str = "fahrenheit"
    config: dict[str, Any] = field(default_factory=dict)


@dataclass
class FireNightResult:
    spec: FireNightSpec
    scenario: dict
    action_log: list[dict]
    event_log: list[tuple[str, dict, datetime | None]]
    callback_errors: int
    trace: list[tuple[datetime, float, float, bool]]  # (t, hall, room, blower)


def _iso(t: datetime) -> str:
    return t.replace(tzinfo=None).isoformat(timespec="seconds")


def fire_config(spec: FireNightSpec) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "climate_entity": CLIMATE_ENTITY,
        "comfort_heat": 68.0,
        "comfort_cool": 74.0,
        "setback_heat": 62.0,
        "setback_cool": 80.0,
        "sleep_heat": 66.0,
        "sleep_cool": 72.0,
        "sleep_time": "22:30",
        "wake_time": "06:30",
        "initial_thermostat_mode": "heat",
        "fan_mode": spec.fan_mode,
        "fan_min_runtime_per_hour": 0,
        "thermostat_hvac_modes": ["off", "heat", "cool"],
        "thermostat_fan_modes": ["auto", "on"],
        "fireplace_entity": spec.signal_entity,
        # Issue #1892: these evenings assert the #1545 hold (heating at Away), now a per-zone option (default off)
        "fireplace_heat_hold": True,
    }
    if spec.room_sensor:
        cfg["fireplace_room_sensor"] = ROOM_ENTITY
    if spec.fan_mode == "whole_house_fan":
        cfg.update({"fan_entity": "fan.whf", "fan_state_entity": "fan.whf", "fan_state_feedback": True})
        cfg["door_window_sensors"] = ["binary_sensor.living_window"]
        cfg["sensor_debounce_seconds"] = 300
    cfg.update(spec.config)
    return cfg


def run_fire_night(spec: FireNightSpec) -> FireNightResult:
    """Play one evening closed-loop and return what happened (and the realised events as a scenario)."""
    from tools.sim_harness.session import make_session  # noqa: PLC0415  (installs the HA stubs)

    cfg = fire_config(spec)
    house = ToyHouse(FIRE_HOUSE, spec.hall_start_f)
    plant = FirePlant(house, spec.fire, room_f=spec.hall_start_f - 0.5)
    scenario: dict[str, Any] = {
        "name": spec.name,
        "description": "Closed-loop fireplace evening (tools/sim_harness/fire_night.py); realised events.",
        "config": cfg,
        "use_coordinator": True,
        "skip_startup_coalesce": True,
        "events": [],
    }
    events: list[dict] = []
    trace: list[tuple[datetime, float, float, bool]] = []
    t0 = spec.start - timedelta(minutes=2)
    construct = dict(scenario)
    construct["events"] = [{"time": _iso(t0), "type": "temp_update", "indoor_f": round(house.reported_f(), 1)}]
    session = make_session(construct, engine="fakehass", use_coordinator=True)
    session.fake_hass.set_action_deadband(session.climate_entity, None)
    try:
        view = session.thermostat()
        last_action: list[str | None] = [None]
        last_hall: list[float | None] = [None]
        last_room: list[float | None] = [None]

        def feed(ev: dict) -> None:
            session.advance_to(datetime.fromisoformat(ev["time"]).replace(tzinfo=UTC))
            session.feed(ev)
            events.append(ev)

        def report_hall(t: datetime, force: bool = False) -> None:
            shown = house.reported_f()
            if force or shown != last_hall[0]:
                last_hall[0] = shown
                feed({"time": _iso(t), "type": "temp_update", "indoor_f": shown, "outdoor_f": spec.outdoor_f})

        def report_room(t: datetime, force: bool = False) -> None:
            if not spec.room_sensor:
                return
            shown = plant.room_reading()
            if force or shown != last_room[0]:
                last_room[0] = shown
                feed({"time": _iso(t), "type": "remote_sensor_report", "entity": ROOM_ENTITY, "value_f": shown})

        def report_action(t: datetime) -> None:
            prev = house.running
            action = house.decide_action(view.mode, view.setpoint_f)
            house.coast(prev)
            if action != last_action[0]:
                last_action[0] = action
                feed(
                    {
                        "time": _iso(t),
                        "type": "thermostat_state_changed",
                        "hvac_mode": view.mode or "off",
                        "hvac_action": action,
                    }
                )

        def signal(t: datetime, on: bool) -> None:
            feed(
                {
                    "time": _iso(t),
                    "type": "external_entity_state_change",
                    "entity": spec.signal_entity,
                    "state": "on" if on else "off",
                }
            )

        report_hall(spec.start - timedelta(minutes=1), force=True)
        report_room(spec.start - timedelta(minutes=1), force=True)
        signal(spec.start - timedelta(minutes=1), False)
        report_action(spec.start - timedelta(minutes=1))
        feed(
            {
                "time": _iso(spec.start),
                "type": "classification",
                "day_type": "cold",
                "hvac_mode": "heat",
                "windows_recommended": False,
                "today_high": 48.0,
                "today_low": 36.0,
                "tomorrow_high": 48.0,
                "tomorrow_low": 36.0,
            }
        )
        report_action(spec.start + timedelta(seconds=10))
        total = spec.light_after_min + spec.fire_minutes + spec.after_minutes
        for m in range(1, total + 1):
            t = spec.start + timedelta(minutes=m)
            if m == spec.light_after_min:
                plant.fire_on = True
                signal(t, True)
            elif m == spec.light_after_min + spec.fire_minutes:
                plant.fire_on = False
                signal(t, False)
            session.advance_to(t)
            _cs = session.fake_hass.states.get(session.climate_entity)
            plant.blower_on = _cs is not None and _cs.attributes.get("fan_mode") == "on"
            plant.step(1, spec.outdoor_f)
            report_hall(t)
            report_room(t)
            report_action(t)
            if m % 5 == 0:
                trace.append((t, house.indoor_f, plant.room_f, plant.blower_on))
        result = session.finish()
        errors = len(result.callback_errors)
        action_log, event_log = list(result.action_log), list(result.event_log)
    finally:
        session.close()
    scenario["events"] = events
    return FireNightResult(spec, scenario, action_log, event_log, errors, trace)


def _print_sweep() -> None:
    rows = sweep()
    print(f"{'start':>5} {'stop':>4} {'dwell':>5} {'fire':<12} starts minOn minOff blowerMin peak  gap  hallGain")
    for r in rows:
        print(
            f"{r.start_gap_f:5.1f} {r.stop_gap_f:4.1f} {r.dwell_s:5.0f} {r.fire:<12} {r.blower_starts:6d}"
            f" {r.min_on_min if r.min_on_min is not None else '-':>5}"
            f" {r.min_off_min if r.min_off_min is not None else '-':>6}"
            f" {r.blower_min:9d} {r.room_peak_f:5.1f} {r.mean_gap_f:4.1f} {r.hall_gain_f:8.2f}"
        )


PENDING_DIR = Path(__file__).resolve().parents[1] / "simulations" / "pending"

_NOTES = [
    "Issue #1545 (fireplace). Tier A: the real ClimateAdvisorCoordinator + AutomationEngine under FakeHass/"
    "FakeScheduler (use_coordinator=true); events realised closed-loop by tools/sim_harness/fire_night.py (the toy "
    "house plus the fireplace room as a second thermal node, the blower coupling them).",
    "(b) Docs <-> production alignment: docs/08-COMPUTATION-REFERENCE.md 'Fireplace (Issue #1545)'.",
    "(c) Occupant outcome if this regressed: the furnace heats against a burning fire, or the fire's heat stays in "
    "one room.",
]


def _pending_specs() -> list[tuple[FireNightSpec, str, bool]]:
    return [
        (FireNightSpec(name="fireplace_1545_evening_switch_hvac_fan"), "hvac_fan zone, room sensor", True),
        (
            FireNightSpec(name="fireplace_1545_evening_switch_whf_zone", fan_mode="whole_house_fan"),
            "whole_house_fan zone, room sensor: the thermostat blower circulates, never the whole-house fan",
            True,
        ),
        (
            FireNightSpec(name="fireplace_1545_evening_no_room_sensor", room_sensor=False),
            "no room sensor: the hold only, no circulation",
            False,
        ),
        (
            FireNightSpec(name="fireplace_1545_evening_open_plan_blower_cycles", fire=FIRES["open_plan"]),
            "open-plan fire room: the gap closes to the stop threshold while the fire burns, the blower stops, then "
            "starts again when the gap reopens",
            True,
        ),
    ]


def _hysteresis_assertions(res: FireNightResult, out_t: datetime) -> list[dict[str, Any]]:
    """The mid-fire stop (gap down to 1 F) and the restart after it, from the realised run (Issue #1545 review)."""
    circ = [(k, p, ts) for k, p, ts in res.event_log if k.startswith("fireplace_circulation_") and ts is not None]
    stop = next(
        ((p, ts) for k, p, ts in circ if k == "fireplace_circulation_stopped" and ts < out_t and p.get("gap_f")),
        None,
    )
    if stop is None:
        raise RuntimeError(f"{res.spec.name}: no blower stop while the fire burned (the hysteresis was not exercised)")
    restart = next(
        ((p, ts) for k, p, ts in circ if k == "fireplace_circulation_started" and stop[1] < ts < out_t), None
    )
    if restart is None:
        raise RuntimeError(f"{res.spec.name}: the blower did not start again after its mid-fire stop")
    first = next(p for k, p, ts in circ if k == "fireplace_circulation_started")
    if first.get("gap_f") == restart[0].get("gap_f"):
        raise RuntimeError(f"{res.spec.name}: the two starts carry the same gap; pick a fire that tells them apart")
    return [
        {
            "at": _iso(stop[1] + timedelta(minutes=1)),
            "expect": "event_emitted",
            "track": "integration",
            "event": "fireplace_circulation_stopped",
            "payload_subset": {"gap_f": stop[0]["gap_f"]},
            "reason": "While the fire still burns the gap closes to the 1 F stop threshold: the blower stops.",
        },
        {
            "at": _iso(restart[1] + timedelta(minutes=1)),
            "expect": "event_emitted",
            "track": "integration",
            "event": "fireplace_circulation_started",
            "payload_subset": {"gap_f": restart[0]["gap_f"]},
            "reason": "The gap reopens to the 3 F start threshold while the fire burns: the blower starts again.",
        },
    ]


def record_pending() -> list[Path]:
    """Run the closed-loop evenings and write them as pending scenarios (realised events + intent assertions)."""
    out: list[Path] = []
    for spec, what, circulates in _pending_specs():
        res = run_fire_night(spec)
        lit = spec.start + timedelta(minutes=spec.light_after_min)
        out_t = lit + timedelta(minutes=spec.fire_minutes)
        assertions: list[dict[str, Any]] = [
            {
                "at": _iso(out_t - timedelta(minutes=1)),
                "since": _iso(lit - timedelta(seconds=1)),
                "expect": "setpoint_writes",
                "track": "integration",
                "values": [62.0],
                "reason": "While the fire burns heating holds at the Away temperature (62 F), one write.",
            },
            {
                "at": _iso(lit + timedelta(minutes=1)),
                "expect": "event_emitted",
                "track": "integration",
                "event": "fireplace_on",
                "reason": "The signal turned on: the lockout starts.",
            },
            {
                "at": _iso(out_t + timedelta(minutes=1)),
                "expect": "commanded_setpoint_at",
                "track": "integration",
                "value": 68.0,
                "reason": "The fire ended: the comfort band (68 F) returns at once.",
            },
        ]
        if spec.name.endswith("_blower_cycles"):
            assertions.extend(_hysteresis_assertions(res, out_t))
        if circulates:
            assertions.append(
                {
                    "at": _iso(out_t - timedelta(minutes=1)),
                    "expect": "event_emitted",
                    "track": "integration",
                    "event": "fireplace_circulation_started",
                    "reason": "The fire room ran 3 F above the main sensor: the blower spreads the heat.",
                }
            )
            assertions.append(
                {
                    "at": _iso(out_t + timedelta(minutes=1)),
                    "expect": "event_emitted",
                    "track": "integration",
                    "event": "fireplace_circulation_stopped",
                    "reason": "The blower is back off by the end of the fire.",
                }
            )
        scenario = dict(res.scenario)
        scenario.update(
            {
                "description": f"Fireplace evening ({what}): lit 30 min in, burns 4 h; closed-loop, realised events.",
                "assertions": assertions,
                "notes": _NOTES,
                "verdict": {
                    "type": "positive",
                    "summary": "Away hold while the fire burns; circulation only with a room sensor.",
                    "observed_behavior": "62 F during the fire, 68 F at its end.",
                    "expected_behavior": "Issue #1545 fireplace behaviour.",
                },
                "issue": 1545,
                "source": "Issue #1545: fireplace two-node closed-loop harness (tools/sim_harness/fire_night.py)",
            }
        )
        path = PENDING_DIR / f"{spec.name}.json"
        path.write_text(json.dumps(scenario, indent=2) + "\n", encoding="utf-8")
        out.append(path)
    return out


if __name__ == "__main__":  # python -m tools.sim_harness.fire_night sweep|tail|record
    from tools.sim_harness.ha_stubs import install_ha_stubs  # noqa: PLC0415  (the policy imports the package)

    install_ha_stubs()
    what = sys.argv[1] if len(sys.argv) > 1 else "sweep"
    if what == "record":
        for p in record_pending():
            print(p)
    elif what == "tail":
        for name, fire in FIRES.items():
            print(f"{name:<12} tail {tail_hours(fire):.2f} h")
        print("typical, 2 h fire:", f"{tail_hours(FIRES['typical'], fire_hours=2.0):.2f} h")
        print("big, 6 h fire:", f"{tail_hours(replace(FIRES['big']), fire_hours=6.0):.2f} h")
    else:
        _print_sweep()
