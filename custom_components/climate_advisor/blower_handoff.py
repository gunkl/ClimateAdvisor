"""Handing a blower Climate Advisor started back to the thermostat (balancing runs, tests and the fireplace).

Occupant view: a blower Climate Advisor turns on for a few minutes goes off again, also when the thermostat's reading
arrives late (a cloud thermostat can show the old fan mode for minutes) or the "auto" command gets lost. Before, an old
reading was taken for the person's own change: the blower was let go and could run all night.

Two rules, each on what the thermostat *reads* (``on``: True, False, or None when it cannot be read):

* **Whose blower.** The fan is the person's only after it has read on and then reads something else, ``ECHO_S`` or more
  after the start. Anything else may be the reading from before the run.
* **The blower-off is owed until it has settled.** A reading that is not on settles it ``ECHO_S`` after the off
  (``UNSEEN_S`` when the run was never seen on). While it reads on, the off is sent again every ``ECHO_S``, ``RESENDS``
  times, and then given up. A fan that went off after a resend and is on again was turned on by the person: theirs.

Pure: no Home Assistant imports. Kept in memory; that an off is owed is stored by the owner. After a restart the
readings are fresh ones, so the first is trusted (``restored``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from .time_utils import seconds_since

#: How long after a command a reading may still be the old one: longer than a cloud thermostat's poll (Ecobee: 3
#: minutes), shorter than the 5-minute tick.
ECHO_S = 240.0
#: The same for a run that was never seen on: its thermostat reports later than that.
UNSEEN_S = 600.0
#: How often the off is sent again after the first time.
RESENDS = 3


class OffStep(StrEnum):
    """What to do about an owed blower-off now."""

    WAIT = "wait"
    SEND = "send"
    DONE = "done"
    GIVE_UP = "give_up"


@dataclass
class BlowerHandoff:
    """One blower run of Climate Advisor's, from its "on" until its "off" has settled."""

    started: datetime | None = None
    seen_on: bool = False
    seen_off: bool = False  # since the last blower-off
    sends: int = 0
    sent_at: datetime | None = None

    @classmethod
    def restored(cls) -> BlowerHandoff:
        """After a restart: the thermostat's readings are fresh ones."""
        return cls(seen_on=True)

    def taken_over(self, on: bool | None, now: datetime) -> bool:
        """Note the reading; True when the person (or their automation) changed the blower during the run."""
        if on:
            self.seen_on = True
        return on is False and self.seen_on and self._past(self.started, ECHO_S, now)

    def off_sent(self, now: datetime) -> None:
        self.sends += 1
        self.sent_at = now
        self.seen_off = False

    def off_step(self, on: bool | None, now: datetime) -> OffStep:
        """What the owed blower-off needs, by the reading ``on``."""
        if on is None:
            return OffStep.WAIT
        if on:
            self.seen_on = True
            if self.sends > 1 and self.seen_off:
                return OffStep.DONE  # it did go off: the person turned it on again
            if not self._past(self.sent_at, ECHO_S, now):
                return OffStep.WAIT
            return OffStep.GIVE_UP if self.sends > RESENDS else OffStep.SEND
        self.seen_off = True
        if self.sent_at is None:  # the off could not be sent yet
            return OffStep.DONE if self.seen_on or self._past(self.started, UNSEEN_S, now) else OffStep.SEND
        return OffStep.DONE if self._past(self.sent_at, ECHO_S if self.seen_on else UNSEEN_S, now) else OffStep.WAIT

    @staticmethod
    def _past(at: datetime | None, seconds: float, now: datetime) -> bool:
        """``seconds`` have passed since ``at`` (None: long ago)."""
        return at is None or seconds_since(at, now=now) >= seconds
