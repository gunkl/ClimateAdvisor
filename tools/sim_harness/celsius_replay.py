"""Replay a scenario on a Celsius install without changing the scenario file (Issue #1970).

Occupant first: a household on Celsius is only as safe as the conversions at the two places degrees cross Home
Assistant's boundary: what the thermostat reports in, and the setpoint Climate Advisor writes out. Every golden
scenario is written in degrees F (the integration's own internal unit), so the goldens only ever proved the Fahrenheit
household. This replays the same scenarios with the install's ``temp_unit`` set to ``celsius``:

* in: the harness gives the thermostat entity the scenario's readings and setpoints in Celsius
  (``run_production._to_entity_unit``: readings to 0.1, setpoints to the thermostat's 0.5 step);
* out: the setpoints the engine commanded are converted back to degrees F at one place
  (``FakeHassSession._action_log_in_degrees_f``) so the unchanged outcome layer judges them;
* the scenario file, its assertions and ``tools/sim_harness/outcomes.py`` are not touched, and a Fahrenheit run takes
  none of these paths.

The conversion is requested by the variant's own ``sim_replay_unit`` marker, never by ``temp_unit`` alone: a
scenario that already sets ``temp_unit: celsius`` (a household ``tools/sim_harness/generator.py`` draws as
Celsius) states its numbers in thermostat units, and converting them again would hand the engine nonsense.

One thing differs on purpose: a Celsius thermostat moves in 0.5 degree C steps, so a commanded setpoint lands up to
0.5 C (0.9 F) from the scenario's exact F number (70 F is 21.1 C, written as 21.0 or 21.5 C).
``CELSIUS_TEMP_TOLERANCE_F``
is the width the ``expect_temp`` comparison accepts in this mode (one thermostat step); the Fahrenheit comparison stays
at 0.01. Assertions that compare a commanded setpoint EXACTLY (custom types in ``outcomes.check_assertion``) cannot
survive that rounding by construction; ``python tools/simulate.py --unit celsius`` lists them as such, never as passes.
"""

from __future__ import annotations

import copy
from typing import Any

# One thermostat step in Celsius (0.5 C), as degrees F, rounded up: 0.5 * 9 / 5 = 0.9, plus the 0.1 sensor rounding.
CELSIUS_TEMP_TOLERANCE_F = 1.0


# A Celsius sensor reports to 0.1 C, so a whole-F reading (74.0 F = 23.33 C) arrives as 23.3 C (73.94 F) or 23.4 C
# (74.12 F), never exactly 74.0. A scenario that parks a reading ON a threshold (an exit at the comfort ceiling, a
# margin of exactly 2 F) is decided by which side the sensor lands on. Every scenario is judged on the nearest reading,
# except the few listed in SENSOR_ROUNDING_OVERRIDES, which park a reading exactly on a threshold and are judged on the
# named neighbour instead (Issue #1976). There is no automatic retry: a scenario that fails on its reading is a failure,
# so a real Celsius regression cannot pass by trying another rounding. The scenario's own outcome is never edited.
SENSOR_ROUNDINGS = ("nearest", "up", "down")

# scenario name -> (rounding, why). Only falls: an entry whose scenario also passes on "nearest", or names a scenario
# that no longer exists, fails tests/test_celsius_golden_judging_1976.py.
SENSOR_ROUNDING_OVERRIDES: dict[str, tuple[str, str]] = {
    "away_natvent_exits_at_comfort_ceiling": (
        "up",
        "the exit reading is parked exactly on the comfort ceiling; 'nearest' reports it 0.06 F below, so no exit",
    ),
    "override_adopted_on_matching_decision": (
        "up",
        "the reading is parked exactly on the 2 F heat/cool margin; 'nearest' lands just inside it",
    ),
}


def celsius_variant(scenario: dict[str, Any], sensor_rounding: str = "nearest") -> dict[str, Any]:
    """A copy of ``scenario`` whose install is on Celsius. Nothing else about it changes.

    ``sensor_rounding`` is the harness-only choice of which 0.1 C a whole-F reading is reported as.
    """
    variant = copy.deepcopy(scenario)
    if sensor_rounding != "nearest":
        variant["sim_sensor_rounding"] = sensor_rounding
    config = dict(variant.get("config") or {})
    config["temp_unit"] = "celsius"
    variant["sim_replay_unit"] = "celsius"  # the harness converts the scenario's degrees F at the entity boundary
    variant["config"] = config
    return variant


# Goldens whose assertions cannot be judged the same on a Celsius install. They are NEVER counted as passes: the replay
# prints them as "not comparable" and states the count. The list only falls: a listed scenario that now passes, or an
# unlisted one that fails, fails the replay. It held 37 after the first replay (#1970: 13 "rounding", 24 "card text");
# Issue #1976 made all 37 judgeable (tools/sim_harness/celsius_judging.py: text, temperatures, setpoints and lead
# times by meaning; run_production.py: the engine receives the reading the Celsius sensor reported, a remote sensor
# reports in C), so it is empty. A scenario added later that cannot be judged in Celsius goes here with its reason.
NOT_COMPARABLE_IN_CELSIUS: dict[str, str] = {}
