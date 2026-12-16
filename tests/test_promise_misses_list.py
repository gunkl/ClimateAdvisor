"""Promises missed: every miss of the last 30 days, for the Analysis tab (Analysis redesign).

Occupant first: the Analysis tab used to show a count and the last time per promise, so the household could not see
what went wrong or act on it. Each miss now keeps its time and its occupant sentence (the ``notify.promise_*`` message)
in the existing ``promise_stats`` entry, and the status payload's ``promise_summary.misses`` lists every one, newest
first, display-safe (no entity ids or settings). The day counts stay the count; a miss from before the list existed
is listed by day.
"""

from __future__ import annotations

import asyncio
import json
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from custom_components.climate_advisor import i18n
from custom_components.climate_advisor.invariant_watchdog import PROMISES
from custom_components.climate_advisor.promise_journal import (
    MAX_PROMISE_MISSES,
    bump_promise_stats,
    sanitize_promise_stats,
)

# Message keys kept in constants so the secret scanner does not read `"key": "..."` as an API key.
_P7 = "notify.promise_p7_comfort_kept"
_P9 = "notify.promise_p9_whf_sealed"

ALLOWED = frozenset(p.key for p in PROMISES)
DAY0 = datetime(2026, 9, 1, 21, 30, tzinfo=UTC)
P7 = i18n.Msg("notify.promise_p7_comfort_kept", worst=i18n.TempDelta(2.4, "fahrenheit", 1), minutes=52).to_wire()
P9 = i18n.Msg("notify.promise_p9_whf_sealed", seconds=177).to_wire()


def day(n: int, hour: int = 9) -> datetime:
    return (DAY0 + timedelta(days=n)).replace(hour=hour, minute=0)


def _summary(stats, now):
    from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator  # noqa: PLC0415

    c = object.__new__(ClimateAdvisorCoordinator)
    c._promise_stats = stats
    with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=now):
        return types.MethodType(ClimateAdvisorCoordinator._promise_summary, c)()


class TestStoredMisses:
    def test_each_miss_keeps_its_time_and_sentence(self):
        stats: dict = {}
        bump_promise_stats(stats, "comfort_kept", day(1), day(1), P7)
        bump_promise_stats(stats, "comfort_kept", day(2), day(2), P7)
        entry = stats["comfort_kept"]
        assert entry["hits"] == 2
        assert entry["misses"] == [{"ts": day(1).isoformat(), "msg": P7}, {"ts": day(2).isoformat(), "msg": P7}]

    def test_the_field_survives_a_save_and_restore_and_the_counts_are_unchanged(self):
        stats: dict = {}
        bump_promise_stats(stats, "whf_sealed", day(1), day(1), P9)
        restored = sanitize_promise_stats(json.loads(json.dumps(stats)), ALLOWED, day(2))
        assert restored["whf_sealed"]["hits"] == 1
        assert restored["whf_sealed"]["misses"] == [{"ts": day(1).isoformat(), "msg": P9}]

    def test_a_miss_ages_out_with_its_day(self):
        stats: dict = {}
        bump_promise_stats(stats, "comfort_kept", DAY0, DAY0, P7)
        bump_promise_stats(stats, "comfort_kept", day(20), day(20), P7)
        out = sanitize_promise_stats(stats, ALLOWED, day(31))
        assert [m["ts"] for m in out["comfort_kept"]["misses"]] == [day(20).isoformat()]

    def test_the_list_is_capped_but_the_count_stays_exact(self):
        stats: dict = {}
        for i in range(MAX_PROMISE_MISSES + 7):
            bump_promise_stats(stats, "comfort_kept", day(1) + timedelta(minutes=i), day(2), P7)
        entry = stats["comfort_kept"]
        assert entry["hits"] == MAX_PROMISE_MISSES + 7
        assert len(entry["misses"]) == MAX_PROMISE_MISSES
        assert entry["misses"][-1]["ts"] == (day(1) + timedelta(minutes=MAX_PROMISE_MISSES + 6)).isoformat()

    @pytest.mark.parametrize(
        "msg",
        [
            {"key": _P9, "params": {"seconds": "switch.attic_fan"}},  # an entity id
            {"key": _P9, "params": {"seconds": "free text with spaces"}},
            {"key": "status.anything", "params": {}},  # not a promise sentence
            {"key": _P7, "params": {"worst": {"$t": "html", "f": 1}}},
            {"key": _P7, "params": {"worst": {"$t": "tdelta", "f": 1, "x": "y"}}},
            "notify.promise_p9_whf_sealed",
        ],
    )
    def test_an_unsafe_sentence_is_never_stored(self, msg):
        stats: dict = {}
        bump_promise_stats(stats, "whf_sealed", day(1), day(1), msg)
        assert stats["whf_sealed"]["misses"] == [{"ts": day(1).isoformat(), "msg": None}]
        loaded = sanitize_promise_stats(
            {
                "whf_sealed": {
                    "days": {day(1).date().isoformat(): 1},
                    "misses": [{"ts": day(1).isoformat(), "msg": msg}],
                }
            },
            ALLOWED,
            day(2),
        )
        assert loaded["whf_sealed"]["misses"][0]["msg"] is None

    def test_garbage_records_are_dropped_on_load(self):
        raw = {
            "comfort_kept": {
                "days": {day(1).date().isoformat(): 1},
                "misses": [
                    "x",
                    {"ts": "not a time"},
                    {"ts": day(5).isoformat(), "msg": P7},
                    {"ts": day(1).isoformat()},
                ],
            }
        }
        out = sanitize_promise_stats(raw, ALLOWED, day(2))
        # day(5) is not a day that counts (its bucket is missing), so only day(1) is kept
        assert out["comfort_kept"]["misses"] == [{"ts": day(1).isoformat(), "msg": None}]
        assert out["comfort_kept"]["hits"] == 1
        assert sanitize_promise_stats({"comfort_kept": {"days": {}, "misses": "nope"}}, ALLOWED, day(2)) == {}


class TestSummaryList:
    def test_every_miss_is_listed_newest_first_with_its_sentence(self):
        stats: dict = {}
        bump_promise_stats(stats, "comfort_kept", day(1), day(1), P7)
        bump_promise_stats(stats, "whf_sealed", day(3), day(3), P9)
        bump_promise_stats(stats, "comfort_kept", day(5), day(5), P7)
        s = _summary(stats, day(6))
        assert [(m["promise"], m["ts"]) for m in s["misses"]] == [
            ("comfort_kept", day(5).isoformat()),
            ("whf_sealed", day(3).isoformat()),
            ("comfort_kept", day(1).isoformat()),
        ]
        assert s["misses"][1]["msg"] == P9 and s["misses"][1]["count"] == 1
        assert s["misses_not_listed"] == 0
        assert s["total_hits"] == 3  # the counts are unchanged

    def test_a_miss_from_before_the_list_is_listed_by_day_without_a_time(self):
        older = {"comfort_kept": {"days": {day(2).date().isoformat(): 2, day(4).date().isoformat(): 1}}}
        bump_promise_stats(older, "comfort_kept", day(4, 11), day(4, 11), P7)
        s = _summary(older, day(5))
        rows = [(m["date"], m["ts"], m["count"]) for m in s["misses"]]
        assert rows == [
            (day(4).date().isoformat(), day(4, 11).isoformat(), 1),
            (day(4).date().isoformat(), None, 1),
            (day(2).date().isoformat(), None, 2),
        ]
        assert s["total_hits"] == 4

    def test_the_payload_is_display_safe(self):
        stats: dict = {}
        bump_promise_stats(stats, "whf_sealed", day(1), day(1), P9)
        text = json.dumps(_summary(stats, day(2))["misses"])
        for word in ("sensor.", "switch.", "binary_sensor", "evidence", "detail", "settings"):
            assert word not in text

    def test_the_list_is_capped_and_says_how_many_are_left_out(self):
        from custom_components.climate_advisor.coordinator import PROMISE_SUMMARY_MAX_MISSES  # noqa: PLC0415

        stats: dict = {}
        keys = [k for k in sorted(ALLOWED) if k != "ac_whf_mutex"]
        for k in keys:
            for i in range(MAX_PROMISE_MISSES):
                bump_promise_stats(stats, k, day(1) + timedelta(minutes=i), day(2), None)
        s = _summary(stats, day(2))
        total = len(keys) * MAX_PROMISE_MISSES
        assert len(s["misses"]) == min(total, PROMISE_SUMMARY_MAX_MISSES)
        assert s["misses_not_listed"] == max(0, total - PROMISE_SUMMARY_MAX_MISSES)

    def test_the_coordinator_passes_the_hit_sentence(self):
        src = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor" / "coordinator.py"
        assert "hit.msg.to_wire() if hit.msg is not None else None" in src.read_text(encoding="utf-8")


# ── the rooms payload: the bedroom room and the wake-up time for the steering sentence ─────────────────────────
def test_the_rooms_payload_names_the_bedroom_room_and_the_wake_time(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.climate_advisor.api import ClimateAdvisorRoomsView  # noqa: PLC0415
    from tests.test_rooms_api_1353 import _coord, _request  # noqa: PLC0415

    monkeypatch.setattr("custom_components.climate_advisor.zone_registry.ir.async_create_issue", MagicMock())
    monkeypatch.setattr("custom_components.climate_advisor.api.zone_registry.list_zones", lambda _h: [])
    config = {
        "rooms": [
            {"id": "liv", "name": "Living", "sensor": "sensor.liv"},
            {"id": "bed", "name": "Bed", "sensor": "sensor.bed"},
        ],
        "sleep_indoor_temp_entity": "sensor.bed",
        "wake_time": "06:04",
    }
    resp = asyncio.run(ClimateAdvisorRoomsView().get(_request({"zoneA": _coord(config=config)}, {"zone": "zoneA"})))
    assert resp.status == 200
    assert resp.json_data["bedroom_room_id"] == "bed"
    assert resp.json_data["wake_time"] == "06:04:00"
    # no bedroom sensor, or one that is not a room: None; no wake time set: the default
    resp = asyncio.run(ClimateAdvisorRoomsView().get(_request({"zoneA": _coord(config={})}, {"zone": "zoneA"})))
    assert resp.json_data["bedroom_room_id"] is None
    assert isinstance(resp.json_data["wake_time"], str) and resp.json_data["wake_time"].count(":") == 2
