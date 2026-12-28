"""Issue #1984: "If someone comes home" during a high-cost period set to Lower or Off.

Occupant view: the house is empty, heating is off for the 14:00-19:00 high-cost period, and someone comes home at 16:00.
"Stay with the plan" (the default) leaves heating off until 19:00. "Go to comfort" brings the usual temperatures back at
16:00 until 19:00. Leaving again gives the schedule's choice back when the Away temperatures start.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import i18n  # noqa: E402
from custom_components.climate_advisor.engine_inputs import TOU_PEAK_NONE  # noqa: E402
from custom_components.climate_advisor.peak_arrival import PeakArrival  # noqa: E402
from custom_components.climate_advisor.scheduler import (  # noqa: E402
    ON_ARRIVAL_COMFORT,
    ON_ARRIVAL_STAY,
    schedule_from_dict,
    schedule_to_dict,
)
from tests.test_config_flow import FULL_CONFIG, _make_options_flow  # noqa: E402
from tests.test_tou_peak_1984c import _NOW, IN_WINDOW, MON, OFF, _off_coord  # noqa: E402
from tools.sim_harness.promise_probe import PromiseProbe  # noqa: E402
from tools.sim_harness.run_production import run_production_scenario  # noqa: E402

GOLDEN = Path(__file__).resolve().parents[1] / "tools" / "simulations" / "golden"

COMFORT = {**OFF, "on_arrival": "comfort"}
DAY = timedelta(hours=24)


def _sched(**kw):
    parsed = schedule_from_dict({**COMFORT, **kw})
    assert parsed is not None
    return parsed


def _home_at(hour: int, minute: int = 0) -> PeakArrival:
    arrival = PeakArrival(empty=True)
    arrival.arrived(MON.replace(hour=hour, minute=minute))
    return arrival


class TestStorage:
    def test_only_a_changed_choice_is_stored_and_an_unknown_one_stays_with_the_plan(self):
        assert schedule_to_dict(_sched()) == COMFORT
        assert "on_arrival" not in schedule_to_dict(_sched(on_arrival="stay"))
        assert _sched(on_arrival="later_version").on_arrival == ON_ARRIVAL_STAY
        assert schedule_from_dict(OFF).on_arrival == ON_ARRIVAL_STAY

    def test_the_arrival_survives_a_restart(self):
        parse = datetime.fromisoformat
        arrival = PeakArrival(empty=True)
        assert PeakArrival().to_state() is None
        assert arrival.to_state() == {"empty": True, "arrived_at": None}
        arrival.arrived(datetime(2026, 1, 13, 16, tzinfo=UTC))
        again = PeakArrival()
        again.restore(arrival.to_state(), parse)
        assert again == arrival

    @pytest.mark.parametrize("raw", [None, "x", {"arrived_at": 5}, {"arrived_at": "2026-01-13T16:00:00"}])
    def test_an_unreadable_saved_arrival_is_none(self, raw):
        arrival = PeakArrival()
        arrival.restore(raw, datetime.fromisoformat)
        assert arrival == PeakArrival()


class TestPeriod:
    def test_go_to_comfort_from_the_arrival_to_the_end_of_that_period_only(self):
        schedules, arrival = [_sched(days=["all"])], _home_at(16)
        assert arrival.peak_at(schedules, MON.replace(hour=15, minute=59)).during == "off"
        assert arrival.peak_at(schedules, MON.replace(hour=16)) == TOU_PEAK_NONE
        assert arrival.peak_at(schedules, MON.replace(hour=18, minute=59)) == TOU_PEAK_NONE
        assert arrival.peak_at(schedules, MON.replace(hour=15) + DAY).during == "off"  # tomorrow's period

    def test_stay_with_the_plan_changes_nothing(self):
        schedules, arrival = [_sched(on_arrival="stay")], _home_at(16)
        assert arrival.peak_at(schedules, MON.replace(hour=17)).during == "off"
        assert arrival.relaxed_peak(schedules, MON.replace(hour=17)) is None

    def test_coming_home_before_the_period_or_from_home_to_guest_is_no_arrival_in_it(self):
        assert _home_at(13, 55).peak_at([_sched()], IN_WINDOW).during == "off"
        arrival = PeakArrival()
        arrival.arrived(IN_WINDOW)  # Home to Guest: the house was not empty
        assert arrival.arrived_at is None

    def test_the_plan_drops_the_relaxed_period_and_keeps_tomorrows(self):
        schedules, now = [_sched(days=["all"])], MON.replace(hour=16, minute=5)
        starts = [p.start for p in _home_at(16).windows(schedules, now, DAY)]
        assert starts == [MON.replace(hour=14) + DAY]
        assert [p.start for p in PeakArrival().windows(schedules, now, DAY)][0] == MON.replace(hour=14)

    def test_leaving_again_gives_the_choice_back_when_the_away_temperatures_start(self):
        schedules, arrival = [_sched()], _home_at(16)
        back = MON.replace(hour=17, minute=15)
        arrival.left(back)
        assert arrival.peak_at(schedules, MON.replace(hour=17, minute=10)) == TOU_PEAK_NONE
        assert arrival.peak_at(schedules, back).during == "off"
        (window,) = arrival.windows(schedules, MON.replace(hour=17), DAY)
        assert (window.start, window.end) == (back, MON.replace(hour=19))
        arrival.left()
        assert arrival.arrived_at is None and arrival.peak_at(schedules, back).during == "off"

    def test_back_inside_the_away_timer_is_an_arrival_too(self):
        arrival = PeakArrival()
        arrival.left(MON.replace(hour=16, minute=15))
        arrival.arrived(MON.replace(hour=16, minute=5))
        assert arrival.peak_at([_sched()], MON.replace(hour=16, minute=20)) == TOU_PEAK_NONE

    def test_overlapping_schedules_each_follow_their_own_choice(self):
        schedules = [_sched(), _sched(id="s2", during_period="lower", on_arrival="stay", start="15:00", end="20:00")]
        peak = _home_at(16).peak_at(schedules, MON.replace(hour=17))
        assert (peak.schedule_id, peak.during) == ("s2", "lower")


class TestCoordinator:
    def _arrived(self, **kw):
        c = _off_coord(**{"on_arrival": "comfort", **kw})
        c._peak_arrival = PeakArrival(empty=True)
        c._peak_arrival.arrived(IN_WINDOW)
        return c

    def test_every_reader_sees_the_usual_temperatures(self):
        c = self._arrived()
        with patch(_NOW, return_value=IN_WINDOW):
            assert c._tou_peak_now() == TOU_PEAK_NONE
            assert c._tou_peak_off_edge("heat") is None and c._promise_tou_peak_adjusted() is False
            assert c._tou_peak_relaxed().during == "off"
            assert all(p.start > IN_WINDOW for p in c._tou_peak_windows(IN_WINDOW, DAY))

    def test_stay_with_the_plan_keeps_the_safe_temperature(self):
        c = self._arrived(on_arrival="stay")
        with patch(_NOW, return_value=IN_WINDOW):
            assert c._tou_peak_off_edge("heat") == 61.0 and c._tou_peak_relaxed() is None

    def test_the_status_line_says_why(self):
        i18n.load_catalogs()
        msg = i18n.Msg("status.auto.tou_high_cost_arrival", ends=" until 7:00 PM")
        assert i18n.render(msg, "en") == (
            "TOU high-cost period active until 7:00 PM — usual temperatures, because someone came home"
        )

    @pytest.mark.parametrize(
        ("mode", "empty", "checked"), [("home", False, 1), ("away", True, 0), ("vacation", True, 0)]
    )
    def test_the_occupancy_change_records_it_before_the_band_is_written(self, mode, empty, checked):
        c = self._arrived()
        c._peak_arrival = PeakArrival(empty=not empty)
        c.sources = SimpleNamespace(router=None)
        c._async_tou_peak_check = AsyncMock()
        seen = []
        for name in ("handle_occupancy_home", "handle_occupancy_away", "handle_occupancy_vacation"):
            handler = AsyncMock(side_effect=lambda: seen.append(c._tou_peak_now().during))
            setattr(c.automation_engine, name, handler)
        with patch(_NOW, return_value=IN_WINDOW):
            asyncio.run(c._run_occupancy_handler(mode))
        assert seen == ["normal" if mode == "home" else "off"]
        assert c._peak_arrival.empty is empty and c._async_tou_peak_check.await_count == checked


# ── The schedule editor (REAL handler) ───────────────────────────────────────────────────────────────────────────
def _fields(**kw):
    return {"name": "Evening peak", "days": ["mon"], "start": "17:00:00", "end": "20:00:00", **kw}


def _edit(schedules, pick, *inputs):
    flow, captured = _make_options_flow({**FULL_CONFIG, "schedules": schedules})

    async def _run():
        forms = [await flow.async_step_scheduler({"manage": pick})]
        for user_input in inputs:
            forms.append(await flow.async_step_scheduler_edit(user_input))
        return forms

    return asyncio.run(_run()), captured


def _shown(form):
    return "on_arrival" in {str(k) for k in form["data_schema"].schema}


def test_the_choice_appears_only_for_lower_and_off():
    forms, captured = _edit(
        [], "add_new", _fields(during_period="off"), _fields(during_period="off", on_arrival="comfort")
    )
    assert not _shown(forms[0])
    assert _shown(forms[1]) and forms[1]["errors"] == {"on_arrival": "schedule_on_arrival_choose"}
    (saved,) = captured["data"]["schedules"]
    assert saved["on_arrival"] == ON_ARRIVAL_COMFORT


def test_back_to_normal_drops_the_choice():
    stored = {"id": "s", **_fields(during_period="off", on_arrival="comfort"), "cost_tag": "high"}
    forms, captured = _edit([stored], "s", _fields(during_period="normal", on_arrival="comfort"))
    assert _shown(forms[0])
    assert "on_arrival" not in captured["data"]["schedules"][0]


# ── the daily briefing's description of the day ───────────────────────────────
_NOTE = "Until the high-cost period ends, I'll hold the temperature shown above instead."


class _BriefingProbe(PromiseProbe):
    """The coordinator's own full briefing, read after every step: {(hour, minute): text}."""

    def attach(self, session):
        super().attach(session)
        self.session, self.texts = session, {}

    def step(self, label):
        new = super().step(label)
        coord, now = self.session.coordinator, self.session.now()
        if coord is not None and coord.current_classification is not None:
            self.texts[(now.hour, now.minute)] = coord._build_briefing_text(coord.current_classification)[0]
        return new


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
@pytest.mark.parametrize("choice", ["stay", "comfort"])
def test_the_day_description_does_not_promise_the_usual_temperature_during_the_period(choice, unit):
    """Lower holds less than "I'll hold 68°F through the day" says; once Go to comfort lifts it, that is right again."""
    path = GOLDEN / "tou_home_heat_period_lower_restores_on_time_1984.json"
    sc = json.loads(path.read_text(encoding="utf-8"))
    day = sc["events"][0]["time"][:11]
    for event in sc["events"]:
        if event["type"] == "classification":
            event["day_type"] = "cool"  # the day whose description names a temperature
    sc["config"]["temp_unit"] = unit
    sc["config"]["schedules"][0]["on_arrival"] = choice
    sc["events"] += [
        {"time": f"{day}14:30:00", "type": "occupancy_away"},
        {"time": f"{day}15:30:00", "type": "occupancy_home"},
    ]
    sc["events"].sort(key=lambda e: e["time"])
    probe = _BriefingProbe(scenario_name=path.stem)
    run_production_scenario({**sc, "skip_startup_coalesce": True}, use_coordinator=True, probe=probe)

    def between(start, end):
        texts = [t for at, t in probe.texts.items() if start <= at < end]
        assert texts and all("through the day" in t for t in texts)
        return {_NOTE in t for t in texts}

    assert between((12, 0), (14, 0)) == {False}
    assert between((14, 15), (14, 30)) == {True}
    assert between((15, 35), (17, 0)) == {choice == "stay"}
    assert between((17, 15), (18, 0)) == {False}
