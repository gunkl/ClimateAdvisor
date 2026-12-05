"""Issue #1826 (observability): which toggle moved the occupancy mode, and which zone is welcoming you home.

Occupant story: a "Welcome home" arrived during a vacation and nothing in the Activity log said why. Every confirmed
occupancy change now leaves an ``occupancy_mode_changed`` row (both directions) naming the toggle whose change was
confirmed and every toggle's state at that moment, and the log line of the welcome names the trigger. With two or more
zones the welcome names the zone (one zone: the text is exactly what it was). Nothing here changes WHEN a welcome is
sent (the house-wide debounce and a stricter vacation->home confirmation are separate, undecided questions).
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from custom_components.climate_advisor import i18n
from custom_components.climate_advisor.ai_skills_context import _NO_DEDUP, EVENT_RENDERERS
from tests.test_remote_offset_gates_1194b import Night
from tests.test_welcome_home_notify import _make_classification, _make_engine, _make_hass
from tools.sim_harness import outcomes
from tools.sim_harness.fake_hass import FakeState

VACATION = "input_boolean.vacation_mode"
HOME = "binary_sensor.someone_home"


def _house() -> Night:
    n = Night(
        "hvac_fan",
        "heat",
        bedroom_f=66.0,
        config={"vacation_toggle_entity": VACATION, "home_toggle_entity": HOME, "setback_heat": 63.0},
    )
    n.fh.states.set(VACATION, FakeState(state="off"))
    n.fh.states.set(HOME, FakeState(state="on"))
    n.co._occupancy_mode = "home"
    n.ae.set_occupancy_mode("home")
    return n


def _rows(n: Night) -> list[dict]:
    return [e for e in n.co._event_log if e.get("type") == "occupancy_mode_changed"]


class TestOccupancyModeChangedEvent:
    def test_departing_to_vacation_records_the_trigger_and_every_toggle(self) -> None:
        n = _house()
        n.fh.states.set(VACATION, FakeState(state="on"))
        n.run(n.co._apply_confirmed_occupancy_change(VACATION))
        (row,) = _rows(n)
        assert (row["old_occupancy"], row["new_occupancy"], row["trigger_entity"]) == ("home", "vacation", VACATION)
        assert row["toggle_states"] == {VACATION: "on", HOME: "on"}
        assert row["zone"]

    def test_arriving_home_records_the_mirror(self) -> None:
        n = _house()
        n.fh.states.set(VACATION, FakeState(state="on"))
        n.run(n.co._apply_confirmed_occupancy_change(VACATION))
        n.fh.states.set(VACATION, FakeState(state="off"))
        n.run(n.co._apply_confirmed_occupancy_change(VACATION))
        arrive = _rows(n)[-1]
        assert (arrive["old_occupancy"], arrive["new_occupancy"], arrive["trigger_entity"]) == (
            "vacation",
            "home",
            VACATION,
        )
        assert arrive["toggle_states"] == {VACATION: "off", HOME: "on"}

    def test_an_unchanged_mode_records_nothing(self) -> None:
        n = _house()
        n.run(n.co._apply_confirmed_occupancy_change(HOME))
        assert _rows(n) == []

    def test_the_room_sensor_switch_is_announced_with_the_change_itself(self) -> None:
        """Leaving at night puts the thermostat back as the room's reading, and coming home the bedroom sensor, in the
        same step as the mode change (not up to a cycle later, after the loop's fresh step)."""
        n = _house()
        n.co._startup_coalesce_active = False
        with n.sch.installed():
            n.co._refresh_indoor_sensor_health()  # asleep at home: the bedroom sensor
        n.fh.states.set(VACATION, FakeState(state="on"))
        n.run(n.co._apply_confirmed_occupancy_change(VACATION))
        n.fh.states.set(VACATION, FakeState(state="off"))
        n.run(n.co._apply_confirmed_occupancy_change(VACATION))
        reasons = [e["reason_key"] for e in n.co._event_log if e.get("type") == "indoor_source_changed"]
        assert reasons[-2:] == [
            "status.indoor_source.reason_away_thermostat_only",
            "status.indoor_source.reason_sleep_started",
        ]

    def test_the_row_is_registered_everywhere_an_event_type_must_be(self) -> None:
        assert "occupancy_mode_changed" in EVENT_RENDERERS
        assert "occupancy_mode_changed" in _NO_DEDUP
        assert "occupancy_mode_changed" in outcomes.UNMAPPED_PRODUCTION_EVENTS

    def test_the_activity_timeline_renders_it_in_words(self) -> None:
        payload = {
            "old_occupancy": "vacation",
            "new_occupancy": "home",
            "trigger_entity": VACATION,
            "toggle_states": {VACATION: "off", HOME: "on"},
        }
        label, detail = EVENT_RENDERERS["occupancy_mode_changed"](payload, "fahrenheit")
        assert i18n.render_en(label) == "Occupancy changed: vacation → home"
        assert i18n.render_en(detail) == f"trigger: {VACATION}, toggles: {VACATION}=off, {HOME}=on"
        assert EVENT_RENDERERS["occupancy_mode_changed"]({}, "fahrenheit")[0]  # an empty payload still renders


class TestWelcomeNamesTheZone:
    @staticmethod
    def _send(zone: str | None, *, trigger: str | None = None) -> AsyncMock:
        engine = _make_engine(hass=_make_hass(climate_temp=62.0))
        engine._current_classification = _make_classification(hvac_mode="heat")
        engine.welcome_zone_name = (lambda: zone) if zone is not None else None
        engine.occupancy_trigger_entity = trigger
        notify = AsyncMock()
        engine._notify = notify
        asyncio.run(engine.handle_occupancy_home())
        return notify

    def test_one_zone_text_is_unchanged(self) -> None:
        notify = self._send(None)
        msg = notify.call_args.args[0]
        assert msg.key == "notify.welcome_home_restoring"

    def test_the_provider_returning_none_is_the_single_zone_case(self) -> None:
        engine = _make_engine(hass=_make_hass(climate_temp=62.0))
        engine._current_classification = _make_classification(hvac_mode="heat")
        engine.welcome_zone_name = lambda: None
        engine._notify = AsyncMock()
        asyncio.run(engine.handle_occupancy_home())
        assert engine._notify.call_args.args[0].key == "notify.welcome_home_restoring"

    def test_two_zones_name_the_zone_in_every_language(self) -> None:
        notify = self._send("Upstairs", trigger=VACATION)
        msg = notify.call_args.args[0]
        assert msg.key == "notify.welcome_home_zone"
        assert i18n.render_en(msg).endswith("(Upstairs)")
        assert i18n.render_en(msg).startswith("🏠 Welcome home!")
        assert notify.call_args.kwargs["log_trigger"] == VACATION
        for lang in ("fr", "ja", "ar"):
            assert "Upstairs" in i18n.render(msg, lang)

    def test_the_zone_provider_counts_loaded_zones(self) -> None:
        n = _house()
        for loaded, expected in (([{"entry_id": "a", "title": "Main"}], None), ([{}, {}], "Upstairs")):
            from unittest.mock import patch

            with (
                patch("custom_components.climate_advisor.zone_registry.list_zones", return_value=loaded),
                patch(
                    "custom_components.climate_advisor.zone_registry.resolve_zone_display_name",
                    return_value="Upstairs",
                ),
            ):
                assert n.co._welcome_zone_name() == expected

    def test_the_notification_log_line_names_the_trigger(self, caplog: pytest.LogCaptureFixture) -> None:
        engine = _make_engine(hass=_make_hass(climate_temp=62.0))
        engine.notify_service = "notify.notify"
        with caplog.at_level(logging.INFO, logger="custom_components.climate_advisor.automation"):
            asyncio.run(
                engine._notify(
                    i18n.Msg("notify.welcome_home_restoring"),
                    "Climate Advisor",
                    notification_type="occupancy_home",
                    log_trigger=VACATION,
                )
            )
            asyncio.run(engine._notify(i18n.Msg("notify.welcome_home_restoring"), "Climate Advisor", "occupancy_home"))
        sent = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Notification sent")]
        assert sent[0].endswith(f"type=occupancy_home trigger={VACATION}")
        assert "trigger=" not in sent[1]

    def test_the_trigger_is_set_only_around_the_handler(self) -> None:
        n = _house()
        seen: list[str | None] = []
        real = n.ae.handle_occupancy_vacation

        async def spy() -> None:
            seen.append(n.ae.occupancy_trigger_entity)
            await real()

        n.ae.handle_occupancy_vacation = spy
        n.fh.states.set(VACATION, FakeState(state="on"))
        n.run(n.co._apply_confirmed_occupancy_change(VACATION))
        assert seen == [VACATION] and n.ae.occupancy_trigger_entity is None
