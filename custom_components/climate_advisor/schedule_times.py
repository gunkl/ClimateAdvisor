"""The zone's wake-up time and bedtime, as read and changed while Climate Advisor runs (Issue #890).

Occupant view: the Settings "Wake-up time" and "Bedtime" can also be set from Home Assistant ``time`` entities, so an
automation (a Workday sensor, a school calendar, shift work) can change tomorrow's times. Climate Advisor keeps all
its forward planning (the early turn-down before bedtime, the overnight pre-cool, the briefing, the chart's sleep
band) and simply plans from whatever times are set. The comfort temperatures apply AT the wake-up time; heating or
cooling starts ahead of it only with "Start Early for Wake-up" on (``early_start_live``, Issue #2054).

Issue #2008: a schedule helper can give every day its own times instead (``awake_schedule``). ``sleep_plan`` is then
not None, ``schedule_time`` answers with the COMING wake-up or bedtime, and anything about another date asks the plan.

Three rules live here, so every module follows them the same way:

* ``schedule_time`` is the ONE runtime read of either time. The zone's config dict is shared by the coordinator and
  its automation engine, so a live change written with ``apply_schedule_time`` is seen by every reader at once.
* Times are stored exactly as Settings stores them, ``"HH:MM:SS"`` local wall-clock (``normalize_schedule_time``);
  seconds are always zero because every timer and window works in whole minutes.
* A held change is saved with the zone's state (``held_to_state``) and put back after a restart
  (``restore_held``), so a restart neither applies it at once nor repeats or skips an event.
* A change that would flip the zone between "awake" and "asleep" right now (a wake-up time moved to a still-future
  time while the household is up, a bedtime moved to an already-passed time) is *held* until the matching event
  happens (``holds_until``), so no wake-up or bedtime is repeated or skipped; every other change applies at once.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, MutableMapping
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .awake_schedule import SleepPlan, build_plan, week_in_use

_LOGGER = logging.getLogger(__name__)

CONF_WAKE_TIME = "wake_time"
CONF_SLEEP_TIME = "sleep_time"
SCHEDULE_TIME_KEYS: tuple[str, str] = (CONF_WAKE_TIME, CONF_SLEEP_TIME)

# What Settings offers when the occupant has not chosen (const.DEFAULT_CONFIG), shown by the entity until set.
DEFAULT_SCHEDULE_TIMES: dict[str, str] = {CONF_WAKE_TIME: "06:30:00", CONF_SLEEP_TIME: "22:30:00"}

# Which event releases a held change: a wake-up time waits for the next bedtime and a bedtime for the next wake-up.
RELEASED_BY: dict[str, str] = {CONF_WAKE_TIME: CONF_SLEEP_TIME, CONF_SLEEP_TIME: CONF_WAKE_TIME}


def schedule_time(config: Mapping[str, Any], key: str, default: Any = None) -> Any:
    """The zone's wake-up time or bedtime (``key`` is CONF_WAKE_TIME or CONF_SLEEP_TIME) as stored, else ``default``.

    The only runtime read of either time (Issue #890): callers keep their own default and their own parsing. While an
    awake schedule is in use (Issue #2008) it is the coming one; ask ``sleep_plan`` about any other date.
    """
    plan = sleep_plan(config)
    if plan is not None:
        coming = next_schedule_event(config, key, dt_util.now())
        if coming is not None:
            return f"{coming.hour:02d}:{coming.minute:02d}:00"
    return config.get(key, default)


def _normal_minute(config: Mapping[str, Any], key: str) -> int:
    at = parse_schedule_time(config.get(key)) or parse_schedule_time(DEFAULT_SCHEDULE_TIMES[key])
    assert at is not None  # narrowing: the defaults parse
    return at.hour * 60 + at.minute


def sleep_plan(config: Mapping[str, Any]) -> SleepPlan | None:
    """Every date's own nights while an awake schedule is in use (Issue #2008), or None: the fixed times apply."""
    days = week_in_use(config)
    if days is None:
        return None
    return build_plan(days, _normal_minute(config, CONF_WAKE_TIME), _normal_minute(config, CONF_SLEEP_TIME))


def never_sleeps(config: Mapping[str, Any]) -> bool:
    """The awake schedule in use has no night at all (Issue #2055): no wake-up or bedtime is coming, so nothing may
    show one (``schedule_time`` answers with the normal times, which the planning code can still parse)."""
    plan = sleep_plan(config)
    return plan is not None and not plan.blocks


def next_schedule_event(config: Mapping[str, Any], key: str, now: datetime) -> datetime | None:
    """The first wake-up or bedtime (``key``) after ``now``, or None when there is none."""
    plan = sleep_plan(config)
    if plan is None:
        return _next_at(config.get(key), now)
    return plan.next_wake(now) if key == CONF_WAKE_TIME else plan.next_bed(now)


def sleep_window_times(config: Mapping[str, Any]) -> tuple[Any, Any]:
    """``(bedtime, wake-up time)`` as the text the prediction models and their archive carry.

    With an awake schedule in use both are the whole week as one text (``SleepPlan.token``), which
    ``predictor_v4.in_sleep_window`` reads, so a forecast for Saturday uses Saturday's night.
    """
    plan = sleep_plan(config)
    if plan is not None:
        return plan.token(), plan.token()
    return config.get(CONF_SLEEP_TIME), config.get(CONF_WAKE_TIME)


def parse_schedule_time(raw: Any) -> time | None:
    """``"HH:MM"`` / ``"HH:MM:SS"`` as a ``time`` (seconds dropped), or None when unset or malformed."""
    if not raw:
        return None
    try:
        parts = str(raw).split(":")
        return time(int(parts[0]), int(parts[1]))
    except ValueError, IndexError:
        return None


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


def normalize_schedule_time(value: time | str | None) -> str | None:
    """The stored form of ``value`` (``"HH:MM:00"``), or None when it is not a valid time."""
    parsed = (
        value.replace(second=0, microsecond=0, tzinfo=None) if isinstance(value, time) else parse_schedule_time(value)
    )
    return None if parsed is None else f"{parsed.hour:02d}:{parsed.minute:02d}:00"


def holds_until(
    key: str, new: str, config: Mapping[str, Any], now: datetime, in_window: Callable[[datetime, dict], bool]
) -> bool:
    """True when setting ``key`` to ``new`` now would flip the household between awake and asleep.

    ``in_window(now, {"sleep_time": ..., "wake_time": ...})`` is the one sleep-window test
    (``schedule_times._in_sleep_window``). Today's wake-up or bedtime has already happened, so the new value is held
    for the next one instead (``RELEASED_BY``): applying it now would repeat the event or skip it.
    """
    now_cfg = {k: config.get(k) or DEFAULT_SCHEDULE_TIMES[k] for k in SCHEDULE_TIME_KEYS}
    changed = {**now_cfg, key: new}
    return in_window(now, now_cfg) != in_window(now, changed)


def apply_schedule_time(config: MutableMapping[str, Any], key: str, value: str) -> str | None:
    """Write ``value`` into the live config; returns the value it replaced (None when none was set)."""
    previous = config.get(key)
    config[key] = value
    return None if previous is None else str(previous)


def saved_schedule_time(
    config: Mapping[str, Any], held: Mapping[str, str] | None, key: str, default: Any = None
) -> Any:
    """The time the occupant has set: a change held for the next wake-up or bedtime first, else the one in use."""
    return (held or {}).get(key) or config.get(key, default)


def _next_at(raw: Any, now: datetime) -> datetime | None:
    """The next local clock occurrence of ``raw`` ("HH:MM[:SS]") after ``now``, or None when it is unset or bad."""
    parsed = parse_schedule_time(raw)
    if parsed is None:
        return None
    at = now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
    return at if at > now else at + timedelta(days=1)


def time_for_next_event(
    key: str, config: Mapping[str, Any], held: Mapping[str, str] | None, now: datetime, default: Any = None
) -> Any:
    """The time ``key``'s own next event will use: a held change counts once the event that releases it has come.

    A held wake-up time is released at the next bedtime, a held bedtime at the next wake-up; when the releasing
    event comes before the next event of ``key`` itself, that event uses the held value, else the one in use.
    """
    if sleep_plan(config) is not None:
        return schedule_time(config, key, default)
    in_use = config.get(key, default)
    new = (held or {}).get(key)
    if not new:
        return in_use
    release = _next_at(config.get(RELEASED_BY[key], DEFAULT_SCHEDULE_TIMES[RELEASED_BY[key]]), now)
    own = _next_at(in_use if in_use is not None else DEFAULT_SCHEDULE_TIMES[key], now)
    return new if release is not None and own is not None and release < own else in_use


def coming_wake_up(
    config: Mapping[str, Any], held: Mapping[str, str] | None, now: datetime
) -> tuple[datetime | None, Mapping[str, Any]]:
    """The next wake-up that will really happen, and the settings as they will be by then (Issue #2054).

    A wake-up time changed after getting up waits for the next bedtime: tomorrow already uses the new one, also when
    its clock time is still ahead today.
    """
    if sleep_plan(config) is None:
        new = time_for_next_event(CONF_WAKE_TIME, config, held, now)
        if new != config.get(CONF_WAKE_TIME):
            bed = _next_at(config.get(CONF_SLEEP_TIME, DEFAULT_SCHEDULE_TIMES[CONF_SLEEP_TIME]), now)
            return _next_at(new, bed or now), {**config, CONF_WAKE_TIME: new}
    return next_schedule_event(config, CONF_WAKE_TIME, now), config


# The per-zone state file key (additive: older versions ignore it) holding a change that is waiting for the next
# bedtime / wake-up, so a restart keeps it waiting: {"wake_time": {"in_use", "saved", "held_at", "releases_on"}}.
HELD_KEY = "held_schedule_times"


def held_to_state(
    config: Mapping[str, Any], held: Mapping[str, str], held_at: Mapping[str, str]
) -> dict[str, dict[str, str]]:
    """The waiting changes as stored: the time in use, the saved one, when it was held and what releases it."""
    out: dict[str, dict[str, str]] = {}
    for key, saved in held.items():
        in_use = normalize_schedule_time(config.get(key) or DEFAULT_SCHEDULE_TIMES[key])
        if in_use is None or key not in RELEASED_BY:
            continue
        out[key] = {
            "in_use": in_use,
            "saved": saved,
            "held_at": held_at.get(key, ""),
            "releases_on": "sleep" if key == CONF_WAKE_TIME else "wake",
        }
    return out


def restore_held(
    raw: Any, config: Mapping[str, Any], now: datetime
) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """What a restart does with the stored waiting changes: ``(keep, applied)``.

    ``keep`` is ``{key: record}`` still waiting (the zone plans from ``record["in_use"]`` until the same event
    releases it). ``applied`` is ``{key: saved}`` whose releasing event came while Home Assistant was down. A change
    edited again while it was down (the entry no longer holds ``saved``) is dropped. Nothing is ever inferred: no
    stored record means no waiting change, exactly as before.
    """
    keep: dict[str, dict[str, str]] = {}
    applied: dict[str, str] = {}
    if not isinstance(raw, Mapping):
        return keep, applied
    for key in SCHEDULE_TIME_KEYS:
        rec = raw.get(key)
        if not isinstance(rec, Mapping):
            continue
        in_use, saved = normalize_schedule_time(rec.get("in_use")), normalize_schedule_time(rec.get("saved"))
        if in_use is None or saved is None or normalize_schedule_time(config.get(key)) != saved:
            continue
        try:
            held_at = datetime.fromisoformat(str(rec.get("held_at"))).astimezone(now.tzinfo)
        except ValueError, OverflowError:
            continue
        other = raw.get(RELEASED_BY[key])
        release_raw = other.get("in_use") if isinstance(other, Mapping) else config.get(RELEASED_BY[key])
        release = _next_at(release_raw or DEFAULT_SCHEDULE_TIMES[RELEASED_BY[key]], held_at)
        if release is not None and release <= now:
            applied[key] = saved
        else:
            keep[key] = {"in_use": in_use, "saved": saved, "held_at": held_at.isoformat()}
    return keep, applied


def _in_sleep_window(now: datetime, config: dict) -> bool:
    """Return True if ``now`` falls in the configured sleep window (Issue #249).

    The window runs ``sleep_time`` → ``wake_time``. Usually it wraps midnight (``sleep_time > wake_time``,
    e.g. 22:30 → 07:00): in-window iff ``now >= sleep_time OR now < wake_time``. A bedtime after midnight
    (``sleep_time < wake_time``, e.g. 01:00 → 07:00) does not wrap: in-window iff
    ``sleep_time <= now < wake_time`` (Issue #1376: the wrap formula alone counted the whole day as
    asleep for such a schedule). Equal times are an empty window. Returns False when either time is unset
    or malformed — callers treat "unknown" as awake (apply the daytime program), matching the prior
    inline behavior. With an awake schedule in use (Issue #2008) the night of ``now``'s own date answers.
    """
    from datetime import time as dt_time  # noqa: PLC0415

    plan = sleep_plan(config)
    if plan is not None:
        return plan.in_sleep(now)

    sleep_time = schedule_time(config, CONF_SLEEP_TIME)
    wake_time = schedule_time(config, CONF_WAKE_TIME)
    if not sleep_time or not wake_time:
        return False
    try:
        _sp = str(sleep_time).split(":")
        sleep_h, sleep_m = int(_sp[0]), int(_sp[1])
        _wp = str(wake_time).split(":")
        wake_h, wake_m = int(_wp[0]), int(_wp[1])
        now_time = now.time().replace(second=0, microsecond=0)
        sleep_t = dt_time(sleep_h, sleep_m)
        wake_t = dt_time(wake_h, wake_m)
    except ValueError, AttributeError:
        return False
    if sleep_t == wake_t:
        return False
    if sleep_t < wake_t:  # bedtime after midnight: no wrap (Issue #1376)
        return sleep_t <= now_time < wake_t
    return now_time >= sleep_t or now_time < wake_t
