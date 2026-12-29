"""The recalibration Repairs notice's lifecycle, following Home Assistant's Repairs pattern (Issue #1880).

Occupant view: the furnace trips its high limit a few times a day, and Climate Advisor shows a Repairs notice
(Issue #1676). Ignoring it used to hide every later trip for good. Now the notice follows Home Assistant's own rule:
it is deleted when the problem is really gone (no trip for ``RECAL_ISSUE_QUIET_DAYS``), and the next trip after that
raises a new notice, which shows even if the old one was ignored. While trips keep coming it is only refreshed, so an
ignored notice stays ignored. "Ignore forever" in the Fix step keeps it ignored through quiet spells too; Home
Assistant's Unignore undoes that.

Pure (no Home Assistant call; ``time_utils`` for DST-safe elapsed time). The ``recalibration`` part owns one per zone,
saves it under ``STATE_KEY`` (additive state key) and does the Repairs calls.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .const import RECAL_ISSUE_QUIET_DAYS
from .time_utils import seconds_since

STATE_KEY = "thermostat_recal_notice"


@dataclass
class RecalNotice:
    """When the last trip was, and whether the occupant chose "Ignore forever"."""

    last_trip: datetime | None = None
    ignore_forever: bool = False

    def note_trip(self, when: datetime) -> None:
        """A recalibration started at ``when`` (only ever moves forward)."""
        if self.last_trip is None or when > self.last_trip:
            self.last_trip = when

    def quiet_spell_over(self, now: datetime) -> bool:
        """True once there has been no trip for ``RECAL_ISSUE_QUIET_DAYS`` (False when no trip is known)."""
        return self.last_trip is not None and seconds_since(self.last_trip, now=now) >= RECAL_ISSUE_QUIET_DAYS * 86400

    def to_state(self) -> dict[str, Any]:
        return {
            "last_trip": self.last_trip.isoformat() if self.last_trip is not None else None,
            "ignore_forever": self.ignore_forever,
        }

    @classmethod
    def from_state(cls, raw: object) -> RecalNotice:
        """Read the saved state; anything missing or malformed reads as "no trip known, not ignored forever"."""
        if not isinstance(raw, dict):
            return cls()
        last_trip: datetime | None = None
        value = raw.get("last_trip")
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                parsed = None
            if parsed is not None and parsed.tzinfo is not None:
                last_trip = parsed
        return cls(last_trip=last_trip, ignore_forever=raw.get("ignore_forever") is True)
