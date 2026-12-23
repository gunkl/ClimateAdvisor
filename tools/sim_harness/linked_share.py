"""Scenario event ``linked_share`` (Issue #1986): what the linked zones decided for the simulated zone.

A scenario has one zone. The other zones are not simulated: the event states the decision (``linked_group.Share``) and
everything after it is production code (the hold on the band, the write, Status, the plan, the chart). Fields:

* ``why``: ``house`` (another system heats the house), ``opposite``, ``order``, ``turn`` (another zone runs alone), or
  ``none`` (nothing any more)
* ``family``: ``heat`` (default) or ``cool``, the job this zone leaves to the other
* ``other``: the other zone's name, for the texts
* ``back_f``: with ``order`` and ``turn``, how far off its target the zone waits (default: production's)
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def apply_linked_share(coordinator: Any, event: Mapping[str, Any]) -> None:
    """Give the zone the decision, the way ``LinkedGroupRunner`` tells a zone."""
    from custom_components.climate_advisor import linked_group as lg  # noqa: PLC0415
    from custom_components.climate_advisor.linked_group_live import LinkedGroupRunner, holds_for  # noqa: PLC0415

    class _Stated(LinkedGroupRunner):
        """The runner with the decision stated by the scenario instead of read from other zones."""

        def _check(self, why: str) -> None:
            """Nothing to decide."""

        def name(self, zone_id: str) -> str:
            """The scenario's own names."""
            return zone_id

    family, why = str(event.get("family", lg.FAMILY_HEAT)), str(event.get("why", lg.WHY_HOUSE))
    other = str(event.get("other", "Bedroom"))
    if why == "none":
        share = lg.NO_SHARE
    elif why in (lg.WHY_ORDER, lg.WHY_TURN):
        usual = lg.STAND_BACK_F if why == lg.WHY_ORDER else lg.TURN_HOLD_BACK_F
        back = float(event.get("back_f", usual))
        heat = family == lg.FAMILY_HEAT
        share = lg.Share(back_heat_f=back if heat else 0.0, back_cool_f=0.0 if heat else back, why=why, other=other)
    else:
        share = lg.Share(blocked=frozenset({family}), why=why, other=other, house=why == lg.WHY_HOUSE)
    runner = coordinator.__dict__.get("linked_group")
    if not isinstance(runner, LinkedGroupRunner) or type(runner) is LinkedGroupRunner:
        runner = _Stated(coordinator)
        coordinator.__dict__["linked_group"] = runner
    runner.group.direction = (lg.FAMILY_COOL if family == lg.FAMILY_HEAT else lg.FAMILY_HEAT) if share.blocked else None
    runner.shares = {str(coordinator._entry_id): share}
    if coordinator.automation_engine.set_linked_hold(*holds_for(share)):
        coordinator.linked_hold_changed()
