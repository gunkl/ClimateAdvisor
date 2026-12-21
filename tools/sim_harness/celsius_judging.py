"""Judge a golden scenario's assertions on a Celsius install (Issue #1976).

Occupant first: on a Celsius install the card says "Cool at 24°C" where the golden says "Cool at 76°F", and the
thermostat can only be told 0.5 °C steps. Neither is a defect, so an exact comparison of the Fahrenheit number or text
cannot judge that household. This module compares by meaning, in the install's unit, and is used ONLY by the Celsius
replay (``python tools/simulate.py --unit celsius``). ``outcomes.check_assertion`` and every Fahrenheit run are not
touched, and nothing here reads a scenario differently from what its author wrote: the scenario file stays in degrees F.

What "same meaning" is:

* text: each ``N°F`` in the expected value is rendered the way the product renders it on a Celsius install
  (``temperature.format_temp``, whole degrees), then the strings are compared exactly. Everything else in the text
  (words, times, order) must match as written;
* a temperature number a card publishes (``TEMPERATURE_FIELDS``): equal within one thermostat step (0.5 °C);
* a commanded setpoint (``setpoint_writes`` / ``commanded_setpoint_at``): the thermostat holds one of the two steps
  either side of the exact number, so the commanded value must lie within one step of it, write for write;
* a lead time a temperature crossing sets (``LEAD_TIME_FIELDS``): equal within ``LEAD_TIME_TOLERANCE_MINUTES``, because
  the crossing is computed from a setpoint on the thermostat's grid.

Every other assertion type, and every other field, is judged exactly as in a Fahrenheit run.
"""

from __future__ import annotations

import math
import re
from typing import Any

from tools.sim_harness import outcomes as _out
from tools.sim_harness.multi_zone_assertions import _FIELD_NOT_FOUND, resolve_dotted_field

# One thermostat step on a Celsius install.
CELSIUS_STEP = 0.5
_EPS = 1e-6

# ``field_equals`` fields whose numbers are temperatures in degrees F: compared within one thermostat step.
TEMPERATURE_FIELDS = (
    "engine_state._next_action.hold.thresholds",
    "engine_state._next_action.hold.chart_band_now",
)

# ``field_equals`` fields that hold a clock time a temperature crossing sets (the pre-heat / pre-cool lead): compared
# within the tolerance below. A time the schedule sets (a bedtime, a period start) is never in this list.
LEAD_TIME_FIELDS = (
    "engine_state._next_action.tou_window.start",
    "engine_state._next_action.timeline.ca_steps",
)
LEAD_TIME_TOLERANCE_MINUTES = 3
# ``ca_steps`` rows are "HH:MM <kind>"; only a lead-start row is a crossing-derived time.
_LEAD_STEP_KINDS = ("precool_start", "preheat_start")

_RANGE_F = re.compile(r"(-?\d+(?:\.\d+)?)\u2013(-?\d+(?:\.\d+)?)°F")
_TEMP_F = re.compile(r"(-?\d+(?:\.\d+)?)°F")
_CLOCK_24H = re.compile(r"^(\d{2}):(\d{2})(?P<rest>.*)$")


def _to_c(value_f: float) -> float:
    from custom_components.climate_advisor.temperature import from_fahrenheit  # noqa: PLC0415

    return from_fahrenheit(value_f, "celsius")


def _step_degrees(value_f: float) -> set[int]:
    """The whole degrees C a card can show for ``value_f``: one for each thermostat step beside its exact value.

    A setpoint on the 0.5 C grid is shown in whole degrees (26.5 shows as 26 or 27, by the rounding rule), so an exact
    80 F (26.67 C) can read "26" or "27" and both mean the same thing.
    """
    exact = _to_c(value_f)
    low = math.floor(exact / CELSIUS_STEP + _EPS) * CELSIUS_STEP
    steps = {low, low + CELSIUS_STEP} if abs(exact - low) > _EPS else {low}
    return {d for s in steps for d in (math.floor(s + _EPS), math.ceil(s - _EPS))}


def _degrees_pattern(value_f: float) -> str:
    return "(?:" + "|".join(str(d) for d in sorted(_step_degrees(value_f))) + ")"


def expected_text_pattern(text: str) -> re.Pattern[str]:
    """A pattern for the expected text as a Celsius install writes it.

    Every ``N°F`` becomes the whole degrees C of the thermostat steps beside the exact value, followed by ``°C``; a
    range ("57–80°F") keeps one unit at its end, as the card writes it. The rest of the text must match exactly.
    """
    out: list[str] = []
    pos = 0
    for m in re.finditer(r"(?:(-?\d+(?:\.\d+)?)\u2013)?(-?\d+(?:\.\d+)?)°F", text):
        out.append(re.escape(text[pos : m.start()]))
        if m.group(1) is not None:
            out.append(_degrees_pattern(float(m.group(1))) + "\u2013")
        out.append(_degrees_pattern(float(m.group(2))) + "°C")
        pos = m.end()
    out.append(re.escape(text[pos:]))
    return re.compile("".join(out))


def render_expected_text(text: str) -> str:
    """The expected text as the product writes it on a Celsius install, nearest whole degree (for messages)."""
    from custom_components.climate_advisor.temperature import format_temp  # noqa: PLC0415

    def _range(m: re.Match[str]) -> str:
        return f"{format_temp(float(m.group(1)), 'celsius')[:-2]}\u2013{format_temp(float(m.group(2)), 'celsius')}"

    return _TEMP_F.sub(lambda m: format_temp(float(m.group(1)), "celsius"), _RANGE_F.sub(_range, text))


def within_one_step(actual_f: float, expected_f: float) -> bool:
    """True when ``actual_f`` is within one thermostat step (0.5 C) of ``expected_f`` (both degrees F)."""
    return abs(_to_c(actual_f) - _to_c(expected_f)) <= CELSIUS_STEP + _EPS


def _minutes(hhmm: str) -> int:
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


def _lead_time_equal(expected: str, actual: str, *, lead_rows_only: bool) -> bool:
    em, am = _CLOCK_24H.match(expected), _CLOCK_24H.match(actual)
    if not em or not am or em.group("rest") != am.group("rest"):
        return False
    if lead_rows_only and not any(k in em.group("rest") for k in _LEAD_STEP_KINDS):
        return expected == actual
    return abs(_minutes(expected) - _minutes(actual)) <= LEAD_TIME_TOLERANCE_MINUTES


def values_equal(expected: Any, actual: Any, field_path: str, *, _in_ca_steps: bool = False) -> bool:
    """``expected`` (written in degrees F) and ``actual`` (the Celsius install's) mean the same."""
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and set(expected) == set(actual)
            and all(values_equal(expected[k], actual[k], field_path) for k in expected)
        )
    if isinstance(expected, list | tuple):
        return (
            isinstance(actual, list | tuple)
            and len(expected) == len(actual)
            and all(values_equal(e, a, field_path) for e, a in zip(expected, actual, strict=True))
        )
    if isinstance(expected, str):
        if not isinstance(actual, str):
            return False
        if actual == expected or expected_text_pattern(expected).fullmatch(actual):
            return True
        if field_path in LEAD_TIME_FIELDS:
            return _lead_time_equal(expected, actual, lead_rows_only=field_path.endswith("ca_steps"))
        return False
    if isinstance(expected, bool) or expected is None:
        return actual == expected
    if isinstance(expected, int | float):
        if not isinstance(actual, int | float) or isinstance(actual, bool):
            return False
        if field_path in TEMPERATURE_FIELDS:
            return within_one_step(float(actual), float(expected))
        return actual == expected
    return actual == expected


def _setpoint_writes(result: Any) -> list[tuple[str, float]]:
    return [
        (_out._naive_iso(e["ts"]), float(e["data"]["temperature"]))
        for e in result.action_log
        if e.get("domain") == "climate"
        and e.get("service") == "set_temperature"
        and e.get("ts") is not None
        and "temperature" in e.get("data", {})
    ]


def check_assertion(result: Any, assertion: dict, decisions: list | None = None) -> str | bool:
    """``outcomes.check_assertion`` for a Celsius install: same contract, same return, three types judged by meaning."""
    expect = assertion.get("expect", "")
    if expect == "field_equals":
        path = assertion.get("field")
        if not path:
            return False
        actual = resolve_dotted_field(result, path)
        if actual is _FIELD_NOT_FOUND:
            return False
        return expect if values_equal(assertion.get("value"), actual, path) else False
    if expect in ("commanded_setpoint_at", "setpoint_writes"):
        writes = _setpoint_writes(result)
        at_str = assertion["at"]
        if expect == "commanded_setpoint_at":
            upto = [v for ts, v in writes if ts <= at_str]
            return expect if upto and within_one_step(upto[-1], float(assertion["value"])) else False
        since = assertion.get("since", "")
        got = [v for ts, v in writes if since < ts <= at_str]
        want = [float(v) for v in assertion.get("values", [])]
        if len(got) == len(want) and all(within_one_step(a, b) for a, b in zip(got, want, strict=True)):
            return expect
        return False
    return _out.check_assertion(result, assertion, decisions)
