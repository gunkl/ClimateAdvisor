"""Issue #2179: what the features did, and that no feature can be left off the Debug page."""

from __future__ import annotations

import ast
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from custom_components.climate_advisor import feature_watch as fw
from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS
from custom_components.climate_advisor.operation_timeline import TIMELINE_TRIGGER_EVENTS
from custom_components.climate_advisor.promise_journal import mark_from_event

CA = Path(__file__).parents[1] / "custom_components" / "climate_advisor"
NOW = datetime(2026, 1, 13, 20, 0, tzinfo=UTC)


def _ended(name: str, start_h: float, hours: float, **more):
    since = NOW - timedelta(hours=start_h)
    return {
        "type": fw.EVENT_ENDED,
        "time": (since + timedelta(hours=hours)).isoformat(),
        "feature": name,
        "since": since.isoformat(),
        **more,
    }


def _week(events, acting=None):
    return {row["id"]: row for row in fw.week_summary(events, acting or {}, NOW)}


def test_times_minutes_and_heating_are_added_up():
    week = _week([_ended(fw.HIGH_COST, 30, 2, ran_min=10), _ended(fw.HIGH_COST, 6, 3, ran_min=0)])
    assert week == {fw.HIGH_COST: {"id": fw.HIGH_COST, "times": 2, "now": False, "minutes": 300, "ran_min": 10}}


def test_heating_is_only_said_when_it_is_known_for_every_one():
    assert "ran_min" not in _week([_ended(fw.HIGH_COST, 30, 2, ran_min=10), _ended(fw.HIGH_COST, 6, 3)])[fw.HIGH_COST]


def test_only_the_part_inside_the_week_counts():
    week = _week([_ended(fw.AWAY_OFF, 24 * 8, 48), _ended(fw.NO_HEAT, 24 * 9, 24)])
    assert list(week) == [fw.AWAY_OFF] and week[fw.AWAY_OFF]["minutes"] == 24 * 60


def test_one_under_way_counts_until_now():
    week = _week([], {fw.COMFORT_PERIOD: fw.Spell(NOW - timedelta(minutes=40))})
    assert week[fw.COMFORT_PERIOD] == {"id": fw.COMFORT_PERIOD, "times": 1, "now": True, "minutes": 40}


def test_what_other_parts_record_is_counted():
    at = (NOW - timedelta(hours=1)).isoformat()
    hold = {"type": "heat_source_hold", "time": at, "phase": "released"}
    week = _week(
        [
            {"type": "arrival_preheat_started", "time": at},
            {"type": "blower_balance_ended", "time": at},
            {"type": fw.EVENT_TURNED_ON, "time": at},
            {**hold, "reason": "takeover"},
            {**hold, "phase": "held"},
            {"type": "something_else", "time": at},
            {"type": fw.EVENT_ENDED, "time": "broken"},
            {"type": fw.EVENT_ENDED, "time": at, "feature": "unknown"},
        ]
    )
    assert {k: v["times"] for k, v in week.items()} == dict.fromkeys(fw.COUNTED, 1)


@pytest.mark.parametrize(
    ("mode", "room", "ready"),
    [("heat", 69.2, True), ("heat", 68.0, False), ("cool", 70.8, True), ("cool", 72.0, False)],
)
def test_ready_on_time(mode, room, ready):
    event = _ended(fw.START_EARLY, 3, 1, mode=mode, target=70.0, indoor_f=room)
    event["ready_at"] = event["time"]
    assert fw.ready_on_time(event) is ready
    row = _week([event])[fw.START_EARLY]
    assert (row["ready"], row["checked"]) == (int(ready), 1)


def test_a_start_called_off_early_or_unread_is_not_judged():
    event = _ended(fw.START_EARLY, 3, 1, mode="heat", target=70.0, indoor_f=60.0)
    event["ready_at"] = (NOW + timedelta(hours=1)).isoformat()
    assert fw.ready_on_time(event) is None
    assert fw.ready_on_time({**event, "ready_at": event["time"], "indoor_f": None}) is None


def test_the_heating_of_a_stretch_past_midnight_is_unknown():
    spell = fw.Spell(NOW - timedelta(hours=2), 30.0)
    assert fw.ended_payload(fw.HIGH_COST, spell, NOW, 45.0)["ran_min"] == 15
    assert "ran_min" not in fw.ended_payload(fw.HIGH_COST, spell, NOW + timedelta(hours=8), 45.0)
    assert "ran_min" not in fw.ended_payload(fw.HIGH_COST, spell, NOW, 5.0), "the count started again"


def test_a_saved_stretch_survives_and_a_damaged_one_is_dropped():
    spell = fw.Spell(NOW, 3.0, {"until": "x"})
    assert fw.Spell.from_dict(json.loads(json.dumps(spell.to_dict()))) == spell
    for damaged in (None, [], {}, {"since": 5}, {"since": "no"}, {"since": "2026-01-01T00:00:00"}):
        assert fw.Spell.from_dict(damaged) is None


def test_the_new_events_change_no_decision():
    for kind in (fw.EVENT_STARTED, fw.EVENT_ENDED, fw.EVENT_TURNED_ON):
        assert kind not in TIMELINE_TRIGGER_EVENTS
        assert mark_from_event(NOW, kind, {"feature": fw.HIGH_COST}) is None


@pytest.mark.parametrize("name", fw.WATCHED)
def test_activity_says_it_in_words(name):
    payload = {"feature": name, "until": NOW.isoformat(), "minutes": 120, "ran_min": 0}
    for kind in (fw.EVENT_STARTED, fw.EVENT_ENDED):
        text = " ".join(EVENT_RENDERERS[kind](payload, "fahrenheit"))
        assert "{" not in text and "common." not in text
    assert "stayed off" in text
    assert "ran" in " ".join(EVENT_RENDERERS[fw.EVENT_ENDED]({**payload, "ran_min": 20}, "fahrenheit"))


def test_every_row_of_the_week_has_a_name():
    names = json.loads((CA / "frontend/i18n/common/en.json").read_text(encoding="utf-8"))
    for name in (*fw.WATCHED, *fw.COUNTED):
        assert names[f"common.feature.{name}"]


def _literal(tree: ast.Module, name: str) -> ast.expr:
    for node in tree.body:
        target = (
            node.target
            if isinstance(node, ast.AnnAssign)
            else node.targets[0]
            if isinstance(node, ast.Assign)
            else None
        )
        if isinstance(target, ast.Name) and target.id == name and node.value is not None:
            return node.value
    raise AssertionError(name)


def test_no_feature_can_be_left_off_the_debug_page():
    """A new ``feature_states`` field or optional feature must be placed in ``FEATURES`` or ``NOT_ON_DEBUG``."""
    from custom_components.climate_advisor.assistant_helper import OPTIONAL_FEATURES

    source = (CA / "feature_states.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    placed, guides, watched = set(), set(), set()
    for call in _literal(tree, "FEATURES").elts:
        args = [ast.unparse(a) for a in call.args]
        placed |= set(re.findall(r"'([a-z_]+)'", args[1])) if len(args) > 1 else set()
        guides |= set(re.findall(r"'([a-z_]+)'", args[2])) if len(args) > 2 else set()
        watched |= {getattr(fw, n) for n in re.findall(r"fw\.([A-Z_]+)", args[3])} if len(args) > 3 else set()
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "feature_states")
    fields = set(re.findall(r"\bout\['([a-z_]+)'\]", ast.unparse(fn)))
    limited = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_tou_bank_limited")
    assert "preheat_limited_to" in ast.unparse(limited)
    assert len(fields) > 15
    assert not fields - placed, "a feature_states field that the Debug page does not show"
    not_shown = set(ast.literal_eval(_literal(tree, "NOT_ON_DEBUG")))
    assert set(OPTIONAL_FEATURES) == guides | not_shown, "an optional feature the Debug page does not list"
    assert not guides & not_shown
    assert watched == set(fw.WATCHED)


def test_a_period_across_the_autumn_clock_change_is_not_an_hour_short():
    """00:30 to 03:30 on the night the clocks go back is four hours, not three."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("America/Los_Angeles")
    began = datetime(2026, 11, 1, 0, 30, tzinfo=tz)
    ended = datetime(2026, 11, 1, 3, 30, tzinfo=tz)
    assert fw.ended_payload(fw.HIGH_COST, fw.Spell(began, None, {}), ended, None)["minutes"] == 240
    (row,) = fw.week_summary([], {fw.HIGH_COST: fw.Spell(began, None, {})}, ended)
    assert row["minutes"] == 240
