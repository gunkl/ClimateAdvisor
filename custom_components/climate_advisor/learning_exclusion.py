"""Thermal-learning exclusion: the one place that says whether the house's thermal models may learn now (Issue #1545).

Occupant view: while another heat source warms the house (a heat pump, a fireplace) the furnace's thermal models
would learn from heat Climate Advisor did not make. The per-zone "Thermal learning" switch tells Climate Advisor to
stop learning; the models keep what they know and keep predicting. Everything else (monitoring, the chart log,
predictions, prediction scoring, comfort, suggestions) keeps running.

This module is pure (no Home Assistant import). The coordinator owns one :class:`ThermalLearningPause` per zone and
asks :func:`resolve` for the set of reasons learning is excluded right now:

* ``paused``: the switch is off, or it was turned back on less than ``PAUSE_TAIL_S`` ago (the other source's heat
  lingers in the house after it stops, so the hour after is not clean either);
* ``learning_off``: the ``learning_enabled`` option is off (it now stops ALL thermal learning, v4 included);
* ``recal``: the thermostat is recalibrating after a heating shutdown (Issue #1676, ``thermostat_recal``);
* ``second_source``: the zone's second thermostat heats or cools (Issue #1546, part 1): the main source's models do
  not learn from heat it did not make. Like ``recal`` it masks the samples and rows, it does not stop the refits.
* ``fireplace``: the zone's fireplace burns, or its after-heat tail runs (Issue #1545 Release 2, ``fireplace.py``).

Readers of stored rows tolerate reasons they do not know.

Every learning path consults the coordinator's single resolver, and every chart_log row written while the set is not
empty carries it as ``learn_excl`` (additive; ``reasons_from_row`` reads it, and ``recal_false`` written before this
field existed counts as ``recal``). The fits that re-read the chart log (v4, the emitter model, the night replay, the
v3 chart-log fits) skip those rows, so a period stays out of every later refit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .time_utils import seconds_since

REASON_PAUSED = "paused"
REASON_LEARNING_OFF = "learning_off"
REASON_RECAL = "recal"
REASON_SECOND_SOURCE = "second_source"
REASON_FIREPLACE = "fireplace"

#: Reasons that stop the model REFITS (v4 nightly / retry / display fits, the emitter fit, the night replay, the cycle
#: refits, the v3 fits). ``recal`` is short and per sample: its rows are masked, nothing else stops.
FIT_BLOCKING_REASONS: frozenset[str] = frozenset({REASON_PAUSED, REASON_LEARNING_OFF})

#: Seconds the ``paused`` reason lasts after the switch is turned back on (owner decision, Issue #1545): the other
#: source's heat lingers in the house, so the models must not learn from the hour after it either.
PAUSE_TAIL_S = 3600

#: Seconds the switch may stay off before Home Assistant is asked to remind the occupant (a Repairs notice).
PAUSE_REMINDER_AFTER_S = 7 * 24 * 3600

#: An after-heat tail that ended longer ago than this (two 5-minute ticks) was missed (Home Assistant was down):
#: its end is not announced, the Activity row would carry the wrong time.
THERMAL_TAIL_ANNOUNCE_WINDOW_S = 600

#: The key under which the pause is stored in the coordinator's state file (additive; an older file lacks it).
STATE_KEY = "thermal_learning"


def _parse(value: Any) -> datetime | None:
    """A stored ISO timestamp as an aware datetime, else None (a bad, naive or missing value reads as unset)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


@dataclass
class ThermalLearningPause:
    """The "Thermal learning" switch of one zone and the after-heat tail that follows it being turned back on.

    ``enabled`` is the switch (True = learning on, the default). ``off_since`` is when it was turned off (None while
    on); ``tail_until`` is when the after-heat tail ends (None when there is none).
    """

    enabled: bool = True
    off_since: datetime | None = None
    tail_until: datetime | None = None

    def turn_off(self, now: datetime) -> bool:
        """Switch learning off. True when this changed anything (a repeat is a no-op)."""
        if not self.enabled:
            return False
        self.enabled = False
        self.off_since = now
        self.tail_until = None  # off again inside a tail: the tail restarts when it is turned on next
        return True

    def turn_on(self, now: datetime) -> bool:
        """Switch learning on: the ``paused`` reason lasts ``PAUSE_TAIL_S`` more. True when this changed anything."""
        if self.enabled:
            return False
        self.enabled = True
        self.off_since = None
        self.tail_until = now + timedelta(seconds=PAUSE_TAIL_S)
        return True

    def in_tail(self, now: datetime) -> bool:
        """True while the after-heat tail runs."""
        return self.enabled and self.tail_until is not None and now < self.tail_until

    def paused(self, now: datetime) -> bool:
        """True while ``paused`` applies: the switch is off, or the tail has not ended."""
        return (not self.enabled) or self.in_tail(now)

    def tail_ended(self, now: datetime) -> bool:
        """True once a tail that was running has ended (the caller announces it once, then ``clear_tail``)."""
        return self.enabled and self.tail_until is not None and now >= self.tail_until

    def clear_tail(self) -> None:
        """Forget an ended tail."""
        self.tail_until = None

    def off_longer_than(self, now: datetime, seconds: float) -> bool:
        """True when the switch has been off for more than ``seconds``."""
        return (not self.enabled) and self.off_since is not None and seconds_since(self.off_since, now=now) > seconds

    def to_state(self) -> dict[str, Any]:
        """The stored form (additive key of the state file)."""
        return {
            "enabled": self.enabled,
            "off_since": self.off_since.isoformat() if self.off_since else None,
            "tail_until": self.tail_until.isoformat() if self.tail_until else None,
        }

    @classmethod
    def from_state(cls, raw: Any) -> ThermalLearningPause:
        """Restore from the stored form; anything missing or malformed reads as "learning on, no tail"."""
        if not isinstance(raw, Mapping):
            return cls()
        enabled = raw.get("enabled", True) is not False
        # an off switch with no stamp stays off; the reminder just never counts it
        return cls(
            enabled=enabled,
            off_since=None if enabled else _parse(raw.get("off_since")),
            tail_until=_parse(raw.get("tail_until")),
        )


def resolve(
    pause: ThermalLearningPause | None,
    now: datetime,
    *,
    learning_enabled: bool,
    recal_active: bool,
    second_source_running: bool = False,
    fireplace: bool = False,
) -> frozenset[str]:
    """The reasons thermal learning is excluded at ``now`` (empty = it may learn).

    ``fireplace`` (Issue #1545): the fire burns or its tail runs. Its rows are masked and every learning input skips
    them; it does not stop the refits (they read the masked log), like ``recal``.
    """
    reasons: set[str] = set()
    if second_source_running:
        reasons.add(REASON_SECOND_SOURCE)
    if not learning_enabled:
        reasons.add(REASON_LEARNING_OFF)
    if pause is not None and pause.paused(now):
        reasons.add(REASON_PAUSED)
    if recal_active:
        reasons.add(REASON_RECAL)
    if fireplace:
        reasons.add(REASON_FIREPLACE)
    return frozenset(reasons)


def blocks_fits(reasons: frozenset[str]) -> bool:
    """True when ``reasons`` stop the model refits (see ``FIT_BLOCKING_REASONS``)."""
    return bool(reasons & FIT_BLOCKING_REASONS)


def row_field(reasons: frozenset[str]) -> list[str] | None:
    """The chart_log ``learn_excl`` value for ``reasons``: a sorted list, or None when there is nothing to write."""
    return sorted(reasons) if reasons else None


def reasons_from_row(row: Mapping[str, Any]) -> frozenset[str]:
    """The exclusion reasons a stored chart_log row carries (empty for a clean row or an old one).

    ``learn_excl`` is read tolerantly: not a list, or entries that are not non-empty strings, are ignored, and a reason
    this version does not know is kept (a newer version may have written it). A row from before the field existed that
    carries ``recal_false`` (Issue #1676) reads as ``recal``.
    """
    out: set[str] = set()
    raw = row.get("learn_excl")
    if isinstance(raw, list):
        out.update(r for r in raw if isinstance(r, str) and r)
    legacy = row.get("recal_false")
    if isinstance(legacy, list) and any(isinstance(i, str) and i for i in legacy):
        out.add(REASON_RECAL)
    return frozenset(out)


def row_is_excluded(row: Mapping[str, Any]) -> bool:
    """True when a stored row is marked by ``learn_excl`` with any reason (the v3 chart-log fits skip it).

    Only the new field counts here: the legacy ``recal_false`` rows keep their per-sensor handling in the v4 sample
    builder (the other sensors of that row are still good). The v4 builder itself breaks its sample run only at a row
    whose reasons are not just ``recal`` (``predictor_v4._row_hard_excluded``): a ``recal`` row withholds the
    thermostat's own readings and keeps the other sensors (Issue #1676).
    """
    raw = row.get("learn_excl")
    return isinstance(raw, list) and any(isinstance(r, str) and r for r in raw)
