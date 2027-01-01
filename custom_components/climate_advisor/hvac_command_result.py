"""What a command to the thermostat did, and the Activity Log fields that report it (Issues #1049, #1245, #1267).

The engine's writes return ``HvacCommandResult``; every row that announces a write takes its ``outcome`` from here.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class HvacCommandResult(Enum):
    """Outcome of ``_set_hvac_mode()`` (Issue #1049, Part of #1048).

    Sibling of ``FanCommandResult``. ``_set_hvac_mode()`` previously returned ``None`` on every
    path, so no caller could tell "the thermostat accepted the mode" from "the command was
    blocked, dry-run, or failed" — the invisibility at the heart of #1048 (Sensi ignored the
    mode, nothing noticed). ``UNCONFIRMED`` is a blocking call whose answer did not arrive in
    time: the thermostat's state is *unknown*, which is deliberately not ``FAILED``.
    """

    EXECUTED = "executed"
    DRY_RUN = "dry_run"
    WHF_BLOCKED = "whf_blocked"
    FAILED = "failed"
    UNCONFIRMED = "unconfirmed"
    SUPERSEDED = "superseded"  # a newer write replaced this one while its mode command was in flight
    # Issue #1699: refused before sending -- the zone cannot use this family right now (equipment, an outdoor
    # lockout or the season setting). Quiet and distinct: NOT a failure, so no re-send chain (#1302/#1308), no
    # command-failure incident and no ``hvac_mode_not_applied``.
    CAPABILITY_BLOCKED = "capability_blocked"


def hvac_outcome_label(result: HvacCommandResult | None) -> str:
    """Activity Log ``outcome`` for an event that follows a write (Issue #1049, change 5).

    ``sent`` -- the command reached the thermostat (accepted, or answer still unknown);
    ``blocked`` -- whole-house fan owns the thermostat; ``dry_run``; ``failed``;
    ``superseded`` -- a newer write replaced it; ``not_sent`` -- no write was attempted at all.
    """
    if result is None:
        return "not_sent"
    return {
        HvacCommandResult.EXECUTED: "sent",
        HvacCommandResult.UNCONFIRMED: "sent",
        HvacCommandResult.WHF_BLOCKED: "blocked",
        HvacCommandResult.DRY_RUN: "dry_run",
        HvacCommandResult.FAILED: "failed",
        HvacCommandResult.SUPERSEDED: "superseded",
        HvacCommandResult.CAPABILITY_BLOCKED: "not_sent",  # Issue #1699: refused before sending
    }[result]


@dataclass(frozen=True)
class ComfortModeWrite:
    """What the last ``_set_temperature_for_mode()`` call actually did (Issue #1245).

    ``_set_temperature_for_mode()`` returns only the command result, which cannot say WHICH family/target it
    wrote or WHY it wrote nothing. A restore event ("comfort restored to X") must report what the thermostat was
    sent, so the call records it here -- the one source for every caller that announces a restore.

    ``family``/``target_f`` are the resolved band edge for the family the write was attempted for (None when no
    write was attempted). ``held_reason`` is non-None when nothing was written: ``whf_session`` (the whole-house
    fan owns the thermostat), ``blower_hold`` (blower ventilation through an open window keeps it Off, Rule 3),
    ``occupancy_redirect`` (away/vacation redirected to setback) or ``no_family`` (the resolver chose neither).

    Issues #1267 / #1596: ``_apply_comfort_band()`` keeps its own record of the same shape (``_last_band_write``) so the
    setback / bedtime / wake-up rows report what was sent; it adds ``window_open`` (a monitored window is open, the
    choke point paused instead of arming) and ``no_capable_mode`` (the thermostat has no mode for the active edge).
    Issues #1268 / #1597: the nat-vent rows use it too (``mode_write_fields()``): ``occupant_change`` (the occupant's
    change is protected), ``fan_off_pending`` (the fan-off was deferred, the restore follows it), ``no_window_settled``
    (no window open past its delay) and ``fan_not_started`` (the fan session took no ownership of the thermostat).
    """

    result: HvacCommandResult | None = None
    family: str | None = None
    target_f: float | None = None
    held_reason: str | None = None


def mode_write_fields(write: ComfortModeWrite, *, nested: bool = False) -> dict[str, Any]:
    """Activity-row fields for what a thermostat write actually did (Issues #1267 / #1596 / #1268 / #1597).

    ``outcome`` is ``hvac_outcome_label()`` of the write (``not_sent`` when nothing was attempted); ``held_reason`` is
    present only when nothing was written. ``nested`` (the nat-vent rows' ``hvac_restore`` / ``hvac_mode_set``) adds
    ``mode``, the family the thermostat now holds, and leaves ``outcome`` out when the thermostat already held that
    mode with no write of this path (a whole-house fan session's own Off, an Off thermostat the blower keeps Off).
    Structured codes, rendered through the activity catalog.
    """
    fields: dict[str, Any] = {}
    if nested:
        fields["mode"] = write.family
    if not (nested and write.result is None and write.held_reason is None and write.family is not None):
        fields["outcome"] = hvac_outcome_label(write.result)
    if write.held_reason is not None:
        fields["held_reason"] = write.held_reason
    return fields
