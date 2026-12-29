"""Issue #1880: detection notices follow Home Assistant's Repairs pattern.

Occupant view: the furnace trips its high limit several times a day and the occupant once ignored the Repairs notice
about it; that one click hid every later trip for good. Now a notice is deleted when its problem is really gone (no
trip for ``RECAL_ISSUE_QUIET_DAYS``; for the "Ambiguous zone selection" card, no request without a zone for
``ZONE_AMBIGUOUS_QUIET_DAYS`` or only one zone left), so the problem's return shows a new notice. While it keeps
happening an ignored notice stays ignored. The recalibration notice's Fix step offers "It's been fixed", "Ignore until
it stops and comes back" and "Ignore forever" (Unignore undoes forever). A zone reload never deletes a notice.

Unit tier (HA stubbed): the pure state, the coordinator glue with a fake issue registry, the Fix flow steps and the
zone registry's card lifecycle. The real-HA proof on a virtual clock is ``tests_ha/test_thermostat_recal_1676.py`` and
``tests_ha/test_zone_param_1418.py``.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor import zone_registry  # noqa: E402
from custom_components.climate_advisor.const import (  # noqa: E402
    RECAL_ISSUE_QUIET_DAYS,
    ZONE_AMBIGUOUS_QUIET_DAYS,
)
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator  # noqa: E402
from custom_components.climate_advisor.recal_notice import STATE_KEY, RecalNotice  # noqa: E402
from custom_components.climate_advisor.repairs import (  # noqa: E402
    ThermostatRecalRepairFlow,
    async_create_fix_flow,
)

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
ENTRY = "01ABC"
RECAL_ID = f"thermostat_recalibration_{ENTRY}"
PART = "custom_components.climate_advisor.recalibration_live"


# ---- a small stand-in for Home Assistant's issue registry ----------------------------------------------------------


@dataclass
class _Issue:
    issue_id: str
    data: dict | None = None
    translation_placeholders: dict | None = None
    dismissed_version: str | None = None


@dataclass
class _Registry:
    issues: dict[str, _Issue] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)

    def async_get_issue(self, _domain: str, issue_id: str) -> _Issue | None:
        return self.issues.get(issue_id)

    def create(self, _hass: Any, _domain: str, issue_id: str, **kwargs: Any) -> None:
        old = self.issues.get(issue_id)
        self.issues[issue_id] = _Issue(
            issue_id,
            data=kwargs.get("data"),
            translation_placeholders=kwargs.get("translation_placeholders"),
            dismissed_version=old.dismissed_version if old else None,  # HA keeps an ignore through a refresh
        )

    def delete(self, _hass: Any, _domain: str, issue_id: str) -> None:
        if self.issues.pop(issue_id, None) is not None:
            self.deleted.append(issue_id)

    def ignore(self, _hass: Any, _domain: str, issue_id: str, ignore: bool) -> None:
        self.issues[issue_id].dismissed_version = "2026.10.0" if ignore else None

    def module(self) -> MagicMock:
        ir = MagicMock()
        ir.async_get.return_value = self
        ir.async_create_issue.side_effect = self.create
        ir.async_delete_issue.side_effect = self.delete
        ir.async_ignore_issue.side_effect = self.ignore
        return ir


# ---- the pure state --------------------------------------------------------------------------------------------------


def test_last_trip_only_moves_forward_and_the_quiet_spell_is_7_days() -> None:
    assert RECAL_ISSUE_QUIET_DAYS == 7 and ZONE_AMBIGUOUS_QUIET_DAYS == 7
    notice = RecalNotice()
    assert notice.quiet_spell_over(T0) is False  # no trip known: never "gone"
    notice.note_trip(T0)
    notice.note_trip(T0 - timedelta(hours=1))
    assert notice.last_trip == T0
    assert notice.quiet_spell_over(T0 + timedelta(days=7) - timedelta(seconds=1)) is False
    assert notice.quiet_spell_over(T0 + timedelta(days=7)) is True


def test_state_round_trip_and_malformed_state() -> None:
    notice = RecalNotice(last_trip=T0, ignore_forever=True)
    assert RecalNotice.from_state(notice.to_state()) == notice
    assert STATE_KEY == "thermostat_recal_notice"
    for raw in (None, [], {"last_trip": "nope"}, {"last_trip": "2026-12-01T08:00:00"}, {"ignore_forever": "yes"}):
        assert RecalNotice.from_state(raw) == RecalNotice()


# ---- the coordinator glue --------------------------------------------------------------------------------------------


class _Env:
    def __init__(self, *, guard: bool = True) -> None:
        coord = ClimateAdvisorCoordinator.__new__(ClimateAdvisorCoordinator)
        coord.hass = MagicMock()
        coord._entry_id = ENTRY
        coord.config = {"climate_entity": "climate.hall", "thermostat_recalibration_guard": guard}
        coord._async_save_state = MagicMock()
        coord._spawn = MagicMock()
        coord._zone_log_id = MagicMock(return_value=ENTRY)
        coord._indoor_zone_title = MagicMock(return_value="House")
        coord._indoor_friendly_name = MagicMock(return_value="Hallway")
        self.coord = coord
        self.registry = _Registry()
        self.ir = self.registry.module()

    def call(self, name: str, *args: Any) -> Any:
        with patch(f"{PART}.ir", self.ir), patch(f"{PART}.i18n.render", return_value="Dec 1, 8:00 AM"):
            return getattr(self.coord.recalibration, name)(*args)

    def trip(self, when: datetime) -> None:
        self.call("_raise_issue", "Bedroom", when)

    def tick(self, when: datetime) -> None:
        self.call("tick", when)

    def issue(self) -> _Issue | None:
        return self.registry.issues.get(RECAL_ID)


def test_trip_raises_a_fixable_notice_and_saves_its_time() -> None:
    env = _Env()
    env.trip(T0)
    kwargs = env.ir.async_create_issue.call_args.kwargs
    assert kwargs["is_fixable"] is True and kwargs["is_persistent"] is True and kwargs["data"] == {"entry_id": ENTRY}
    assert env.coord.recalibration._notice.last_trip == T0
    env.coord._spawn.assert_called()  # the trip time is saved at once


def test_ignored_notice_refreshes_while_trips_continue_and_is_deleted_after_a_quiet_week() -> None:
    env = _Env()
    env.trip(T0)
    env.registry.ignore(None, "", RECAL_ID, True)
    env.trip(T0 + timedelta(days=6))  # trips continue: refreshed, still ignored
    assert env.issue().dismissed_version is not None
    env.tick(T0 + timedelta(days=12))  # 6 days after the last trip
    assert env.issue() is not None
    env.tick(T0 + timedelta(days=13))
    assert env.issue() is None and env.registry.deleted == [RECAL_ID]
    env.trip(T0 + timedelta(days=20))  # the problem returns: a new notice, shown
    assert env.issue() is not None and env.issue().dismissed_version is None


def test_ignore_forever_is_never_deleted_after_a_quiet_spell() -> None:
    env = _Env()
    env.trip(T0)
    env.coord.recalibration.set_ignore_forever(True)
    env.registry.ignore(None, "", RECAL_ID, True)
    env.tick(T0 + timedelta(days=60))
    assert env.issue() is not None and env.issue().dismissed_version is not None


def test_guard_off_deletes_the_notice_and_the_forever_flag() -> None:
    env = _Env(guard=False)
    env.trip(T0)
    env.coord.recalibration.set_ignore_forever(True)
    env.tick(T0 + timedelta(minutes=5))
    assert env.issue() is None and env.coord.recalibration._notice.ignore_forever is False


def test_a_notice_from_before_the_fix_starts_its_quiet_spell_at_the_first_tick() -> None:
    env = _Env()
    env.registry.create(None, "", RECAL_ID)  # left by 1.0.33: no trip time stored
    env.tick(T0)
    assert env.issue() is not None and env.coord.recalibration._notice.last_trip == T0
    env.tick(T0 + timedelta(days=7))
    assert env.issue() is None


def test_no_notice_no_tick_work() -> None:
    env = _Env()
    env.tick(T0)
    env.ir.async_delete_issue.assert_not_called()
    assert env.coord.recalibration._notice.last_trip is None


def test_unignore_and_delete_drop_the_forever_flag_other_issues_do_not() -> None:
    env = _Env()
    env.trip(T0)
    env.coord.recalibration.set_ignore_forever(True)
    env.registry.ignore(None, "", RECAL_ID, True)
    env.call("_issue_updated", {"action": "update", "domain": "climate_advisor", "issue_id": RECAL_ID})
    assert env.coord.recalibration._notice.ignore_forever is True  # still ignored (a refresh)
    other = {"action": "update", "domain": "climate_advisor", "issue_id": "thermostat_recalibration_OTHER"}
    env.registry.ignore(None, "", RECAL_ID, False)
    env.call("_issue_updated", other)
    env.call("_issue_updated", {"action": "update", "domain": "shelly", "issue_id": RECAL_ID})
    assert env.coord.recalibration._notice.ignore_forever is True
    env.call("_issue_updated", {"action": "update", "domain": "climate_advisor", "issue_id": RECAL_ID})
    assert env.coord.recalibration._notice.ignore_forever is False  # the occupant un-ignored it
    env.coord.recalibration.set_ignore_forever(True)
    env.call("_issue_updated", {"action": "remove", "domain": "climate_advisor", "issue_id": RECAL_ID})
    assert env.coord.recalibration._notice.ignore_forever is False


def test_state_dict_carries_the_additive_key() -> None:
    env = _Env()
    env.trip(T0)
    assert env.coord.recalibration._notice.to_state() == {"last_trip": T0.isoformat(), "ignore_forever": False}
    env.coord.recalibration.restore({"last_trip": T0.isoformat(), "ignore_forever": True})
    assert env.coord.recalibration._notice == RecalNotice(last_trip=T0, ignore_forever=True)


# ---- the Fix step ----------------------------------------------------------------------------------------------------


def _flow(registry: _Registry, coordinator: Any = None) -> tuple[ThermostatRecalRepairFlow, MagicMock]:
    flow = asyncio.run(async_create_fix_flow(MagicMock(), RECAL_ID, {"entry_id": ENTRY}))
    assert isinstance(flow, ThermostatRecalRepairFlow)
    hass = MagicMock()
    entry = MagicMock()
    entry.runtime_data = coordinator
    hass.config_entries.async_get_entry.return_value = entry
    flow.hass = hass
    flow.issue_id = RECAL_ID
    return flow, registry.module()


def test_fix_flow_menu_offers_the_three_choices() -> None:
    registry = _Registry()
    registry.create(None, "", RECAL_ID, translation_placeholders={"zone": "House"})
    flow, ir = _flow(registry)
    with patch("custom_components.climate_advisor.repairs.ir", ir):
        result = asyncio.run(flow.async_step_init())
    assert result["type"] == "menu"
    assert result["menu_options"] == ["fixed", "ignore_until_back", "ignore_forever"]
    assert result["description_placeholders"] == {"zone": "House"}


@pytest.mark.parametrize(
    ("step", "forever", "ignored", "kind"),
    [
        ("async_step_fixed", False, None, "create_entry"),
        ("async_step_ignore_until_back", False, True, "abort"),
        ("async_step_ignore_forever", True, True, "abort"),
    ],
)
def test_fix_flow_choices(step: str, forever: bool, ignored: bool | None, kind: str) -> None:
    registry = _Registry()
    registry.create(None, "", RECAL_ID)
    coordinator = MagicMock()
    flow, ir = _flow(registry, coordinator)
    with patch("custom_components.climate_advisor.repairs.ir", ir):
        result = asyncio.run(getattr(flow, step)())
    assert result["type"] == kind
    coordinator.recalibration.set_ignore_forever.assert_called_once_with(forever)
    if ignored is None:
        assert registry.issues.get(RECAL_ID) is None  # "It's been fixed": deleted now
    else:
        assert result["reason"] == "issue_ignored" and registry.issues[RECAL_ID].dismissed_version is not None


def test_fix_flow_without_a_loaded_zone_still_ignores() -> None:
    registry = _Registry()
    registry.create(None, "", RECAL_ID)
    flow, ir = _flow(registry, coordinator=None)
    with patch("custom_components.climate_advisor.repairs.ir", ir):
        result = asyncio.run(flow.async_step_ignore_forever())
    assert result["type"] == "abort" and registry.issues[RECAL_ID].dismissed_version is not None


def test_fix_flow_routing_without_data_uses_the_issue_id() -> None:
    flow = asyncio.run(async_create_fix_flow(MagicMock(), RECAL_ID, None))
    assert isinstance(flow, ThermostatRecalRepairFlow) and flow._entry_id == ENTRY


# ---- the "Ambiguous zone selection" card -----------------------------------------------------------------------------

AMB = "zone_resolution_ambiguous"


def _zr(registry: _Registry, now: datetime):
    return (
        patch("custom_components.climate_advisor.zone_registry.ir", registry.module()),
        patch("custom_components.climate_advisor.zone_registry.dt_util.utcnow", return_value=now),
    )


def test_an_ignored_card_is_refreshed_not_deleted_and_recreated() -> None:
    registry = _Registry()
    hass = MagicMock()
    a, b = _zr(registry, T0)
    with a, b:
        zone_registry._raise_ambiguous_issue(hass, request="GET /x", outcome="refused")
        registry.ignore(None, "", AMB, True)
        zone_registry._raise_ambiguous_issue(hass, request="GET /y", outcome="refused")
    issue = registry.issues[AMB]
    assert registry.deleted == [] and issue.dismissed_version is not None  # Ignore sticks (was: shown again)
    assert issue.translation_placeholders["request"] == "GET /y" and issue.data == {"last_request": T0.isoformat()}


def test_the_card_is_deleted_after_a_quiet_week_and_comes_back_shown() -> None:
    registry = _Registry()
    hass = MagicMock()
    hass.data = {zone_registry._WARNED_STATE_KEY: {"token": "x"}}
    a, b = _zr(registry, T0)
    with a, b:
        zone_registry._raise_ambiguous_issue(hass, request="GET /x", outcome="refused")
        registry.ignore(None, "", AMB, True)
        assert zone_registry.expire_ambiguous_issue(hass, T0 + timedelta(days=7) - timedelta(seconds=1)) is False
        assert zone_registry.expire_ambiguous_issue(hass, T0 + timedelta(days=7)) is True
    assert AMB not in registry.issues and zone_registry._WARNED_STATE_KEY not in hass.data
    a, b = _zr(registry, T0 + timedelta(days=9))
    with a, b:
        zone_registry._raise_ambiguous_issue(hass, request="GET /x", outcome="refused")
    assert registry.issues[AMB].dismissed_version is None


def test_a_card_from_before_the_fix_starts_its_quiet_week_now() -> None:
    registry = _Registry()
    registry.create(None, "", AMB, translation_placeholders={"request": "GET /x", "outcome": "refused"})
    hass = MagicMock()
    a, b = _zr(registry, T0)
    with a, b:
        assert zone_registry.expire_ambiguous_issue(hass, T0) is False
        assert registry.issues[AMB].data == {"last_request": T0.isoformat()}
        assert registry.issues[AMB].translation_placeholders == {"request": "GET /x", "outcome": "refused"}
        assert zone_registry.expire_ambiguous_issue(hass, T0 + timedelta(days=7)) is True
        assert zone_registry.expire_ambiguous_issue(hass, T0 + timedelta(days=8)) is False  # nothing left


def test_active_zone_count_skips_disabled_and_excluded_zones() -> None:
    hass = MagicMock()
    entries = [MagicMock(entry_id=e, disabled_by=d) for e, d in (("a", None), ("b", None), ("c", "user"))]
    hass.config_entries.async_entries.return_value = entries
    assert zone_registry.active_zone_count(hass) == 2
    assert zone_registry.active_zone_count(hass, excluding="a") == 1


def test_expiry_never_raises_and_reads_only_an_aware_time() -> None:
    hass = MagicMock()
    broken = MagicMock()
    broken.async_get.side_effect = RuntimeError("registry gone")
    with patch("custom_components.climate_advisor.zone_registry.ir", broken):
        assert zone_registry.expire_ambiguous_issue(hass, T0) is False
    for stored in ({"last_request": "2026-12-01T08:00:00"}, {"last_request": 5}, None):
        assert zone_registry._last_unscoped_request(_Issue(AMB, data=stored)) is None
    assert zone_registry._last_unscoped_request(_Issue(AMB, data={"last_request": T0.isoformat()})) == T0


def test_fix_flow_built_outside_the_flow_manager_targets_the_zone_issue() -> None:
    registry = _Registry()
    registry.create(None, "", RECAL_ID)
    registry.create(None, "", "thermostat_recalibration_default")
    for entry_id, issue_id in ((ENTRY, RECAL_ID), (None, "thermostat_recalibration_default")):
        flow = ThermostatRecalRepairFlow(entry_id)
        flow.hass = MagicMock()
        flow.hass.config_entries.async_entries.return_value = []
        with patch("custom_components.climate_advisor.repairs.ir", registry.module()):
            asyncio.run(flow.async_step_ignore_until_back())
        assert registry.issues[issue_id].dismissed_version is not None
