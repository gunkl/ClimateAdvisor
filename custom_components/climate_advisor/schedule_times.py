"""The zone's wake-up time and bedtime, as read and changed while Climate Advisor runs (Issue #890).

Occupant view: the Settings "Wake-up time" and "Bedtime" can also be set from Home Assistant ``time`` entities, so an
automation (a Workday sensor, a school calendar, shift work) can change tomorrow's times. Climate Advisor keeps all
its forward planning (pre-heat before wake, early turn-down before bedtime, the overnight pre-cool, the briefing,
the chart's sleep band) and simply plans from whatever times are set.

Three rules live here, so every module follows them the same way:

* ``schedule_time`` is the ONE runtime read of either time. The zone's config dict is shared by the coordinator and
  its automation engine, so a live change written with ``apply_schedule_time`` is seen by every reader at once.
* Times are stored exactly as Settings stores them, ``"HH:MM:SS"`` local wall-clock (``normalize_schedule_time``);
  seconds are always zero because every timer and window works in whole minutes.
* Which day's wake-up and bedtime have already run is remembered (``events_ran``), so a restart keeps a held
  change held (``restart_holds``) instead of applying it at once and repeating or skipping an event.
* A change that would flip the zone between "awake" and "asleep" right now (a wake-up time moved to a still-future
  time while the household is up, a bedtime moved to an already-passed time) is *held* until the matching event
  happens (``holds_until``), so no wake-up or bedtime is repeated or skipped; every other change applies at once.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping
from datetime import date, datetime, time, timedelta
from typing import Any

CONF_WAKE_TIME = "wake_time"
CONF_SLEEP_TIME = "sleep_time"
SCHEDULE_TIME_KEYS: tuple[str, str] = (CONF_WAKE_TIME, CONF_SLEEP_TIME)

# What Settings offers when the occupant has not chosen (const.DEFAULT_CONFIG), shown by the entity until set.
DEFAULT_SCHEDULE_TIMES: dict[str, str] = {CONF_WAKE_TIME: "06:30:00", CONF_SLEEP_TIME: "22:30:00"}

# Which event releases a held change: a wake-up time waits for the next bedtime and a bedtime for the next wake-up.
RELEASED_BY: dict[str, str] = {CONF_WAKE_TIME: CONF_SLEEP_TIME, CONF_SLEEP_TIME: CONF_WAKE_TIME}


def schedule_time(config: Mapping[str, Any], key: str, default: Any = None) -> Any:
    """The zone's wake-up time or bedtime (``key`` is CONF_WAKE_TIME or CONF_SLEEP_TIME) as stored, else ``default``.

    The only runtime read of either time (Issue #890): callers keep their own default and their own parsing.
    """
    return config.get(key, default)


def parse_schedule_time(raw: Any) -> time | None:
    """``"HH:MM"`` / ``"HH:MM:SS"`` as a ``time`` (seconds dropped), or None when unset or malformed."""
    if not raw:
        return None
    try:
        parts = str(raw).split(":")
        return time(int(parts[0]), int(parts[1]))
    except ValueError, IndexError:
        return None


def normalize_schedule_time(value: time | str) -> str | None:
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
    (``automation._in_sleep_window``). Today's wake-up or bedtime has already happened, so the new value is held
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
    in_use = config.get(key, default)
    new = (held or {}).get(key)
    if not new:
        return in_use
    release = _next_at(config.get(RELEASED_BY[key], DEFAULT_SCHEDULE_TIMES[RELEASED_BY[key]]), now)
    own = _next_at(in_use if in_use is not None else DEFAULT_SCHEDULE_TIMES[key], now)
    return new if release is not None and own is not None and release < own else in_use


# The per-zone state file key (additive: older versions ignore it) recording the local date each event last ran.
EVENT_WAKE = "wake"
EVENT_SLEEP = "sleep"
EVENTS_RAN_KEY = "schedule_events_ran"

# A bedtime that ran yesterday evening still describes "asleep" only in the small hours; later than this a missed
# wake-up (Home Assistant was down at the time) must not be read as "still asleep".
_SMALL_HOURS_END = time(12, 0)


def events_ran(raw: Any) -> dict[str, str]:
    """The stored ``schedule_events_ran`` as ``{"wake": date, "sleep": date}``; anything unusable is dropped."""
    if not isinstance(raw, Mapping):
        return {}
    return {k: str(raw[k]) for k in (EVENT_WAKE, EVENT_SLEEP) if isinstance(raw.get(k), str) and raw[k]}


def _ran_on(ran: Mapping[str, str], event: str) -> date | None:
    try:
        return date.fromisoformat(ran[event])
    except KeyError, ValueError:
        return None


def _awake_since_events(ran: Mapping[str, str], config: Mapping[str, Any], now: datetime) -> bool | None:
    """Whether today's wake-up / bedtime having run puts the zone awake (True) or asleep (False); None: unknown."""
    wake_d, sleep_d = _ran_on(ran, EVENT_WAKE), _ran_on(ran, EVENT_SLEEP)
    today = now.date()
    wake_t = parse_schedule_time(config.get(CONF_WAKE_TIME) or DEFAULT_SCHEDULE_TIMES[CONF_WAKE_TIME])
    sleep_t = parse_schedule_time(config.get(CONF_SLEEP_TIME) or DEFAULT_SCHEDULE_TIMES[CONF_SLEEP_TIME])
    if wake_t is None or sleep_t is None:
        return None
    if wake_d == today:
        # Both ran today: the later one in the day is the latest (a bedtime after midnight comes before the wake-up).
        return not (sleep_d == today and sleep_t > wake_t)
    if sleep_d == today:
        return False
    # Bedtime before midnight ran yesterday evening: still asleep in the small hours, when no wake-up ran yet today.
    if sleep_d == today - timedelta(days=1) and sleep_t > wake_t and now.time() < _SMALL_HOURS_END:
        return False
    return None


def restart_holds(
    ran: Mapping[str, str], config: Mapping[str, Any], now: datetime, in_window: Callable[[datetime, dict], bool]
) -> tuple[str, str, str] | None:
    """After a restart: ``(key, saved time, time to plan from meanwhile)`` for the change to keep held, else None.

    Today's wake-up (or bedtime) ran, and the saved times would now put the zone back in the opposite state: the
    change was held before the restart. Holding the same change keeps the zone in its state; it releases at the
    next event exactly as it would have without the restart. Without a record (an older state file) nothing is held.
    """
    awake = _awake_since_events(ran, config, now)
    if awake is None:
        return None
    cfg = {k: config.get(k) or DEFAULT_SCHEDULE_TIMES[k] for k in SCHEDULE_TIME_KEYS}
    if in_window(now, cfg) != awake:  # the saved times already agree with what happened
        return None
    wake_t, sleep_t = parse_schedule_time(cfg[CONF_WAKE_TIME]), parse_schedule_time(cfg[CONF_SLEEP_TIME])
    assert wake_t is not None and sleep_t is not None  # narrowing: checked by _awake_since_events
    here = now.time().replace(second=0, microsecond=0)
    # Awake but the saved times say asleep: a wake-up time moved later (still ahead), else a bedtime moved earlier
    # (already passed). Asleep but the saved times say awake: a bedtime moved later, else a wake-up moved earlier.
    if awake:
        order = [CONF_WAKE_TIME] if wake_t > here else []
        order += [CONF_SLEEP_TIME] if sleep_t <= here else []
    else:
        order = [CONF_SLEEP_TIME] if sleep_t > here else []
        order += [CONF_WAKE_TIME] if wake_t <= here else []
    stand_in = f"{(now - timedelta(minutes=1)).hour:02d}:{(now - timedelta(minutes=1)).minute:02d}:00"
    for key in order:
        # The time in use until the held one releases: just passed, so the zone stays in the state it is in.
        if in_window(now, {**cfg, key: stand_in}) != awake:
            return key, cfg[key], stand_in
    return None
