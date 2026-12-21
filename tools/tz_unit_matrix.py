"""The timezone / temperature-unit axes of the test runs, and the matrix CI runs them in (Issue #1970).

Occupant first: a household in Auckland, Kolkata or Chicago, or one that reads Celsius, lives in a clock and a unit
the default test run (UTC, Fahrenheit) never uses. Timezone bugs (#107, #190, #323, #1199, #1244, #1607) and unit bugs
(#128, #1015, #1018, #1397, ...) reached real homes because only a test someone wrote for that exact case looked there.

Three settings, all optional; unset means exactly the behaviour before this module existed:

* ``TZ``                  the host clock's zone (libc, ``datetime.now()`` with no zone, ``time.localtime``).
* ``CA_TEST_HA_TZ``       Home Assistant's configured zone (``dt_util.DEFAULT_TIME_ZONE``, ``hass.config.time_zone``).
* ``CA_TEST_TEMP_UNIT``   ``F`` or ``C``: Climate Advisor's ``temp_unit`` and Home Assistant's unit system, for every
                          test that does not pin a unit itself (a test that names its unit keeps it).

The host and Home Assistant zones are separate axes on purpose: a bug that reads the host clock where it should read
Home Assistant's, or the other way round, only shows when the two differ.

``MATRIX`` below is the one place the combinations live. ``.github/workflows/validate.yml`` (job ``tz-matrix``) and
``.github/workflows/nightly-tz-unit.yml`` repeat them because a workflow cannot import Python;
``tests/test_tz_unit_matrix_1970.py`` fails when they disagree.

Standard library only (the real-HA tier imports it too).
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import tzinfo
from zoneinfo import ZoneInfo

ENV_HA_TZ = "CA_TEST_HA_TZ"
ENV_UNIT = "CA_TEST_TEMP_UNIT"
ENV_HOST_TZ = "TZ"

UNIT_KEYS = {"F": "fahrenheit", "C": "celsius"}
_UNIT_ALIASES = {"f": "F", "fahrenheit": "F", "us": "F", "c": "C", "celsius": "C", "metric": "C"}


@dataclass(frozen=True)
class Combo:
    """One run of the marked subset (PR) or the full unit tier (nightly)."""

    name: str  # short id used in job names and failure titles
    host_tz: str  # TZ (libc clock)
    ha_tz: str  # CA_TEST_HA_TZ (Home Assistant's configured zone)
    unit: str  # "F" | "C"
    why: str  # the failure this combination is chosen to expose

    def label(self) -> str:
        """The text a failing run names: all three axes."""
        return f"host={self.host_tz} ha={self.ha_tz} unit={self.unit}"


# --- PR matrix: the tz_sensitive / unit_sensitive subset, one job per row -------------------------------------------
# Each row is chosen for the failure it exposes. Host and HA zones differ in most rows so naive-datetime and libc
# use shows up; the rows where they match cover the real-world common case (one zone everywhere).
PR_MATRIX: tuple[Combo, ...] = (
    Combo(
        "utc-host-chicago-ha",
        "UTC",
        "America/Chicago",
        "F",
        "HA zone differs from the host's: code using datetime.now() / time.localtime where dt_util.now() is meant "
        "(#107, #190, #323) reads UTC and is hours off; northern-hemisphere DST (#1199, #1244, #1607).",
    ),
    Combo(
        "chicago-chicago",
        "America/Chicago",
        "America/Chicago",
        "F",
        "the common real-world home: both clocks in one DST zone, so wall-clock + timedelta arithmetic across the "
        "March and November changes is tested with no help from a UTC host (#1199, #1244).",
    ),
    Combo(
        "utc-host-auckland-ha",
        "UTC",
        "Pacific/Auckland",
        "F",
        "southern hemisphere: DST changes on the opposite dates, and the local date runs a day ahead of UTC for "
        "half of every day (the #190 forecast-date shape in the other direction).",
    ),
    Combo(
        "kolkata-kolkata",
        "Asia/Kolkata",
        "Asia/Kolkata",
        "F",
        "+5:30 with no DST: a half-hour offset breaks hour-only arithmetic and whole-hour offset assumptions.",
    ),
    Combo(
        "chicago-host-lord-howe-ha",
        "America/Chicago",
        "Australia/Lord_Howe",
        "F",
        "the only common zone whose DST shift is 30 minutes (a 'one hour' elapsed-time assumption is wrong twice a "
        "year), with a host zone whose own DST dates differ.",
    ),
    Combo(
        "kiritimati-kiritimati",
        "Pacific/Kiritimati",
        "Pacific/Kiritimati",
        "F",
        "+14:00, the furthest ahead of UTC: the local calendar date is a day ahead of UTC for 14 hours, so any "
        "UTC-date used as a local date is wrong most of the day.",
    ),
    Combo(
        "celsius",
        "UTC",
        "UTC",
        "C",
        "Celsius and metric units everywhere a test does not pin its own: unit conversion at every boundary "
        "(#128, #1015, #1018, #1038, #1397, #1410 ...). Also the control row: UTC / UTC.",
    ),
)

# --- Nightly: the FULL unit tier under three combinations, one of them Celsius ---------------------------------------
NIGHTLY_MATRIX: tuple[Combo, ...] = (
    Combo(
        "chicago",
        "America/Chicago",
        "America/Chicago",
        "F",
        "northern DST, one zone: the whole suite as a Chicago household sees it.",
    ),
    Combo(
        "lord-howe",
        "UTC",
        "Australia/Lord_Howe",
        "F",
        "southern DST with a 30-minute shift and a host zone that differs.",
    ),
    Combo(
        "kolkata-celsius",
        "Asia/Kolkata",
        "Asia/Kolkata",
        "C",
        "half-hour offset with Celsius: the metric, non-DST household.",
    ),
)
# The golden scenarios replayed in Celsius (tools/sim_harness/celsius_replay.py) run in UTC / UTC.
NIGHTLY_GOLDEN_COMBO = Combo("golden-celsius", "UTC", "UTC", "C", "every golden scenario with a Celsius install.")


def normalize_unit(value: str | None) -> str | None:
    """``"F"`` / ``"C"`` from any accepted spelling; None for unset or empty. Raises ValueError on anything else."""
    if value is None or not value.strip():
        return None
    key = _UNIT_ALIASES.get(value.strip().lower())
    if key is None:
        raise ValueError(f"{ENV_UNIT} must be F or C, got {value!r}")
    return key


def temp_unit_setting(environ: dict[str, str] | None = None) -> str | None:
    """``"fahrenheit"`` / ``"celsius"`` when ``CA_TEST_TEMP_UNIT`` is set, else None (leave every default alone)."""
    key = normalize_unit((environ if environ is not None else os.environ).get(ENV_UNIT))
    return None if key is None else UNIT_KEYS[key]


def ha_unit_system_setting(environ: dict[str, str] | None = None) -> str | None:
    """``"metric"`` / ``"us"`` for Home Assistant's unit system, from the same setting; None when unset."""
    unit = temp_unit_setting(environ)
    return None if unit is None else ("metric" if unit == "celsius" else "us")


def ha_time_zone_name(environ: dict[str, str] | None = None) -> str | None:
    """The zone name in ``CA_TEST_HA_TZ``, validated (ZoneInfoNotFoundError / ValueError if it is not a zone)."""
    name = (environ if environ is not None else os.environ).get(ENV_HA_TZ, "").strip()
    if not name:
        return None
    ZoneInfo(name)
    return name


def ha_time_zone(environ: dict[str, str] | None = None) -> tzinfo | None:
    """Home Assistant's configured zone for this run, or None when unset (the default: UTC)."""
    name = ha_time_zone_name(environ)
    return None if name is None else ZoneInfo(name)


def apply_host_time_zone() -> None:
    """Make a ``TZ`` set in the environment take effect in this already-running process (POSIX only)."""
    if os.environ.get(ENV_HOST_TZ) and hasattr(time, "tzset"):
        time.tzset()


def describe(environ: dict[str, str] | None = None) -> str:
    """One line naming the three axes of this run (shown in the pytest header, so a failure names its combination)."""
    env = environ if environ is not None else os.environ
    return (
        f"host TZ={env.get(ENV_HOST_TZ) or 'default'}, HA TZ={env.get(ENV_HA_TZ) or 'UTC (default)'}, "
        f"unit={env.get(ENV_UNIT) or 'per test (default)'}"
    )
