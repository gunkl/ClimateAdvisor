"""A hot-water radiator home as chart-log rows, without running Home Assistant for weeks (Issue #1775).

The nightly v4 fit learns from the chart log. Running the real sim for the 10+ days the fit wants costs minutes of
frozen-clock steps, so a scenario that is about what the fit and the surfaces make of a radiator home seeds the log
with the plant below and then drives the REAL fit job (``coordinator._v4_start_fit``), the way
``test_loop_responsiveness_1728`` does. The plant is the dev sim's emitter model (``dE/dt = (u*rate - E)/tau_e``,
``dev_tools/.../hvac_profile.emitter_step``) with a thermostat that starts the boiler 1 F below its setpoint and stops
it 0.5 F above, a day/night setback and a daily outdoor swing, in whole F steps of 15 minutes.
"""

from __future__ import annotations

import math
import random
from datetime import datetime, timedelta
from typing import Any

_STEP_MIN = 15
_SUB = 15  # one-minute sub-steps per row


def radiator_chart_rows(
    now: datetime,
    primary: str,
    *,
    days: float = 14.0,
    tau_e_min: float = 60.0,
    rate_f_per_h: float = 9.0,
    leak_per_h: float = 0.06,
    seed: int = 1775,
) -> list[dict[str, Any]]:
    """Chart rows for ``days`` days ending at ``now``: indoor, outdoor, setpoint, ``hvac`` heating / idle."""
    rnd = random.Random(seed)
    tau_h = tau_e_min / 60.0
    n = int(days * 24 * 60 / _STEP_MIN)
    start = now - timedelta(minutes=_STEP_MIN * n)
    indoor, emitter, heating = 68.0, 0.0, False
    rows: list[dict[str, Any]] = []
    for i in range(n):
        ts = start + timedelta(minutes=_STEP_MIN * i)
        hr = ts.hour + ts.minute / 60
        outdoor = 35 + 10 * math.sin((hr - 9) / 24 * 2 * math.pi) + 6 * math.sin(ts.timetuple().tm_yday / 5.0)
        outdoor += rnd.gauss(0, 0.4)
        setpoint = 66.0 if (hr >= 22.5 or hr < 6.5) else 70.0
        for _ in range(_SUB):  # the thermostat decides each simulated minute
            if indoor < setpoint - 1.0:
                heating = True
            elif indoor > setpoint + 0.5:
                heating = False
            dt = 1.0 / 60.0
            alpha = math.exp(-dt / tau_h)
            beta = (tau_h / dt) * (1 - alpha)
            drive = rate_f_per_h if heating else 0.0
            mean = beta * emitter + (1 - beta) * drive
            emitter = alpha * emitter + (1 - alpha) * drive
            indoor += dt * (leak_per_h * (outdoor - indoor) + mean) + rnd.gauss(0, 0.01)
        rows.append(
            {
                "ts": ts.isoformat(),
                "hvac": "heating" if heating else "idle",
                "fan": False,
                "indoor": round(indoor, 1),
                "outdoor": round(outdoor, 1),
                "windows_open": False,
                "windows_recommended": False,
                "pred_outdoor": round(outdoor + rnd.gauss(0, 1.5), 1),
                "pred_indoor": None,
                "setpoint": setpoint,
                "indoor_sensors": {primary: round(indoor, 1)},
            }
        )
    return rows
