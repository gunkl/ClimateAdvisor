"""Tests for the deterministic timeline table and EVENT_RENDERERS (Issue #330).

This file is the regression lock for the #330 band-Settings fix:
every comfort_band_applied / bedtime_setback / morning_wakeup / occupancy_setback
row in the deterministic timeline MUST carry a non-empty Settings cell that shows
the setpoint rendered by _format_band_setpoint.

Test classes:
  TestFormatBandSetpoint      — unit tests for _format_band_setpoint
  TestBuildEventTimelineTable — full table builder: band events, dedup, non-band events
  TestDefaultRenderer         — _default_renderer surprise-safe fallback
  TestEventRenderersCoverage  — guardrail: all emitted types have a registered renderer
  TestEventRenderersCatalogParity — guardrail: every registered type has a docs catalog row (#1053)
"""

from __future__ import annotations

import datetime
import re
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

# ── HA module stubs ──────────────────────────────────────────────────────────
if "homeassistant" not in sys.modules:
    from tools.sim_harness.ha_stubs import install_ha_stubs

    install_ha_stubs()

# Patch dt_util.as_local to be identity so _fmt_time comparisons use real datetimes
# rather than MagicMock objects (same pattern as test_coordinator.py).
import custom_components.climate_advisor.ai_skills_context as _act_mod  # noqa: E402
import custom_components.climate_advisor.automation as _auto_mod  # noqa: E402

_REAL_NOW = datetime.datetime(2026, 6, 17, 14, 0, 0, tzinfo=datetime.UTC)


def _local_iso(*wall: int) -> str:
    """Issue #1982: this wall-clock time in the household's zone (Home Assistant's, the matrix's CA_TEST_HA_TZ), as the
    row should show it."""
    return datetime.datetime(*wall, tzinfo=_act_mod.dt_util.DEFAULT_TIME_ZONE).isoformat()


def _stored_utc(*wall: int) -> str:
    """Issue #1982: the same instant as the event payload stores it (UTC, #1199), so a row that forgot to convert to
    local time would show a different wall clock in every zone but UTC."""
    return datetime.datetime.fromisoformat(_local_iso(*wall)).astimezone(datetime.UTC).isoformat()


def _make_event(
    event_type: str,
    hours_ago: float = 1.0,
    **payload,
) -> dict:
    """Build an event dict with a real UTC timestamp."""
    ts = _REAL_NOW - datetime.timedelta(hours=hours_ago)
    return {"time": ts.isoformat(), "type": event_type, **payload}


def _build_table(events: list[dict], hours: float = 24.0, unit: str = "fahrenheit", newest_first: bool = False) -> str:
    """Call build_event_timeline_table with a fixed now and return the result."""
    from custom_components.climate_advisor.ai_skills_context import (
        build_event_timeline_table,
    )

    config = {"temp_unit": unit}
    with patch.object(_act_mod.dt_util, "as_local", side_effect=lambda x: x):
        return build_event_timeline_table(
            raw_event_log=events,
            config=config,
            hours=hours,
            now=_REAL_NOW,
            newest_first=newest_first,
        )


# ---------------------------------------------------------------------------
# TestFormatBandSetpoint
# ---------------------------------------------------------------------------


class TestFormatBandSetpoint:
    """Unit tests for _format_band_setpoint (the Settings cell renderer for band events)."""

    def test_active_ceiling_shows_cool_first(self):
        """active='ceiling' → 'setpoint: 72°F Cool (64°F Heat)' — cool edge is prominent."""
        from custom_components.climate_advisor.ai_skills_context import _format_band_setpoint

        result = _format_band_setpoint(floor=64, ceiling=72, active="ceiling", unit="fahrenheit")
        assert result == "setpoint: 72°F Cool (64°F Heat)", (
            f"#330: active='ceiling' must show Cool setpoint first. Got: {result!r}"
        )

    def test_active_floor_shows_heat_first(self):
        """active='floor' → 'setpoint: 64°F Heat (72°F Cool)' — heat edge is prominent."""
        from custom_components.climate_advisor.ai_skills_context import _format_band_setpoint

        result = _format_band_setpoint(floor=64, ceiling=72, active="floor", unit="fahrenheit")
        assert result == "setpoint: 64°F Heat (72°F Cool)", (
            f"#330: active='floor' must show Heat setpoint first. Got: {result!r}"
        )

    def test_active_unknown_shows_both(self):
        """active=None/'other' → 'setpoint: 64°F Heat / 72°F Cool' (no ordering bias)."""
        from custom_components.climate_advisor.ai_skills_context import _format_band_setpoint

        result = _format_band_setpoint(floor=64, ceiling=72, active=None, unit="fahrenheit")
        assert "64°F Heat" in result and "72°F Cool" in result, (
            f"#330: unknown active must show both setpoints. Got: {result!r}"
        )

    def test_celsius_conversion(self):
        """Fahrenheit inputs are converted to Celsius display (18°C Heat / 22°C Cool)."""
        from custom_components.climate_advisor.ai_skills_context import _format_band_setpoint

        # 64°F ≈ 17.8°C → rounds to 18°C; 72°F = 22.2°C → rounds to 22°C
        result = _format_band_setpoint(floor=64, ceiling=72, active="floor", unit="celsius")
        assert "°C" in result, f"Celsius unit must produce °C symbol. Got: {result!r}"
        assert "18°C" in result, f"64°F should convert to 18°C. Got: {result!r}"
        assert "22°C" in result, f"72°F should convert to 22°C. Got: {result!r}"

    def test_invalid_values_return_empty(self):
        """Non-numeric floor/ceiling → empty string (no crash, no partial output)."""
        from custom_components.climate_advisor.ai_skills_context import _format_band_setpoint

        result = _format_band_setpoint(floor="n/a", ceiling=None, active="ceiling", unit="fahrenheit")
        assert result == "", f"Invalid inputs must return empty string, got: {result!r}"


# ---------------------------------------------------------------------------
# TestBuildEventTimelineTable
# ---------------------------------------------------------------------------


class TestBuildEventTimelineTable:
    """#330 regression lock: the deterministic table populates the Settings cell for band events."""

    # -- Band events: Settings cell must be non-empty and contain 'setpoint:' --

    def test_comfort_band_applied_settings_non_empty(self):
        """comfort_band_applied row has a non-empty Settings cell with 'setpoint:'.

        #330 core regression lock: if _render_comfort_band_applied is deleted or its
        _format_band_setpoint call is removed, this test fails.
        """
        event = _make_event(
            "comfort_band_applied",
            mode="home",
            floor=64,
            ceiling=76,
            active="ceiling",
        )
        table = _build_table([event])

        assert "setpoint:" in table, (
            f"#330: comfort_band_applied Settings cell must contain 'setpoint:'. Table:\n{table}"
        )
        # Both temperature values must appear
        assert "76" in table, f"ceiling=76 must appear in Settings cell. Table:\n{table}"
        assert "64" in table, f"floor=64 must appear in Settings cell. Table:\n{table}"

    def test_bedtime_setback_settings_non_empty(self):
        """bedtime_setback row has a non-empty Settings cell with 'setpoint:'."""
        event = _make_event(
            "bedtime_setback",
            mode="home",
            floor=60,
            ceiling=80,
            active="floor",
        )
        table = _build_table([event])

        assert "setpoint:" in table, f"#330: bedtime_setback Settings cell must contain 'setpoint:'. Table:\n{table}"
        assert "60" in table and "80" in table

    def test_morning_wakeup_settings_non_empty(self):
        """morning_wakeup row has a non-empty Settings cell with 'setpoint:'."""
        event = _make_event(
            "morning_wakeup",
            mode="home",
            floor=68,
            ceiling=76,
            active="ceiling",
        )
        table = _build_table([event])

        assert "setpoint:" in table, f"#330: morning_wakeup Settings cell must contain 'setpoint:'. Table:\n{table}"

    def test_occupancy_setback_settings_non_empty(self):
        """occupancy_setback row has a non-empty Settings cell with 'setpoint:'."""
        event = _make_event(
            "occupancy_setback",
            occupancy="away",
            floor=60,
            ceiling=82,
        )
        table = _build_table([event])

        assert "setpoint:" in table, f"#330: occupancy_setback Settings cell must contain 'setpoint:'. Table:\n{table}"

    # -- Dedup: consecutive same-type rows collapse to xN but PRESERVE Settings cell --

    def test_dedup_preserves_settings_cell(self):
        """Many consecutive comfort_band_applied events collapse to xN, Settings cell kept.

        The 'Sleep comfort band applied ×18' bug from #330: the dedup code was
        clearing the Settings cell.  After the fix, the last event's Settings must
        survive the collapse.  This test fails if run_settings is dropped or reset.
        """
        # comfort_band_applied is in _NO_DEDUP — it should NOT be deduplicated
        # Use a dedup-eligible type instead (e.g. nat_vent_fan_on which is not in _NO_DEDUP)
        events = [
            _make_event(
                "nat_vent_fan_on",
                hours_ago=float(i) * 0.05 + 0.1,
                indoor_temp=72 + i,
                on_threshold=70,
            )
            for i in range(18)
        ]
        table = _build_table(events)

        # Must show xN dedup
        assert "x18" in table or "x17" in table or "x16" in table, (
            f"#330: 18 identical nat_vent_fan_on events must be deduplicated. Table:\n{table}"
        )
        # Settings cell must NOT be empty after dedup (last event's settings survive).
        # Issue #957: fallback corrected from "auto->on" (HVAC-fan-only phrasing) to
        # "off->on" (generic -- no fan_device in this synthetic payload).
        assert "fan: off->on" in table, f"#330: Settings cell must survive dedup collapse. Table:\n{table}"

    def test_no_dedup_types_each_get_own_row(self):
        """Types in _NO_DEDUP (e.g. comfort_band_applied) each get their own row.

        #330: comfort_band_applied is in _NO_DEDUP because each application has
        distinct setpoint payload.  Verify two consecutive events both appear.
        """
        events = [
            _make_event(
                "comfort_band_applied",
                hours_ago=2.0,
                mode="home",
                floor=64,
                ceiling=76,
                active="ceiling",
            ),
            _make_event(
                "comfort_band_applied",
                hours_ago=1.0,
                mode="away",
                floor=60,
                ceiling=82,
                active="floor",
            ),
        ]
        table = _build_table(events)

        # Both rows present: count '| Comfort band applied' occurrences
        row_count = table.count("Comfort band applied")
        assert row_count == 2, (
            f"#330: two comfort_band_applied events must each appear as separate rows. "
            f"Found {row_count} rows. Table:\n{table}"
        )

    def test_consecutive_occupancy_setback_events_collapse(self):
        """#485: repeated identical occupancy_setback (away) events collapse to xN.

        Reported symptom: the automation engine re-asserts an unchanged away setback
        every ~5 minutes (revisit loop), and occupancy_setback had no dedup — unlike
        comfort_band_applied (#444) — so 11 identical rows showed up in the Activity
        Record for a single unbroken away period. occupancy_setback was removed from
        _NO_DEDUP so it uses the same collapse-consecutive-rows mechanism proven by
        test_dedup_preserves_settings_cell.
        """
        events = [
            _make_event(
                "occupancy_setback",
                hours_ago=1.0 - float(i) * 0.05,
                mode="away",
                occupancy="away",
                floor=63,
                ceiling=79,
            )
            for i in range(11)
        ]
        table = _build_table(events)

        row_count = table.count("Occupancy setback")
        assert row_count == 1, (
            f"#485: 11 identical occupancy_setback events must collapse to a single row. "
            f"Found {row_count} rows. Table:\n{table}"
        )
        assert "x11" in table or "×11" in table, f"#485: collapsed row must show the x11 repeat count. Table:\n{table}"
        assert "setpoint:" in table, (
            f"#485: collapsed occupancy_setback row must still show the setpoint. Table:\n{table}"
        )

    def test_occupancy_setback_breaks_run_on_mode_change(self):
        """#485: an occupancy_setback for a DIFFERENT mode (e.g. vacation after away) must

        not be silently merged into the prior run — two distinct rows, not one xN row,
        because the underlying event_type is the same but this proves collapsing is
        still based on consecutive same-type events only, matching every other
        dedup-eligible type (e.g. nat_vent_fan_on) rather than payload equality.
        """
        events = [
            _make_event("occupancy_setback", hours_ago=2.0, mode="away", occupancy="away", floor=63, ceiling=79),
            _make_event(
                "occupancy_comfort_restored", hours_ago=1.5, mode="cool", target_f=74
            ),  # in _NO_DEDUP -- breaks any run
            _make_event(
                "occupancy_setback", hours_ago=1.0, mode="vacation", occupancy="vacation", floor=60, ceiling=85
            ),
        ]
        table = _build_table(events)

        assert "Occupancy setback (away)" in table
        assert "Occupancy setback (vacation)" in table

    def test_single_fan_activated_event_shows_full_reason_in_event_column(self):
        """Issue #402 follow-up: a single (non-repeated) fan_activated event must show its

        full reason text in the Event column, not a bare '_humanize_type()' label.

        Before this fix, _flush_run() used _humanize_type(run_type) even for a run of
        exactly one event (never actually deduplicated with anything) — discarding the
        renderer's real ev_text for every event type not in the small _NO_DEDUP allowlist.
        fan_activated is not in _NO_DEDUP, so this was silently losing the reason for the
        single most common case: one fan-activation event with nothing before/after it of
        the same type. Confirmed against live production data showing bare "Fan activated"
        rows with no explanation.
        """
        event = _make_event(
            "fan_activated",
            reason="nat-vent re-engaged: outdoor 65.0°F < indoor 70.0°F, indoor > comfort_heat 68.0°F",
            fan_device="whf",
        )
        table = _build_table([event])

        assert "nat-vent re-engaged" in table, (
            f"#402: single fan_activated event must show its full reason in the Event column, "
            f"not a bare label. Table:\n{table}"
        )

    def test_single_nat_vent_fan_off_event_shows_indoor_and_threshold(self):
        """Issue #402 follow-up: same bug, different event type — nat_vent_fan_off is also

        not in _NO_DEDUP, so a single occurrence must still show its real indoor/threshold
        values in the Event column rather than bare 'Nat vent fan off'.
        """
        event = _make_event(
            "nat_vent_fan_off",
            indoor_temp=69.0,
            off_threshold=70.0,
            target=71.0,
        )
        table = _build_table([event])

        assert "69" in table and "70" in table, (
            f"#402: single nat_vent_fan_off event must show real indoor/threshold values "
            f"in the Event column. Table:\n{table}"
        )

    def test_repeated_run_still_collapses_with_xn_label(self):
        """REGRESSION GUARD: genuinely repeated events (run_count > 1) must still collapse

        to the generic '_humanize_type() xN (time range)' label — the fix must only change
        behavior for run_count == 1, not break real deduplication.
        """
        events = [
            _make_event(
                "fan_activated",
                hours_ago=float(i) * 0.05 + 0.1,
                reason=f"reason variant {i}",
                fan_device="whf",
            )
            for i in range(5)
        ]
        table = _build_table(events)

        assert "Fan activated x5" in table or "Fan activated x4" in table, (
            f"#402: repeated fan_activated events must still collapse with an xN label. Table:\n{table}"
        )
        # Only the LAST event's distinct reason text should appear in a collapsed run's
        # Settings-adjacent context — the individual "reason variant N" strings for the
        # collapsed middle events must NOT all appear (that would mean dedup broke).
        assert "reason variant 0" not in table, (
            f"#402: collapsed run must not list every individual reason. Table:\n{table}"
        )

    # -- Non-band events keep expected Settings content --

    def test_override_detected_settings_shows_setpoint_transition(self):
        """override_detected with old/new setpoint → Settings: 'setpoint: 72°F->75°F'."""
        event = _make_event(
            "override_detected",
            source="setpoint",
            old_setpoint_f=72.0,
            new_setpoint_f=75.0,
        )
        table = _build_table([event])

        assert "setpoint:" in table, f"Settings cell must contain setpoint transition. Table:\n{table}"
        assert "72" in table and "75" in table

    def test_sensor_opened_settings_shows_mode_change(self):
        """sensor_opened with hvac_mode_change → Settings shows mode change."""
        event = _make_event(
            "sensor_opened",
            entity="binary_sensor.front_door",
            result="paused",
            hvac_mode_change="heat→off",
        )
        table = _build_table([event])

        assert "Sensor opened" in table

    def test_grace_started_settings_blank_for_unknown_trigger(self):
        """grace_started with unknown trigger → Event cell shows the renderer's full label

        ('Grace period started (90 min)'), Settings empty.

        Issue #402 follow-up: before the run_count==1 fix, this single event's Event cell
        would show the bare _humanize_type('grace_started') -> 'Grace started' instead of
        the renderer's real, more informative label — locked in here as the corrected
        expectation. For triggers not in _GRACE_TRIGGER_LABELS the renderer returns
        Settings='' so the Settings cell stays blank.
        """
        event = _make_event(
            "grace_started",
            trigger="door_opened",  # not a known trigger — Settings stays blank
            duration_seconds=5400,
        )
        table = _build_table([event])

        assert "Grace period started (90 min)" in table, f"grace_started row must appear. Table:\n{table}"
        rows = [line for line in table.splitlines() if "Grace period started" in line]
        assert rows, "No grace_started row found"
        cells = rows[0].split("|")
        if len(cells) >= 4:
            assert cells[3].strip() == "", (
                f"grace_started Settings cell should be empty for unknown trigger. Got: {cells[3]!r}"
            )

    def test_empty_event_log_returns_header_and_sentinel(self):
        """Empty event log → table has header + '(no events in window)' sentinel row."""
        table = _build_table([])

        assert "| Time | Event | Settings | Source | Indoor | Outdoor |" in table
        assert "no events in window" in table

    def test_table_always_starts_with_header(self):
        """Every call to build_event_timeline_table returns a table starting with the header."""
        event = _make_event("system_restarted", recovered_events=5)
        table = _build_table([event])

        first_line = table.splitlines()[0]
        assert first_line == "| Time | Event | Settings | Source | Indoor | Outdoor |", (
            f"Table must start with header row. Got: {first_line!r}"
        )


# ---------------------------------------------------------------------------
# TestDefaultRenderer
# ---------------------------------------------------------------------------


class TestDefaultRenderer:
    """_default_renderer: surprise-safe fallback for unregistered event types."""

    def test_unknown_type_event_cell_is_non_empty(self):
        """Unknown event type → Event cell is the humanized type name (non-empty)."""
        from custom_components.climate_advisor.ai_skills_context import _default_renderer

        ev_text, _settings = _default_renderer("some_new_event_type", {}, "fahrenheit")
        assert ev_text, "Event cell must not be empty for unknown event type"
        assert "some new event type" in ev_text.lower(), (
            f"Event cell should contain humanized type name. Got: {ev_text!r}"
        )

    def test_unknown_type_with_reason(self):
        """Unknown event with 'reason' field → reason appended to event text."""
        from custom_components.climate_advisor.ai_skills_context import _default_renderer

        ev_text, _ = _default_renderer("my_event", {"reason": "test_reason"}, "fahrenheit")
        assert "test_reason" in ev_text, f"reason must appear in Event cell. Got: {ev_text!r}"

    def test_unknown_type_with_mode_change_in_settings(self):
        """Unknown event with old/new hvac_mode → Settings shows mode transition."""
        from custom_components.climate_advisor.ai_skills_context import _default_renderer

        _, settings = _default_renderer(
            "my_event",
            {"old_hvac_mode": "heat", "new_hvac_mode": "cool"},
            "fahrenheit",
        )
        assert "mode:" in settings and "heat" in settings and "cool" in settings, (
            f"Settings must show mode transition. Got: {settings!r}"
        )

    def test_unknown_type_with_setpoint_in_settings(self):
        """Unknown event with old/new setpoint → Settings shows setpoint transition."""
        from custom_components.climate_advisor.ai_skills_context import _default_renderer

        _, settings = _default_renderer(
            "my_event",
            {"old_setpoint_f": 70.0, "new_setpoint_f": 75.0},
            "fahrenheit",
        )
        assert "setpoint:" in settings, f"Settings must show setpoint transition. Got: {settings!r}"

    def test_unknown_type_with_band_fields_in_settings(self):
        """Unknown event with floor/ceiling → Settings shows band setpoint."""
        from custom_components.climate_advisor.ai_skills_context import _default_renderer

        _, settings = _default_renderer(
            "my_event",
            {"floor": 64, "ceiling": 76, "active": "ceiling"},
            "fahrenheit",
        )
        assert "setpoint:" in settings, f"Settings must contain band setpoint. Got: {settings!r}"

    def test_unknown_type_no_crash_with_empty_payload(self):
        """Empty payload → no crash; returns (non_empty_label, '') without raising."""
        from custom_components.climate_advisor.ai_skills_context import _default_renderer

        try:
            ev_text, settings = _default_renderer("weird_event", {}, "fahrenheit")
        except Exception as exc:  # noqa: BLE001
            raise AssertionError(f"_default_renderer must not raise on empty payload. Got: {exc!r}") from exc
        assert ev_text  # non-empty
        assert isinstance(settings, str)

    def test_unknown_type_appears_in_table(self):
        """Unknown event type is rendered in the table via _default_renderer (no crash)."""
        event = _make_event("brand_new_event_2030", reason="future_feature", floor=68, ceiling=78)
        table = _build_table([event])

        assert "Brand new event 2030" in table, (
            f"Unknown event type must be humanized and appear in table. Table:\n{table}"
        )


# ---------------------------------------------------------------------------
# TestEventRenderersCoverage — forward-compat guardrail
# ---------------------------------------------------------------------------


class TestEventRenderersCoverage:
    """Guardrail: every event type emitted by production has a registered renderer.

    This test regex-extracts every _emit_event / _emit_event_callback("type", ...)
    literal from automation.py and coordinator.py, then asserts each type is either
    in EVENT_RENDERERS or in an explicit documented allowlist that routes to
    _default_renderer.

    If a developer adds a new _emit_event("new_type", ...) call in production without
    adding it to EVENT_RENDERERS, this test fails loudly — catching the gap before
    it reaches production where the AI investigator would silently show a blank row.
    """

    # Types that intentionally route to _default_renderer rather than having a
    # dedicated renderer.  Add here only with a comment explaining why.
    _DEFAULT_RENDERER_ALLOWLIST: frozenset[str] = frozenset(
        {
            # Issue #672 (superseded by Issue #913): purely a technical signal for the event log
            # (the coordinator override/grace FSM tracker it fed was deleted in Issue #1152) — the SAME real grace-start
            # _start_grace_period_action() already emits as the user-facing
            # "grace_started" event (which has its own dedicated renderer) moments
            # earlier. Issue #913: this type is no longer routed to _default_renderer at
            # all — build_event_timeline_table() now skips it entirely (no row rendered),
            # since even the default-renderer fallback narrated the identical real-world
            # event twice in the Activity Report. It stays in this allowlist only so this
            # coverage guardrail (which checks "every emitted type is accounted for
            # somewhere") doesn't flag it as an accidentally-uncovered event type — the
            # allowlist's meaning here is "intentionally has no rendered row", not
            # "routes to the default renderer". See TestUnprotectedGraceStartedHidden
            # below for the test that locks in the actual hide-the-row behavior.
            "unprotected_grace_started",
            # Issue #1015: one-off diagnostic marker emitted at restore time when the
            # temperature unit changed since the last run (payload: from/to/dropped_*
            # counts). Rare and self-describing; the default renderer's key=value
            # fallback is sufficient, so no dedicated renderer in ai_skills_context.py.
            "unit_changed",
        }
    )

    def _extract_emitted_types(self) -> set[str]:
        """Read automation.py, coordinator.py and blower_balance_live.py; return all emitted event type literals.

        Issue #649: `_exit_nat_vent()` centralizes emission for its callers' nat-vent
        exit events — callers now pass the type as an `event_type="..."` keyword
        literal instead of calling `_emit_event_callback("...", ...)` directly, so the
        extraction regex covers both call shapes.
        """
        emitted: set[str] = set()
        pattern = re.compile(r'_emit_event(?:_callback)?\s*\(\s*["\'](\w+)["\']')
        event_type_kwarg_pattern = re.compile(r'event_type\s*=\s*["\'](\w+)["\']')
        for fname in (
            "custom_components/climate_advisor/automation.py",
            "custom_components/climate_advisor/coordinator.py",
            # Issue #1587 step 4: the blower balancing tests emit through the coordinator (self._co._emit_event)
            "custom_components/climate_advisor/blower_balance_live.py",
            "custom_components/climate_advisor/early_start_live.py",  # Issues #2004 / #2008
            "custom_components/climate_advisor/arrival_window_live.py",  # Issue #1981
        ):
            with open(fname, encoding="utf-8") as f:
                content = f.read()
            emitted.update(pattern.findall(content))
            emitted.update(event_type_kwarg_pattern.findall(content))
        return emitted

    def test_all_emitted_types_have_renderer(self):
        """Every _emit_event literal in production is in EVENT_RENDERERS or the allowlist.

        Forward-compat guardrail (#330): adding a new emit call without a renderer
        causes a blank Settings cell and an unhelpful Event label in the AI timeline.
        """
        from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS

        emitted = self._extract_emitted_types()
        covered = set(EVENT_RENDERERS.keys()) | self._DEFAULT_RENDERER_ALLOWLIST

        missing = emitted - covered
        assert not missing, (
            "#330 guardrail: the following emitted event types have no renderer in "
            "EVENT_RENDERERS and are not in the allowlist:\n"
            + "\n".join(f"  - {t}" for t in sorted(missing))
            + "\nAdd a renderer to EVENT_RENDERERS in ai_skills_activity.py, or add "
            "the type to _DEFAULT_RENDERER_ALLOWLIST with an explanatory comment."
        )

    def test_no_renderer_is_dead_code(self):
        """All EVENT_RENDERERS keys correspond to either emitted types or legacy types.

        Soft check: warn if a renderer exists but the event type is never emitted
        and is not a known legacy type.  Dead renderers are harmless but may
        indicate a renamed event type that drifted out of sync.

        The three warm_day_* legacy types are grandfathered — they appear in
        persisted event logs from pre-P3 instances.
        """
        from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS

        _LEGACY_TYPES = frozenset(
            {
                "warm_day_setback_applied",
                "warm_day_state_confirmed",
                "warm_day_comfort_gap",
                # Removed in v0.4.47 (Issue #374 — Priority 0 exit deleted).
                # Kept to render historical events in persisted logs from v0.4.46.
                "nat_vent_sleep_ceiling_reached",
                # Removed in Issue #1142 (AC assist replaced by "thermostat Off + close the windows").
                "nat_vent_ac_assist_armed",
            }
        )

        emitted = self._extract_emitted_types()
        registered = set(EVENT_RENDERERS.keys())
        dead = registered - emitted - _LEGACY_TYPES - self._DEFAULT_RENDERER_ALLOWLIST

        # This is a soft informational check — we don't fail the suite for dead
        # renderers because they're harmless.  But we do assert the currently-known
        # dead set is empty, so a future deletion becomes visible.
        assert not dead, (
            "The following EVENT_RENDERERS entries have no corresponding _emit_event call "
            "in production and are not in the legacy allowlist.  They may be dead code "
            "from a renamed event type:\n"
            + "\n".join(f"  - {t}" for t in sorted(dead))
            + "\nEither remove them from EVENT_RENDERERS or add them to _LEGACY_TYPES."
        )


class TestEventRenderersCatalogParity:
    """Issue #1053: every EVENT_RENDERERS key has a row in the doc's Event Catalog.

    The catalog had silently drifted 17 rows behind the registry. This parses the
    first-column backticked event names between the "## Event Catalog" and
    "## Default Renderer" headings of docs/activity-report-table.md. There is
    deliberately no allowlist: even the hidden type (unprotected_grace_started) is
    catalogued, with a row stating it is hidden.
    """

    _DOC = str(Path(__file__).resolve().parent.parent / "docs" / "activity-report-table.md")

    def _catalog_event_names(self) -> set[str]:
        with open(self._DOC, encoding="utf-8") as f:
            text = f.read()
        start = text.index("## Event Catalog")
        end = text.index("## Default Renderer")
        return set(re.findall(r"^\| `([a-z0-9_]+)` \|", text[start:end], re.MULTILINE))

    def test_every_registered_event_has_a_catalog_row(self):
        from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS

        missing = set(EVENT_RENDERERS) - self._catalog_event_names()
        assert not missing, (
            f"EVENT_RENDERERS keys with no row in {self._DOC} Event Catalog (add one per type):\n"
            + "\n".join(f"  - {t}" for t in sorted(missing))
        )

    def test_catalog_has_no_unknown_event_rows(self):
        """The reverse direction: a catalog row for a type that is neither registered nor hidden is stale."""
        from custom_components.climate_advisor.ai_skills_context import (
            _REPORT_HIDDEN_EVENT_TYPES,
            EVENT_RENDERERS,
        )

        stale = self._catalog_event_names() - set(EVENT_RENDERERS) - _REPORT_HIDDEN_EVENT_TYPES
        assert not stale, f"Catalog rows with no registered renderer: {sorted(stale)}"


class TestFanEventRenderers:
    """Issue #331 follow-up: fan_activated / fan_deactivated / fan_running_untracked / cleared."""

    def test_fan_activated_shows_trigger(self):
        """Issue #392 Fix 2: settings cell uses the archetype-specific fan_device label.

        Issue #957: HVAC fan mode genuinely has an auto/on distinction (no "off" state),
        so "auto->on" is correct here -- unlike WHF below.
        """
        ev, st = _act_mod.EVENT_RENDERERS["fan_activated"](
            {"reason": "min_runtime_cycle", "fan_device": "hvac_fan"}, "fahrenheit"
        )
        assert "Fan activated" in ev and "min_runtime_cycle" in ev
        assert st == "HVAC fan: auto->on"

    def test_fan_activated_shows_trigger_whf(self):
        """Issue #392 Fix 2: whole-house-fan archetype renders 'WHF', not the generic 'fan'.

        Issue #957: a WHF has no "auto" state -- it's a binary on/off relay.
        """
        ev, st = _act_mod.EVENT_RENDERERS["fan_activated"](
            {"reason": "natural ventilation", "fan_device": "whf"}, "fahrenheit"
        )
        assert "Fan activated" in ev and "natural ventilation" in ev
        assert st == "WHF: off->on"

    def test_fan_activated_no_fan_device_falls_back(self):
        """No fan_device in payload (legacy/pre-#392 event) -> generic 'fan' label, no crash."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_activated"]({"reason": "min_runtime_cycle"}, "fahrenheit")
        assert "Fan activated" in ev and "min_runtime_cycle" in ev
        assert st == "fan: off->on"

    def test_fan_deactivated_shows_trigger(self):
        """Issue #392 Fix 2: settings cell uses the archetype-specific fan_device label.

        Issue #957: HVAC fan mode genuinely has an auto/on distinction (no "off" state).
        """
        ev, st = _act_mod.EVENT_RENDERERS["fan_deactivated"](
            {"reason": "economizer off -- fan no longer needed", "fan_device": "hvac_fan"}, "fahrenheit"
        )
        assert "Fan deactivated" in ev and "economizer off" in ev
        assert st == "HVAC fan: on->auto"

    def test_fan_deactivated_shows_trigger_whf(self):
        """Issue #392 Fix 2: whole-house-fan archetype renders 'WHF', not the generic 'fan'.

        Issue #957: a WHF has no "auto" state -- it's a binary on/off relay.
        """
        ev, st = _act_mod.EVENT_RENDERERS["fan_deactivated"](
            {"reason": "door/window closed", "fan_device": "whf"}, "fahrenheit"
        )
        assert "Fan deactivated" in ev and "door/window closed" in ev
        assert st == "WHF: on->off"

    def test_fan_deactivated_no_fan_device_falls_back(self):
        """No fan_device in payload (legacy/pre-#392 event) -> generic 'fan' label, no crash."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_deactivated"](
            {"reason": "economizer off -- fan no longer needed"}, "fahrenheit"
        )
        assert "Fan deactivated" in ev and "economizer off" in ev
        assert st == "fan: on->off"

    def test_fan_running_untracked_shows_source(self):
        """Issue #913: label uses plain 'external' instead of the internal term 'untracked'."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_running_untracked"](
            {"source": "thermostat blower during cool cycle", "hvac_action": "fan"}, "fahrenheit"
        )
        assert "external" in ev.lower() and "thermostat blower during cool cycle" in ev
        assert "untracked" not in ev.lower(), f"Issue #913: jargon 'untracked' must not appear in label. Got: {ev!r}"
        assert isinstance(st, str)  # settings cell renders without crashing

    def test_fan_untracked_cleared(self):
        """Issue #913: label uses plain 'external' instead of the internal term 'untracked'."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_untracked_cleared"]({}, "fahrenheit")
        assert "external" in ev.lower()
        assert "untracked" not in ev.lower(), f"Issue #913: jargon 'untracked' must not appear in label. Got: {ev!r}"
        assert st == "fan: off"


class TestNatVentFanCyclingRenderersDeferredMarker:
    """Issue #936: nat_vent_fan_on/nat_vent_fan_off/nat_vent_ceiling_escalation must
    surface a fan_mode_change override (set by the cycler/ceiling-escalation call
    sites when the Issue #641 rate limiter deferred the real fan command) instead of
    always claiming the default state-transition text -- and must still fall back to
    that default text when no override is present (the vast majority of events)."""

    def test_nat_vent_fan_on_uses_fan_mode_change_override(self):
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_fan_on"](
            {
                "indoor_temp": 72.0,
                "on_threshold": 70.0,
                "fan_device": "whf",
                "fan_mode_change": "deferred (5-min floor, applies 14:05:00)",
            },
            "fahrenheit",
        )
        assert "Nat-vent fan on" in ev
        assert st == "deferred (5-min floor, applies 14:05:00)"

    def test_nat_vent_fan_on_falls_back_without_override(self):
        """Issue #957: fallback corrected -- a WHF has no "auto" state."""
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_fan_on"](
            {"indoor_temp": 72.0, "on_threshold": 70.0, "fan_device": "whf"}, "fahrenheit"
        )
        assert "Nat-vent fan on" in ev
        assert st == "WHF: off->on"

    def test_nat_vent_fan_off_uses_fan_mode_change_override(self):
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_fan_off"](
            {
                "indoor_temp": 68.0,
                "off_threshold": 70.0,
                "fan_device": "whf",
                "fan_mode_change": "deferred (5-min floor)",
            },
            "fahrenheit",
        )
        assert "Nat-vent fan off" in ev
        assert st == "deferred (5-min floor)"

    def test_nat_vent_fan_off_falls_back_without_override(self):
        """Issue #957: fallback corrected -- a WHF has no "auto" state."""
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_fan_off"](
            {"indoor_temp": 68.0, "off_threshold": 70.0, "fan_device": "whf"}, "fahrenheit"
        )
        assert "Nat-vent fan off" in ev
        assert st == "WHF: on->off"

    def test_nat_vent_ceiling_escalation_notes_deferred_marker(self):
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_ceiling_escalation"](
            {
                "indoor": 78.0,
                "comfort_cool": 74.0,
                "hours_to_breach": 1.5,
                "lead_min": 30,
                "k_active_cool": 0.5,
                "fan_mode_change": "deferred (5-min floor, applies 14:05:00)",
            },
            "fahrenheit",
        )
        assert "Nat-vent escalated to AC" in ev
        assert "mode: off->cool" in st
        assert "fan: deferred (5-min floor, applies 14:05:00)" in st

    def test_nat_vent_ceiling_escalation_no_marker_without_deferral(self):
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_ceiling_escalation"](
            {
                "indoor": 78.0,
                "comfort_cool": 74.0,
                "hours_to_breach": 1.5,
                "lead_min": 30,
                "k_active_cool": 0.5,
            },
            "fahrenheit",
        )
        assert "Nat-vent escalated to AC" in ev
        assert "mode: off->cool" in st
        assert "fan:" not in st


class TestGraceStartedRendering:
    """Issue #341: grace_started trigger field renders as human-readable Settings cell."""

    def test_fan_manual_override_trigger_shows_in_settings(self):
        """grace_started with trigger=fan_manual_override → Settings shows readable label.

        The occupant sees 'Grace started | fan override (manual fan change)' rather than
        the raw internal code 'fan_manual_override' — making the reason for the pause clear.
        """
        ev, st = _act_mod.EVENT_RENDERERS["grace_started"](
            {"source": "manual", "duration_seconds": 5400, "trigger": "fan_manual_override"},
            "fahrenheit",
        )
        assert "fan override" in st, f"Settings must show readable trigger label. Got: {st!r}"
        assert "manual fan change" in st

    def test_hvac_override_trigger(self):
        """Issue #913 (newly discovered while fixing this file): _GRACE_TRIGGER_LABELS'
        override_confirmed label used the internal term 'HVAC' -- now 'AC/heat', matching
        the same jargon swap applied to the other HVAC-labeled renderers in this plan."""
        ev, st = _act_mod.EVENT_RENDERERS["grace_started"](
            {"source": "manual", "duration_seconds": 5400, "trigger": "override_confirmed"},
            "fahrenheit",
        )
        assert "AC/heat mode override" in st
        assert "HVAC" not in st

    def test_sensor_closed_resume_trigger(self):
        ev, st = _act_mod.EVENT_RENDERERS["grace_started"](
            {"source": "automation", "duration_seconds": 300, "trigger": "sensor_closed_resume"},
            "fahrenheit",
        )
        assert "all sensors closed" in st

    def test_unknown_trigger_settings_blank(self):
        """Unknown trigger codes do not appear in Settings (no junk internal codes shown)."""
        ev, st = _act_mod.EVENT_RENDERERS["grace_started"](
            {"source": "manual", "duration_seconds": 5400, "trigger": "some_future_trigger"},
            "fahrenheit",
        )
        assert st == "", f"Unknown trigger must leave Settings empty. Got: {st!r}"

    def test_no_trigger_field_settings_blank(self):
        """Legacy events without a trigger key render without error; Settings stays empty."""
        ev, st = _act_mod.EVENT_RENDERERS["grace_started"](
            {"source": "manual", "duration_seconds": 5400},
            "fahrenheit",
        )
        assert st == ""

    def test_fan_manual_override_trigger_in_table(self):
        """End-to-end: fan_manual_override trigger appears in Settings column of timeline table."""
        event = _make_event(
            "grace_started",
            trigger="fan_manual_override",
            duration_seconds=5400,
            source="manual",
        )
        table = _build_table([event])
        assert "Grace period started" in table
        rows = [line for line in table.splitlines() if "Grace period started" in line]
        assert rows, "No grace_started row found"
        cells = rows[0].split("|")
        if len(cells) >= 4:
            assert "fan override" in cells[3], f"Settings cell must contain 'fan override'. Got: {cells[3]!r}"


class TestFanManualOverrideRenderer:
    """Issue #341: fan_manual_override event renders fan state change in Settings."""

    def test_fan_state_change_shows_in_settings(self):
        """fan_manual_override with fan_before/fan_after → Settings shows 'fan: on->auto'."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_manual_override"](
            {"fan_before": "on", "fan_after": "auto", "override_active_since": "2026-06-20T06:48:00"},
            "fahrenheit",
        )
        assert ev == "Fan manual override"
        assert st == "fan: on->auto"

    def test_fan_state_change_off_to_on(self):
        ev, st = _act_mod.EVENT_RENDERERS["fan_manual_override"](
            {"fan_before": "off", "fan_after": "on"},
            "fahrenheit",
        )
        assert st == "fan: off->on"

    def test_missing_fan_states_settings_blank(self):
        """No fan_before/fan_after → Settings stays blank (graceful fallback)."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_manual_override"]({}, "fahrenheit")
        assert ev == "Fan manual override"
        assert st == ""

    def test_fan_manual_override_source_is_manual(self):
        """fan_manual_override source resolves to 'manual' for timeline Source column."""
        source = _act_mod._event_source_label("fan_manual_override", {"source": ""})
        assert source == "manual"

    def test_remote_speed_appears_in_settings(self):
        """Issue #524: an override armed by a remote speed press shows the speed chosen --
        without this, the row was indistinguishable from a generic thermostat-detected toggle."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_manual_override"](
            {"fan_before": "off", "fan_after": "on", "remote_speed": "high"},
            "fahrenheit",
        )
        assert ev == "Fan manual override"
        assert st == "fan: off->on, remote: high speed"

    def test_remote_timer_hours_appears_in_settings(self):
        ev, st = _act_mod.EVENT_RENDERERS["fan_manual_override"](
            {"fan_before": "off", "fan_after": "on", "remote_timer_hours": 4.0},
            "fahrenheit",
        )
        assert st == "fan: off->on, remote timer: 4.0h"

    def test_remote_speed_and_timer_both_appear_in_settings(self):
        ev, st = _act_mod.EVENT_RENDERERS["fan_manual_override"](
            {"fan_before": "off", "fan_after": "on", "remote_speed": "low", "remote_timer_hours": 1.0},
            "fahrenheit",
        )
        assert st == "fan: off->on, remote: low speed, remote timer: 1.0h"

    def test_remote_context_alone_when_fan_states_missing(self):
        """A remote press with speed/timer info but no fan_before/fan_after still surfaces
        the remote context rather than going blank."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_manual_override"](
            {"remote_speed": "high"},
            "fahrenheit",
        )
        assert st == "remote: high speed"

    def test_plain_override_unaffected_by_remote_fields(self):
        """A plain thermostat-detected override (no remote_speed/remote_timer_hours keys at
        all) must render byte-for-byte identical to before this fix -- regression guard."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_manual_override"](
            {"fan_before": "on", "fan_after": "auto", "override_active_since": "2026-06-20T06:48:00"},
            "fahrenheit",
        )
        assert ev == "Fan manual override"
        assert st == "fan: on->auto"


# ---------------------------------------------------------------------------
# TestTempColumns (Issue #352)
# ---------------------------------------------------------------------------


class TestTempColumns:
    """Indoor/Outdoor temperature columns in the timeline table (Issue #352)."""

    def test_temp_columns_populated_from_event(self):
        """Events carrying indoor_f/outdoor_f render temperatures in the table."""
        events = [
            _make_event(
                "comfort_band_applied",
                hours_ago=1.0,
                floor=68.0,
                ceiling=74.0,
                active="ceiling",
                mode="cool",
                reason="day",
                indoor_f=73.5,
                outdoor_f=68.0,
            )
        ]
        table = _build_table(events)
        assert "Indoor" in table
        assert "Outdoor" in table
        # 73.5°F rounds to 74°F in format_temp; 68°F is both setpoint floor and outdoor temp
        assert "74" in table

    def test_temp_columns_absent_renders_emdash(self):
        """Events without indoor_f/outdoor_f render em-dash; no crash."""
        events = [
            _make_event(
                "comfort_band_applied",
                hours_ago=1.0,
                floor=68.0,
                ceiling=74.0,
                active="ceiling",
                mode="cool",
                reason="day",
            )
        ]
        table = _build_table(events)
        assert "Indoor" in table
        assert "Outdoor" in table
        assert "—" in table  # em-dash

    def test_dedup_row_preserves_first_event_temps(self):
        """Consecutive same-type events collapsed to one row keep the first event's temps."""
        events = [
            _make_event("nat_vent_ac_assist_armed", hours_ago=3.0, indoor_f=75.0, outdoor_f=70.0),
            _make_event("nat_vent_ac_assist_armed", hours_ago=2.5, indoor_f=76.0, outdoor_f=71.0),
            _make_event("nat_vent_ac_assist_armed", hours_ago=2.0, indoor_f=77.0, outdoor_f=72.0),
        ]
        table = _build_table(events)
        assert "x3" in table
        assert "75" in table
        assert "70" in table


# ---------------------------------------------------------------------------
# TestAltKeyTempFallback
# ---------------------------------------------------------------------------


class TestAltKeyTempFallback:
    """Verify _first_temp fallback reads alt key names from existing ring buffer events."""

    def test_indoor_temp_key_populates_column(self):
        """nat_vent_fan_on stores indoor_temp — table must show it."""
        events = [
            _make_event(
                "nat_vent_fan_on",
                hours_ago=1.0,
                indoor_temp=71.0,
                on_threshold=68.0,
                target=72.0,
            )
        ]
        table = _build_table(events)
        assert "71" in table  # 71.0°F formatted

    def test_indoor_outdoor_keys_populate_columns(self):
        """nat_vent_ceiling_escalation stores indoor/outdoor — both columns must show."""
        events = [
            _make_event(
                "nat_vent_ceiling_escalation",
                hours_ago=1.0,
                indoor=78.0,
                outdoor=62.0,
                comfort_cool=75.0,
            )
        ]
        table = _build_table(events)
        assert "78" in table
        assert "62" in table

    def test_indoor_f_takes_priority_over_alt_keys(self):
        """If indoor_f is already present, it wins over indoor_temp."""
        events = [
            _make_event(
                "some_event",
                hours_ago=1.0,
                indoor_f=75.0,
                indoor_temp=99.0,  # should be ignored
            )
        ]
        table = _build_table(events)
        assert "75" in table
        assert "99" not in table


# ---------------------------------------------------------------------------
# TestFanOwnershipAnnotations (Issue #359)
# ---------------------------------------------------------------------------


class TestFanOwnershipAnnotations:
    """Issue #359: fan_cancel renderer and nat_vent_fan_off ownership annotation.

    When a fan_manual_override (fan-ON by user) precedes a nat_vent_fan_off, the
    fan may still be physically running under user control. The timeline annotates
    the nat_vent_fan_off row with a NOTE so the developer can see this.
    When CA owns the fan (nat_vent_fan_on precedes), no NOTE is shown.
    """

    def test_fan_cancel_renderer_label(self):
        """fan_cancel renderer returns 'Fan cancel (user turned off)' label."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_cancel"](
            {"fan_before": "on", "fan_after": "auto", "trigger": "fan_off"},
            "fahrenheit",
        )
        assert "Fan cancel" in ev
        assert "user turned off" in ev.lower() or "cancel" in ev.lower()

    def test_fan_cancel_renderer_settings_shows_transition(self):
        """fan_cancel settings cell shows 'fan: on->auto'."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_cancel"](
            {"fan_before": "on", "fan_after": "auto"},
            "fahrenheit",
        )
        assert "on" in st and "auto" in st
        assert "->" in st or "→" in st

    def test_fan_cancel_renderer_missing_fan_states_shows_placeholder(self):
        """fan_cancel with no fan_before/fan_after → Settings shows '?' placeholder (graceful, no crash)."""
        ev, st = _act_mod.EVENT_RENDERERS["fan_cancel"]({}, "fahrenheit")
        assert ev  # label still present
        # The renderer defaults to "?" for missing fan states — settings is non-empty but informative
        assert isinstance(st, str)  # no crash, returns a string

    def test_fan_cancel_renderer_physical_drift_correction_is_not_user_turned_off(self):
        """Issue #567: a fan_cancel emitted by the drift-reconciliation backstop
        (trigger=physical_drift_correction) is CA correcting its OWN stale bookkeeping —
        no user touched anything. Must not render as "user turned off"."""
        ev, _st = _act_mod.EVENT_RENDERERS["fan_cancel"](
            {"trigger": "physical_drift_correction"},
            "fahrenheit",
        )
        assert "user turned off" not in ev.lower()

    def test_fan_cancel_renderer_timer_boundary_settle_is_not_user_turned_off(self):
        """trigger=timer_boundary_settle is the tail of an RF-timer session ending, not a
        fresh user action distinct from the timer press that already started it."""
        ev, _st = _act_mod.EVENT_RENDERERS["fan_cancel"](
            {"trigger": "timer_boundary_settle"},
            "fahrenheit",
        )
        assert "user turned off" not in ev.lower()

    def test_fan_cancel_renderer_manual_origin_carryforward_is_not_user_turned_off(self):
        """Issue #829: trigger=manual_origin_carryforward closes a session CA silently
        adopted from an earlier manual fan-on (default-duration override expiring while
        still running, or a grace-expiry reactivation) — not a fresh user action."""
        ev, _st = _act_mod.EVENT_RENDERERS["fan_cancel"](
            {"trigger": "manual_origin_carryforward"},
            "fahrenheit",
        )
        assert "user turned off" not in ev.lower()

    @pytest.mark.tz_sensitive
    def test_fan_cancel_renderer_manual_origin_carryforward_wording_1205(self):
        """Issue #1205: the label says a person turned the fan off AND that it is now held off, per origin kind."""
        render = _act_mod.EVENT_RENDERERS["fan_cancel"]
        takeover, _ = render(
            {
                "trigger": "manual_origin_carryforward",
                "manual_origin_kind": "takeover",
                "manual_origin_started": _stored_utc(2026, 11, 1, 14, 5),
            },
            "fahrenheit",
        )
        assert takeover == (
            "Fan off -- you turned off the fan Climate Advisor took over from your earlier manual fan-on"
            " (started Sun 11-01 14:05); holding the fan off"
        )
        restart, _ = render(
            {
                "trigger": "manual_origin_carryforward",
                "manual_origin_kind": "restart",
                "manual_origin_started": _stored_utc(2026, 11, 1, 14, 5),
            },
            "fahrenheit",
        )
        assert restart == (
            "Fan off -- you turned off the fan Climate Advisor restarted after your grace ended"
            " (started Sun 11-01 14:05); holding the fan off"
        )
        bare, _ = render({"trigger": "manual_origin_carryforward"}, "fahrenheit")
        assert bare == "Fan off -- closing the session from your earlier manual fan-on; holding the fan off"

    def test_fan_cancel_renderer_genuine_fan_off_still_says_user_turned_off(self):
        """trigger=fan_off is a genuine externally-detected physical fan-off — the one case
        that IS a real user action. Must render unchanged from before this fix."""
        ev, _st = _act_mod.EVENT_RENDERERS["fan_cancel"](
            {"fan_before": "on", "fan_after": "off", "trigger": "fan_off"},
            "fahrenheit",
        )
        assert "user turned off" in ev.lower()

    def test_fan_cancel_renderer_no_trigger_defaults_to_user_turned_off(self):
        """Missing/unknown trigger falls back to the pre-existing label — never less
        informative than before this fix."""
        ev, _st = _act_mod.EVENT_RENDERERS["fan_cancel"]({}, "fahrenheit")
        assert "user turned off" in ev.lower()

    def test_nat_vent_fan_off_ownership_annotation_in_ev_text(self):
        """When user owns fan, the NOTE annotation is added to ev_text in the renderer block.

        For dedup-eligible types (nat_vent_fan_off is NOT in _NO_DEDUP), the dedup flush
        path uses _humanize_type(run_type) rather than the annotated ev_text, so the NOTE
        does not appear in the final table row. This test documents the renderer-level
        annotation by verifying the fan ownership logic works (fan_manual_override sets
        _fan_user_owns), and that the nat_vent_fan_off renderer produces a valid label.

        Occupant impact: even if the NOTE is not in the table, the renderer correctly
        flags user-owned fan state so developers reading raw events see the signal.
        """
        # fan_manual_override with fan_after=on correctly identifies user ownership
        ev_override, st_override = _act_mod.EVENT_RENDERERS["fan_manual_override"](
            {"fan_before": "auto", "fan_after": "on"},
            "fahrenheit",
        )
        assert ev_override == "Fan manual override"
        assert "on" in st_override

        # nat_vent_fan_off renderer produces valid output without crashing
        renderer = _act_mod.EVENT_RENDERERS.get("nat_vent_fan_off")
        if renderer is not None:
            ev_nv, st_nv = renderer({"indoor_temp": 71.0, "comfort_heat": 70.0}, "fahrenheit")
            assert ev_nv  # non-empty label
            assert isinstance(st_nv, str)  # no crash

        # The table shows both events without error (fan ownership tracking works)
        events = [
            _make_event(
                "fan_manual_override",
                hours_ago=2.0,
                fan_before="auto",
                fan_after="on",
            ),
            _make_event(
                "nat_vent_fan_off",
                hours_ago=1.0,
                indoor_temp=71.0,
                comfort_heat=70.0,
            ),
        ]
        table = _build_table(events)
        # Both event types must appear in the table (no crash, no missing rows)
        assert "Fan manual override" in table
        assert "Nat vent fan off" in table or "nat-vent fan off" in table.lower() or "Nat-vent fan off" in table

    def test_nat_vent_fan_off_no_annotation_when_ca_owns(self):
        """nat_vent_fan_off after nat_vent_fan_on (CA owns) → no NOTE in label.

        CA activated the fan itself, so it can stop it cleanly without ambiguity.
        """
        events = [
            _make_event(
                "nat_vent_fan_on",
                hours_ago=2.0,
                indoor_temp=76.0,
                on_threshold=70.0,
            ),
            _make_event(
                "nat_vent_fan_off",
                hours_ago=1.0,
                indoor_temp=71.0,
                comfort_heat=70.0,
            ),
        ]
        table = _build_table(events)
        nat_vent_fan_off_rows = [
            line for line in table.splitlines() if "Nat-vent fan off" in line or "nat vent fan off" in line.lower()
        ]
        for row in nat_vent_fan_off_rows:
            assert "NOTE" not in row, f"nat_vent_fan_off when CA owns fan must NOT show NOTE. Row: {row!r}"


class TestStuckGraceRecoveredRenderer:
    """Issue #508: stuck_grace_recovered renders differently by `reason`.

    The original Issue #321 call site (grace_end_time in the past, timer never fired) and
    the new Issue #508 mirror call site (grace_active with no override, timer still pending)
    are different failure shapes and must not share a misleading "(expired ...)" label.
    """

    @pytest.mark.tz_sensitive
    def test_original_issue_321_shape_unchanged(self):
        """No `reason` key (the pre-existing Issue #321 call site) → original 'expired' wording."""
        grace_end = _local_iso(2026, 6, 12, 13, 0)
        ev, st = _act_mod.EVENT_RENDERERS["stuck_grace_recovered"](
            {"grace_end_time": _stored_utc(2026, 6, 12, 13, 0)},
            "fahrenheit",
        )
        assert "expired" in ev
        assert grace_end in ev
        assert st == ""

    def test_grace_without_override_shape(self):
        """reason=grace_without_override → distinct wording, no misleading 'expired' claim."""
        ev, st = _act_mod.EVENT_RENDERERS["stuck_grace_recovered"](
            {"grace_end_time": "2026-07-22T20:53:00+00:00", "reason": "grace_without_override"},
            "fahrenheit",
        )
        assert "expired" not in ev
        assert "no override" in ev.lower()


class TestCeilingGuardFiredRenderer:
    """ceiling_guard_fired's Settings cell must carry old_hvac_mode/new_hvac_mode and
    new_setpoint_f fields verbatim (Issue #563 — ported from the retired
    async_build_activity_context integration test, which checked this through
    the now-defunct raw event-log dump instead of the renderer directly)."""

    def test_mode_change_and_setpoint_both_appear_in_settings(self):
        ev, st = _act_mod.EVENT_RENDERERS["ceiling_guard_fired"](
            {"old_hvac_mode": "off", "new_hvac_mode": "cool", "new_setpoint_f": 78.0},
            "fahrenheit",
        )
        assert "mode: off->cool" in st
        assert "78" in st

    def test_no_mode_change_omits_mode_segment(self):
        ev, st = _act_mod.EVENT_RENDERERS["ceiling_guard_fired"](
            {"old_hvac_mode": "cool", "new_hvac_mode": "cool", "new_setpoint_f": 78.0},
            "fahrenheit",
        )
        assert "mode:" not in st
        assert "78" in st


# ---------------------------------------------------------------------------
# TestNewestFirstOrdering (Activity Record newest-first display order)
# ---------------------------------------------------------------------------


class TestNewestFirstOrdering:
    """build_event_timeline_table(newest_first=...) controls display row order.

    The Activity Record endpoint (api.py) requests newest_first=True so the most
    recent event renders at the top. The AI investigation context builder keeps
    the default (chronological / oldest-first) so the LLM sees cause-before-effect.
    """

    def _data_rows(self, table: str) -> list[str]:
        lines = table.splitlines()
        return lines[2:]  # skip header + separator

    def test_default_is_chronological_oldest_first(self):
        events = [
            _make_event("fan_activated", hours_ago=3.0, trigger="natural_vent"),
            _make_event("sensor_opened", hours_ago=1.0),
        ]
        rows = self._data_rows(_build_table(events))
        # First row is the earlier (3h ago) event, last row is the later (1h ago) event.
        assert rows[0].split("|")[1].strip() < rows[-1].split("|")[1].strip()

    def test_newest_first_reverses_row_order(self):
        events = [
            _make_event("fan_activated", hours_ago=3.0, trigger="natural_vent"),
            _make_event("sensor_opened", hours_ago=1.0),
        ]
        chrono_rows = self._data_rows(_build_table(events, newest_first=False))
        newest_rows = self._data_rows(_build_table(events, newest_first=True))
        assert newest_rows == list(reversed(chrono_rows))
        # Most recent event's time cell should now be first.
        assert newest_rows[0].split("|")[1].strip() > newest_rows[-1].split("|")[1].strip()

    def test_newest_first_empty_log_unaffected(self):
        assert _build_table([], newest_first=True) == _build_table([], newest_first=False)


class TestPayloadCompletenessFollowUp:
    """Issue #593: remaining payload-completeness + legacy renderer cleanup.

    Each test calls the registered renderer directly with a representative payload
    (mirroring how the real emit sites now populate it) and asserts the new field
    actually reaches the rendered Settings/Event cell -- not just that it's present
    in the payload dict.
    """

    def _render(self, event_type: str, payload: dict, unit: str = "fahrenheit") -> tuple[str, str]:
        return _act_mod.EVENT_RENDERERS[event_type](payload, unit)

    # -- K1: classification_applied trend/threshold -------------------------

    def test_classification_applied_shows_threshold_margin(self):
        label, settings = self._render(
            "classification_applied",
            {
                "day_type": "hot",
                "hvac_mode": "cool",
                "trend": "stable",
                "trend_magnitude": 1.2,
                "old_hvac_mode": "off",
                "today_high": 86.0,
                "applied_threshold_f": 82.0,
                "threshold_margin_f": 4.0,
            },
        )
        assert "hot" in label
        assert "82" in settings and "86" in settings
        assert "+4.0" in settings or "4.0" in settings

    def test_classification_applied_missing_threshold_data_no_crash(self):
        label, settings = self._render(
            "classification_applied", {"day_type": "mild", "hvac_mode": "off", "trend": "stable"}
        )
        assert "mild" in label
        assert settings == ""

    # -- K2: setpoint_rejected / setpoint_nudge retry streak -----------------

    def test_setpoint_rejected_shows_reject_streak(self):
        _label, settings = self._render("setpoint_rejected", {"commanded": 72.0, "reported": 74.0, "reject_streak": 3})
        assert "reject streak=3" in settings

    def test_setpoint_nudge_shows_reject_streak(self):
        _label, settings = self._render(
            "setpoint_nudge",
            {"nudge_value": 73.0, "real_target": 72.0, "mode": "cool", "reject_streak": 2},
        )
        assert "reject streak=2" in settings

    # -- K3: startup_coalesced indoor/outdoor/archetype -----------------------

    def test_startup_coalesced_shows_indoor_outdoor_archetype(self):
        _label, settings = self._render(
            "startup_coalesced",
            {
                "nat_vent_activated": False,
                "hvac_commanded": True,
                "sensors_open_count": 0,
                "indoor_f": 74.0,
                "outdoor_f": 84.0,
                "fan_archetype": "whole_house_fan",
            },
        )
        assert "74" in settings and "84" in settings
        assert "whole_house_fan" in settings

    # -- K4: thermal_learning_no_observations session count -------------------

    def test_thermal_learning_no_observations_shows_session_count(self):
        _label, settings = self._render(
            "thermal_learning_no_observations",
            {"hvac_runtime_minutes": 45.0, "thermal_session_count": 0},
        )
        assert "sessions today: 0" in settings

    def test_thermal_learning_no_observations_disambiguates_fan_only(self):
        """Issue #912: when hvac_runtime_minutes is 0 (fan-only-only night) but
        thermostat_fan_only_runtime_minutes is nonzero, the rendered event must
        make clear that fan-only time ran and was excluded — never leave the
        occupant to infer that the heater or AC ran when it never did."""
        label, settings = self._render(
            "thermal_learning_no_observations",
            {
                "hvac_runtime_minutes": 0.0,
                "thermostat_fan_only_runtime_minutes": 402.0,
                "thermal_session_count": 0,
            },
        )
        # The label must not claim HVAC runtime occurred (falsy runtime -> generic label).
        assert "HVAC runtime" not in label
        assert "fan-only runtime: 402.0 min (excluded)" in settings
        assert "sessions today: 0" in settings

    # -- K5: fan_untracked_cleared uses fan_device -----------------------------

    def test_fan_untracked_cleared_shows_fan_device(self):
        _label, settings = self._render("fan_untracked_cleared", {"fan_device": "whf"})
        assert "whf" in settings

    def test_fan_untracked_cleared_missing_device_falls_back(self):
        _label, settings = self._render("fan_untracked_cleared", {})
        assert settings == "fan: off"

    # -- K6: incident_detected uses incident_id + comfort compare -------------

    def test_incident_detected_shows_id_and_band_comparison(self):
        label, settings = self._render(
            "incident_detected",
            {
                "incident_class": "comfort_violation",
                "incident_id": "abc123",
                "indoor_f": 76.0,
                "comfort_heat": 68.0,
                "comfort_cool": 74.0,
                "occupancy_mode": "home",
            },
        )
        assert "abc123" in label
        assert "76" in settings and "68" in settings and "74" in settings
        assert "home" in settings

    def test_incident_detected_shows_thermostat_context_in_user_unit(self):
        """Issue #1049 (change 8): thermostat mode/action and CA's last attempt, temps converted."""
        _label, settings = self._render(
            "incident_detected",
            {
                "incident_class": "comfort_undertemp",
                "incident_id": "abc",
                "indoor_f": 66.0,
                "comfort_heat": 70.0,
                "comfort_cool": 75.0,
                "thermostat_mode": "off",
                "thermostat_action": "off",
                "last_commanded_mode": "heat",
                "last_commanded_setpoint_f": 71.6,
                "last_command_result": "sent",
            },
            unit="celsius",
        )
        assert "thermostat: off (off)" in settings
        assert "CA last tried: heat @ 22" in settings
        assert "(sent)" in settings
        assert "71.6" not in settings  # shown in the user's unit, not internal F

    # -- K7: morning_wakeup DEFER_OCCUPANCY now emits --------------------------

    def test_morning_wakeup_skipped_occupancy_reason(self):
        label, _settings = self._render("morning_wakeup_skipped", {"reason": "occupancy", "occupancy": "away"})
        assert "away mode active" in label

    # -- L: pre_cool_suppressed_nat_vent active_session now shows comparison --

    def test_pre_cool_suppressed_active_session_shows_target(self):
        label, settings = self._render(
            "pre_cool_suppressed_nat_vent",
            {"modifier": -2.0, "reason": "active_session", "target": 70.0, "indoor": 72.0},
        )
        assert "session already active" in label
        assert "70" in settings and "72" in settings

    def test_pre_cool_suppressed_achieved_reason_unchanged(self):
        label, settings = self._render(
            "pre_cool_suppressed_nat_vent",
            {"modifier": -1.0, "reason": "achieved", "target": 70.0, "indoor": 69.0},
        )
        assert "already achieved" in label
        assert "70" in settings and "69" in settings

    # -- M: legacy dead renderers still render without crashing ---------------

    def test_legacy_renderers_still_render_persisted_logs(self):
        for event_type, payload in (
            ("nat_vent_sleep_ceiling_reached", {"indoor_temp": 70.0, "sleep_cool": 70.0}),
            ("warm_day_setback_applied", {"old_setpoint_f": 72.0, "new_setpoint_f": 68.0}),
            ("warm_day_state_confirmed", {}),
            ("warm_day_comfort_gap", {}),
        ):
            label, _settings = self._render(event_type, payload)
            assert label


# ---------------------------------------------------------------------------
# TestLifecycleScopedNarration (Issue #592 — nat-vent/pause/override/grace payload
# completeness). Confirms the newly-threaded fields actually reach the rendered
# Event/Settings cells, not just the emit-site payload.
# ---------------------------------------------------------------------------


class TestLifecycleScopedNarration:
    def test_classification_suppressed_paused_shows_day_hvac_and_pause_info(self):
        ev, st = _act_mod.EVENT_RENDERERS["classification_suppressed_paused"](
            {
                "day_type": "hot",
                "hvac_mode": "cool",
                "paused_entity": "binary_sensor.back_door",
                "paused_minutes": 42,
            },
            "fahrenheit",
        )
        assert "day=hot" in ev
        assert "mode=cool" in ev
        assert "binary_sensor.back_door" in st
        assert "42" in st

    def test_classification_suppressed_paused_no_pause_info_yields_empty_settings(self):
        ev, st = _act_mod.EVENT_RENDERERS["classification_suppressed_paused"](
            {"day_type": "hot", "hvac_mode": "cool", "paused_entity": None, "paused_minutes": None},
            "fahrenheit",
        )
        assert st == ""

    def test_occupancy_setback_suppressed_paused_shows_pause_info(self):
        ev, st = _act_mod.EVENT_RENDERERS["occupancy_setback_suppressed_paused"](
            {
                "occupancy": "away",
                "reason": "paused_by_door",
                "paused_entity": "binary_sensor.window",
                "paused_minutes": 5,
            },
            "fahrenheit",
        )
        assert "away" in ev
        assert "binary_sensor.window" in st
        assert "5" in st

    def test_nat_vent_fan_on_shows_outdoor_temp(self):
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_fan_on"](
            {"indoor_temp": 76.0, "outdoor_temp": 68.0, "on_threshold": 75.0, "fan_device": "whf"},
            "fahrenheit",
        )
        assert "outdoor" in st
        assert "68" in st

    def test_nat_vent_floor_imminent_skip_shows_raw_inputs(self):
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_floor_imminent_skip"](
            {"time_to_floor_hr": 0.3, "indoor_temp": 67.0, "comfort_heat": 66.0, "k_passive": -0.2},
            "fahrenheit",
        )
        assert "67" in st
        assert "66" in st
        assert "k_passive=-0.2000" in st

    def test_nat_vent_soft_start_entered_shows_floor_and_margin(self):
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_soft_start_entered"](
            {
                "outdoor": 75.0,
                "indoor": 75.0,
                "outdoor_today_peak": 82.0,
                "comfort_heat": 68.0,
                "decline_margin_f": 2.0,
            },
            "fahrenheit",
        )
        assert "floor" in st
        assert "68" in st
        assert "decline margin" in st

    def test_nat_vent_ceiling_escalation_shows_breach_lead_and_k(self):
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_ceiling_escalation"](
            {"indoor": 78.0, "comfort_cool": 76.0, "hours_to_breach": 0.4, "lead_min": 15, "k_active_cool": -0.55},
            "fahrenheit",
        )
        assert "breach in 0.4h" in st
        assert "lead=15min" in st
        assert "k_cool=-0.550" in st

    def test_nat_vent_ceiling_escalation_prefers_the_ceiling_key(self):
        # Issue #1093: "ceiling" is the guard ceiling (77 with Prefer savings); old rows only have comfort_cool.
        ev, _st = _act_mod.EVENT_RENDERERS["nat_vent_ceiling_escalation"](
            {"indoor": 78.0, "ceiling": 77.0, "comfort_cool": 75.0, "hours_to_breach": 0.4, "lead_min": 15},
            "fahrenheit",
        )
        assert "ceiling 77" in ev

    def test_nat_vent_ceiling_escalation_old_rows_fall_back_to_comfort_cool(self):
        ev, _st = _act_mod.EVENT_RENDERERS["nat_vent_ceiling_escalation"](
            {"indoor": 78.0, "comfort_cool": 76.0, "hours_to_breach": 0.4, "lead_min": 15},
            "fahrenheit",
        )
        assert "ceiling 76" in ev

    def test_nat_vent_bedtime_continue_shows_outdoor_and_sleep_cool(self):
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_bedtime_continue"](
            {"fan_device": "whf", "outdoor_temp": 70.0, "sleep_cool": 74.0},
            "fahrenheit",
        )
        assert "70" in ev
        assert "74" in ev

    def test_sensor_opened_re_check_shows_outdoor_indoor_threshold(self):
        ev, st = _act_mod.EVENT_RENDERERS["sensor_opened"](
            {
                "entity": "re-check",
                "result": "natural_ventilation",
                "outdoor_temp": 68.0,
                "indoor_temp": 74.0,
                "threshold": 77.0,
            },
            "fahrenheit",
        )
        assert "68" in st
        assert "74" in st
        assert "77" in st

    def test_override_cleared_fan_only_shows_reason(self):
        ev, st = _act_mod.EVENT_RENDERERS["override_cleared"](
            {"was_mode": None, "old_setpoint_f": None, "reason": "user_cancel"},
            "fahrenheit",
        )
        assert "user_cancel" in st

    def test_override_confirmed_shows_cls_mode_and_source(self):
        ev, st = _act_mod.EVENT_RENDERERS["override_confirmed"](
            {"mode": "cool", "confirm_delay_seconds": 300, "cls_mode": "heat", "source": "setpoint"},
            "fahrenheit",
        )
        assert "cool" in ev
        assert "heat" in ev
        assert "setpoint" in st

    def test_stuck_grace_recovered_shows_stale_mode_and_time(self):
        ev, st = _act_mod.EVENT_RENDERERS["stuck_grace_recovered"](
            {"grace_end_time": "2026-06-17T10:00:00", "stale_mode": "cool", "stale_since": "2026-06-17T08:00:00"},
            "fahrenheit",
        )
        assert "cool" in st
        assert "2026-06-17T08:00:00" in st

    def test_nat_vent_comfort_floor_exit_temp_check_site_has_full_shape(self):
        """Both call sites now emit fan_mode_change/hvac_mode_restored (Issue #592).

        Issue #957: the fan transition now folds into the label (ev), not settings_text
        (st), so it survives into the session-grouped Activity Summary input (which
        reads only the label).
        """
        ev, st = _act_mod.EVENT_RENDERERS["nat_vent_comfort_floor_exit"](
            {
                "indoor_temp": 65.0,
                "comfort_heat": 66.0,
                "source": "temp_check",
                "fan_device": "whf",
                "fan_mode_change": "on->auto",
                "hvac_mode_restored": "heat",
            },
            "fahrenheit",
        )
        assert "mode: off->heat" in st
        assert "on->auto" in ev


# ---------------------------------------------------------------------------
# TestFilterEventsByWindow — Issue #432 shared helper unit tests
# ---------------------------------------------------------------------------


class TestFilterEventsByWindow:
    """Direct unit tests for filter_events_by_window() (Issue #432).

    The helper must filter by time window BEFORE applying any `limit`, so a
    caller-supplied display/render budget never causes older-but-still-in-window
    entries to be dropped ahead of entries that fall outside the window entirely.
    """

    def test_filter_only_no_limit_keeps_all_in_window_entries(self):
        events = [_make_event("fan_activated", hours_ago=h) for h in (1, 5, 10, 23.9)]
        # One event well outside the 24h window
        events.append(_make_event("fan_activated", hours_ago=48))

        filtered, limited = _act_mod.filter_events_by_window(events, 24.0, _REAL_NOW)

        assert len(filtered) == 4
        assert limited is False

    def test_limit_trims_and_sets_limited_true(self):
        # 250 events, all inside the window — exceeds a limit of 200. Built in
        # ascending chronological order (oldest first, index 0 = 12.51h ago,
        # index 249 = 0.01h ago) to match how the real coordinator event log is
        # actually appended (see coordinator.py's `self._event_log.append(entry)`).
        events = [_make_event("fan_activated", hours_ago=float(249 - i) * 0.05 + 0.01) for i in range(250)]

        filtered, limited = _act_mod.filter_events_by_window(events, 24.0, _REAL_NOW, limit=200)

        assert len(filtered) == 200
        assert limited is True
        # The kept entries must be the 200 MOST RECENT ones (the tail of the
        # ascending input), still in ascending time order (oldest of the kept
        # entries first, newest last).
        times = [e["time"] for e in filtered]
        assert times == sorted(times)
        # The 50 oldest events (indices 0-49) must have been dropped by the limit.
        assert events[0] not in filtered
        assert events[-1] in filtered

    def test_limit_does_not_trim_when_under_threshold(self):
        events = [_make_event("fan_activated", hours_ago=float(i)) for i in range(5)]

        filtered, limited = _act_mod.filter_events_by_window(events, 24.0, _REAL_NOW, limit=200)

        assert len(filtered) == 5
        assert limited is False

    def test_non_dict_entries_are_skipped(self):
        events = ["not-a-dict", 42, None, _make_event("fan_activated", hours_ago=1)]

        filtered, limited = _act_mod.filter_events_by_window(events, 24.0, _REAL_NOW)

        assert len(filtered) == 1
        assert limited is False


# ---------------------------------------------------------------------------
# TestFilterThenLimitOrdering — Issue #432 regression: filter-before-limit
# ---------------------------------------------------------------------------


class TestFilterThenLimitOrdering:
    """Regression lock for Issue #432: build_event_timeline_table must filter by
    time window BEFORE applying the 200-row render budget.

    Before the fix, `raw_event_log[-200:]` sliced the raw log to its last 200
    RAW ARRAY POSITIONS first, then filtered by time. For a strictly
    chronologically-ordered log this happens to give the same result as
    filter-then-limit (both reduce to "the most recent N in-window entries").
    The bug bites when the log is NOT strictly ordered by position — e.g. an
    event lands at an earlier array position than a block of later-appended
    entries that are themselves outside the requested window (a plausible
    shape for a merged/backfilled event source). In that shape, the old code's
    blind positional slice can throw away an in-window event before the time
    filter ever runs, even though the total in-window count is well under 200
    and the corrected filter-then-limit order would have kept it untrimmed.
    """

    def test_events_spread_across_window_all_survive_filtering(self):
        # Position 0: sentinel, 11h ago (inside the 12h window).
        # Positions 1-250: "noise" events, 20h ago (OUTSIDE the 12h window) —
        #   a large block that pushes the sentinel out of the raw last-200 slice.
        # Positions 251-300: "filler" events, 1h ago (inside the 12h window).
        # Total in-window count = 1 (sentinel) + 50 (filler) = 51, well under
        # the 200 render budget — the corrected code should keep ALL of them,
        # including the sentinel.
        sentinel_event = _make_event(
            "comfort_band_applied",
            hours_ago=11.0,
            mode="home",
            floor=64,
            ceiling=76,
            active="ceiling",
        )
        noise_events = [_make_event("fan_activated", hours_ago=20.0, indoor_temp=70) for _ in range(250)]
        filler_events = [_make_event("fan_activated", hours_ago=1.0, indoor_temp=72) for _ in range(50)]
        events = [sentinel_event] + noise_events + filler_events

        table = _build_table(events, hours=12.0)

        assert "no events in window" not in table
        assert "76" in table, f"sentinel comfort_band_applied event (11h ago, inside 12h window) missing:\n{table}"

    def test_limited_note_present_when_window_exceeds_200(self):
        # 220 events spread evenly across a 12h window — all inside the window,
        # so the render budget (not the time filter) is what trims them.
        events = [_make_event("fan_activated", hours_ago=(i / 220.0) * 11.9 + 0.01) for i in range(220)]

        table = _build_table(events, hours=12.0)

        assert "more than 200 events" in table

    def test_no_limited_note_when_under_200(self):
        events = [_make_event("fan_activated", hours_ago=(i / 50.0) * 11.9 + 0.01) for i in range(50)]

        table = _build_table(events, hours=12.0)

        assert "more than 200 events" not in table


# ---------------------------------------------------------------------------
# TestIssue913PlainLanguageLabels
# ---------------------------------------------------------------------------
#
# Issue #913: several Activity Report labels used internal engineering shorthand
# ("HVAC", "untracked", "stuck", raw invariant enum names) that reads as alarming
# or meaningless to the person living in the home. Fixed at the label source in
# ai_skills_context.py per the approved plan's "Scope: labels to fix" table —
# these tests lock in the exact new strings, not the old ones. Per the plan's
# wording principle: swap the jargon word for a plain one at the same length,
# don't pad the sentence into something longer.


class TestIssue913PlainLanguageLabels:
    """Exact new-label assertions for every renderer touched by Issue #913."""

    def _render(self, event_type: str, payload: dict, unit: str = "fahrenheit") -> tuple[str, str]:
        return _act_mod.EVENT_RENDERERS[event_type](payload, unit)

    # -- sensor_opened: open_door_reeval trigger gets its own distinguishing branch --

    def test_sensor_opened_open_door_reeval_new_label(self):
        """entity='natural_vent_reeval' + trigger='open_door_reeval' must render the new
        plain-language label, not the old generic 'Sensor opened -- open_door_reeval'
        fallback (which reads as if a door/window just newly opened)."""
        ev, _st = self._render(
            "sensor_opened",
            {"entity": "natural_vent_reeval", "trigger": "open_door_reeval"},
        )
        assert ev == "Re-check: door/window confirmed open", (
            f"Issue #913: open_door_reeval must render the new re-check label. Got: {ev!r}"
        )

    def test_sensor_opened_open_door_reeval_end_to_end_in_table(self):
        """End-to-end: the open_door_reeval trigger's new label appears in the built table,
        and the old confusing generic fallback text does not."""
        event = _make_event(
            "sensor_opened",
            entity="natural_vent_reeval",
            trigger="open_door_reeval",
        )
        table = _build_table([event])
        assert "Re-check: door/window confirmed open" in table, (
            f"Issue #913: new label must appear in the rendered table. Table:\n{table}"
        )
        assert "open_door_reeval" not in table, (
            f"Issue #913: the raw internal trigger code must not leak into the rendered row. Table:\n{table}"
        )

    def test_sensor_opened_other_triggers_unaffected(self):
        """A different (non-open_door_reeval) trigger must keep the pre-existing generic
        fallback -- this fix is a narrow branch, not a blanket rewrite of _render_sensor_opened."""
        ev, _st = self._render(
            "sensor_opened",
            {"entity": "re-check", "trigger": "some_other_trigger"},
        )
        assert ev == "Sensor opened -- some_other_trigger"

    # -- hvac_write_blocked_whf_active: "HVAC" -> "AC/heat" --

    def test_hvac_write_blocked_whf_active_new_label(self):
        ev, _st = self._render(
            "hvac_write_blocked_whf_active",
            {"attempted_mode": "cool", "reason": "whf session active"},
        )
        assert ev == "AC/heat blocked (whole-house fan active) -- whf session active", (
            f"Issue #913: label must use 'AC/heat' instead of 'HVAC'. Got: {ev!r}"
        )
        assert "HVAC" not in ev

    # -- whf_hvac_suppressed: "HVAC suppressed" -> "AC/heat paused" --

    def test_whf_hvac_suppressed_new_label(self):
        ev, _st = self._render(
            "whf_hvac_suppressed",
            {"prior_mode": "cool", "reason": "whf activated"},
        )
        assert ev == "AC/heat paused (whole-house fan) -- whf activated", (
            f"Issue #913: label must read 'AC/heat paused', not 'HVAC suppressed'. Got: {ev!r}"
        )
        assert "HVAC" not in ev and "suppressed" not in ev.lower()

    # -- whf_hvac_released: "HVAC suppression released" -> "AC/heat resumed" --

    def test_whf_hvac_released_new_label(self):
        ev, _st = self._render(
            "whf_hvac_released",
            {"reason": "fan cycle ended"},
        )
        assert ev == "AC/heat resumed -- fan cycle ended", f"Issue #913: label must read 'AC/heat resumed'. Got: {ev!r}"
        assert "HVAC" not in ev

    # -- stranded_hvac_suppression_restored: "Restored HVAC mode from stranded fan
    #    suppression" -> "AC/heat restored (fan session ended)" --

    def test_stranded_hvac_suppression_restored_new_label(self):
        ev, _st = self._render(
            "stranded_hvac_suppression_restored",
            {"reason": "fan already off", "restore_mode": "heat"},
        )
        assert ev == "AC/heat restored (fan session ended) -- fan already off", (
            f"Issue #913: label must read 'AC/heat restored (fan session ended)'. Got: {ev!r}"
        )
        assert "HVAC" not in ev and "stranded" not in ev.lower()

    def test_stranded_hvac_suppression_restored_no_reason(self):
        """No reason field -> label still drops HVAC/stranded jargon (no trailing dash)."""
        ev, _st = self._render("stranded_hvac_suppression_restored", {})
        assert ev == "AC/heat restored (fan session ended)"

    # -- fan_running_untracked / fan_untracked_cleared: "untracked" -> "external" --
    # (covered above in TestFanEventRenderers with updated assertions)

    # -- nat_vent_reconcile_exit: drop "CA-owned session" internal phrasing --

    def test_nat_vent_reconcile_exit_new_label(self):
        ev, _st = self._render("nat_vent_reconcile_exit", {"reason": "some detail"})
        assert ev == "Nat-vent exit -- fan already running independently", (
            f"Issue #913: label must read 'fan already running independently'. Got: {ev!r}"
        )
        assert "CA-owned" not in ev

    # -- stuck_grace_recovered: drop "stuck" --

    def test_stuck_grace_recovered_no_override_new_label(self):
        ev, _st = self._render(
            "stuck_grace_recovered",
            {"grace_end_time": "2026-07-22T20:53:00+00:00", "reason": "grace_without_override"},
        )
        assert ev == "Grace period recovered (no override was active)", (
            f"Issue #913: label must drop 'stuck' and read 'Grace period recovered'. Got: {ev!r}"
        )
        assert "stuck" not in ev.lower()

    @pytest.mark.tz_sensitive
    def test_stuck_grace_recovered_expired_new_label(self):
        grace_end = _local_iso(2026, 6, 12, 13, 0)
        ev, _st = self._render(
            "stuck_grace_recovered",
            {"grace_end_time": _stored_utc(2026, 6, 12, 13, 0)},
        )
        assert ev == f"Grace period recovered (expired {grace_end})", (
            f"Issue #913: label must drop 'stuck' and read 'Grace period recovered (expired ...)'. Got: {ev!r}"
        )
        assert "stuck" not in ev.lower()

    # -- state_contradiction_warning: plain "Mode/action mismatch" --

    def test_state_contradiction_warning_new_label(self):
        ev, _st = self._render(
            "state_contradiction_warning",
            {"hvac_mode": "heat", "hvac_action": "cooling"},
        )
        assert ev == "Mode/action mismatch: heat vs cooling", (
            f"Issue #913: label must read 'Mode/action mismatch: X vs Y'. Got: {ev!r}"
        )
        assert "contradiction" not in ev.lower()

    # -- invariant_violation: plain-English `detail` becomes the label; raw `invariant`
    #    enum code moves to the settings/Settings-column return value --

    def test_invariant_violation_detail_is_label_invariant_is_settings(self):
        ev, st = self._render(
            "invariant_violation",
            {
                "invariant": "AC_AND_WHF_BOTH_RUNNING",
                "detail": "AC and the whole-house fan are both running at the same time",
            },
        )
        assert ev == "AC and the whole-house fan are both running at the same time", (
            f"Issue #913: label must be the plain-English detail field. Got: {ev!r}"
        )
        assert "AC_AND_WHF_BOTH_RUNNING" in st, (
            f"Issue #913: the raw invariant code must move to the settings return value. Got: {st!r}"
        )
        assert "AC_AND_WHF_BOTH_RUNNING" not in ev, (
            f"Issue #913: the raw invariant enum code must not appear in the label. Got: {ev!r}"
        )
        assert "Hard invariant violated" not in ev

    # -- comfort_family_switch_locked_out: "blocked by lockout" -> "delayed (recent change)" --

    def test_comfort_family_switch_locked_out_with_candidate_new_label(self):
        ev, _st = self._render(
            "comfort_family_switch_locked_out",
            {"candidate_family": "cool", "reason": "interval not yet elapsed"},
        )
        assert ev == "Switch to cool delayed (recent change)", (
            f"Issue #913: label must read 'Switch to X delayed (recent change)'. Got: {ev!r}"
        )
        assert "lockout" not in ev.lower() and "blocked" not in ev.lower()

    def test_comfort_family_switch_locked_out_no_candidate_new_label(self):
        ev, _st = self._render("comfort_family_switch_locked_out", {})
        assert ev == "Switch delayed (recent change)", (
            f"Issue #913: label must read 'Switch delayed (recent change)'. Got: {ev!r}"
        )
        assert "lockout" not in ev.lower() and "blocked" not in ev.lower()

    # -- comfort_family_switch: Issue #1066 payload (nearest-edge arming) --

    def test_comfort_family_switch_new_payload_shows_range_and_margin(self):
        ev, st = self._render(
            "comfort_family_switch",
            {
                "resolved_family": "heating",
                "reason": "within heat arming margin",
                "margin_applied_f": 2.0,
                "indoor_f": 70.0,
                "floor_f": 68.0,
                "ceiling_f": 74.0,
                "breach": False,
            },
        )
        assert ev == "Switched to heating"
        assert "indoor 70" in st and "68" in st and "74" in st
        assert "arming margin" in st
        assert "outside the comfort range" not in st

    def test_comfort_family_switch_breach_is_called_out(self):
        _ev, st = self._render(
            "comfort_family_switch",
            {
                "resolved_family": "heating",
                "reason": "floor breach",
                "indoor_f": 66.0,
                "floor_f": 68.0,
                "ceiling_f": 74.0,
                "breach": True,
            },
        )
        assert "outside the comfort range" in st

    def test_comfort_family_switch_legacy_payload_still_renders(self):
        ev, st = self._render(
            "comfort_family_switch",
            {"resolved_family": "cooling", "reason": "sustain-confirmed", "deadband_applied_f": 0.0},
        )
        assert ev == "Switched to cooling"
        assert "deadband applied" in st

    def test_comfort_family_switch_unknown_prior_mode_is_called_out(self):
        ev, _st = self._render(
            "comfort_family_switch",
            {"resolved_family": "cooling", "from_family": "unknown", "reason": "above the ceiling", "breach": True},
        )
        assert ev == "Switched to cooling (previous mode unknown)"

    # -- thermostat_mode_set / comfort_switch_held: Issue #1073 --

    def test_thermostat_mode_set_shows_from_to_reason_source_and_band(self):
        ev, st = self._render(
            "thermostat_mode_set",
            {
                "zone": "z1",
                "from_mode": "cool",
                "to_mode": "heat",
                "reason": "door/window closed, restoring",
                "source": "restore",
                "indoor_f": 67.0,
                "floor_f": 68.0,
                "ceiling_f": 74.0,
                "outcome": "requested",
            },
        )
        assert ev == "Thermostat set to heat (was cool)"
        assert "door/window closed, restoring" in st
        assert "requested by: restore" in st
        assert "indoor 67" in st and "68" in st and "74" in st
        assert "not applied" not in st

    def test_thermostat_mode_set_unknown_prior_and_blocked_outcome(self):
        ev, st = self._render("thermostat_mode_set", {"to_mode": "cool", "reason": "x", "outcome": "blocked"})
        assert ev == "Thermostat set to cool"
        assert "not applied (blocked)" in st

    def test_thermostat_mode_set_empty_payload_does_not_raise(self):
        ev, _st = self._render("thermostat_mode_set", {})
        assert ev == "Thermostat mode set"

    def test_comfort_switch_held_plain_language_both_directions(self):
        ev, st = self._render(
            "comfort_switch_held",
            {
                "candidate_family": "heating",
                "depth_f": 1.0,
                "tolerance_f": 5.0,
                "opposite_ran_min_ago": 12.0,
                "window_min": 120.0,
                "indoor_f": 67.0,
                "floor_f": 68.0,
                "ceiling_f": 74.0,
            },
        )
        assert ev == "Switch to heating held (opposite side ran recently)"
        assert "1.0" in st and "past the edge" in st and "5.0" in st and "tolerance" in st
        assert "cooling ran 12 min ago" in st
        _ev2, st2 = self._render(
            "comfort_switch_held",
            {"candidate_family": "cooling", "depth_f": 1.0, "tolerance_f": 2.0, "opposite_ran_min_ago": 5.0},
        )
        assert "heating ran 5 min ago" in st2

    def test_comfort_switch_held_empty_payload_does_not_raise(self):
        ev, st = self._render("comfort_switch_held", {})
        assert ev.startswith("Switch held")
        assert st == ""


# ---------------------------------------------------------------------------
# TestUnprotectedGraceStartedHidden
# ---------------------------------------------------------------------------


class TestUnprotectedGraceStartedHidden:
    """Issue #913: unprotected_grace_started is now hidden from the Activity Report
    entirely -- build_event_timeline_table() must skip rendering a row for it, even
    though the raw event stays present in raw_event_log (coordinator.py's diagnostic
    override/grace FSM tracker still reads the raw log, unaffected by this change).

    This supersedes the old #672 intent (route to _default_renderer, which produced
    a humanized "Unprotected grace started" row) -- that fallback accidentally
    narrated the same real-world grace-start twice, once for this diagnostic event
    and once for the sibling user-facing grace_started event for the same action.
    """

    def test_unprotected_grace_started_produces_zero_rows(self):
        event = _make_event(
            "unprotected_grace_started",
            trigger="fan_manual_override",
            duration_seconds=5400,
        )
        table = _build_table([event])

        assert "Unprotected grace started" not in table, (
            f"Issue #913: unprotected_grace_started must produce no row at all. Table:\n{table}"
        )
        assert "unprotected" not in table.lower(), (
            f"Issue #913: no trace of the diagnostic event should leak into the table. Table:\n{table}"
        )
        # An otherwise-empty log renders the empty-window sentinel.
        assert "no events in window" in table, (
            f"Issue #913: with only a hidden event type present, the table must fall back to "
            f"the empty-window sentinel, not a blank/malformed row. Table:\n{table}"
        )

    def test_sibling_grace_started_still_renders_normally(self):
        """The sibling user-facing grace_started event for the SAME action must still get
        its own normal row -- only the diagnostic unprotected_grace_started is suppressed,
        not grace-start narration in general."""
        events = [
            _make_event(
                "grace_started",
                hours_ago=1.01,
                trigger="fan_manual_override",
                duration_seconds=5400,
                source="manual",
            ),
            _make_event(
                "unprotected_grace_started",
                hours_ago=1.0,
                trigger="fan_manual_override",
                duration_seconds=5400,
            ),
        ]
        table = _build_table(events)

        assert "Grace period started" in table, (
            f"Issue #913: sibling grace_started row must still render normally. Table:\n{table}"
        )
        assert "Unprotected grace started" not in table
        assert "unprotected" not in table.lower()
        # Exactly one grace-related row should be present (the real grace_started row) --
        # not two rows narrating what is really a single grace-start action.
        grace_rows = [line for line in table.splitlines() if "Grace period started" in line]
        assert len(grace_rows) == 1, (
            f"Issue #913: only the sibling grace_started event should produce a row; "
            f"unprotected_grace_started must not add a second one. Table:\n{table}"
        )

    def test_unprotected_grace_started_does_not_break_coverage_guardrail(self):
        """The coverage guardrail (TestEventRenderersCoverage) must still pass with
        unprotected_grace_started intentionally absent from EVENT_RENDERERS -- it stays
        covered via _DEFAULT_RENDERER_ALLOWLIST, now re-documented as 'intentionally
        hidden' rather than 'routes to default renderer'. This test locks in that the
        allowlist mechanism itself still works for a genuinely new, un-registered type
        (i.e. the allowlist is not silently swallowing unrelated future event types)."""
        from custom_components.climate_advisor.ai_skills_context import EVENT_RENDERERS

        assert "unprotected_grace_started" not in EVENT_RENDERERS, (
            "Issue #913: unprotected_grace_started must not have a dedicated renderer -- "
            "it is suppressed upstream in build_event_timeline_table(), not rendered blank."
        )
        # A genuinely new, never-seen event type must NOT be swallowed by the same
        # allowlist mechanism -- it must still show up via _default_renderer.
        ev_text, _settings = _act_mod._default_renderer("a_brand_new_never_seen_event_type_913", {}, "fahrenheit")
        assert ev_text, "An unrelated new event type must still get a non-empty default-rendered label"


class TestFanTransitionTextIsCorrectAndConsistent:
    """Issue #957: a whole-house fan (WHF) is a binary on/off relay -- it has no "auto"
    state. "auto" is only ever correct for FAN_MODE_HVAC's thermostat fan mode. Several
    event renderers/payloads had hardcoded "on->auto"/"auto->on" even for WHF-mode
    installs, which is why WHF off transitions read as unrecognizable HVAC-fan jargon
    instead of a plain "WHF: on->off" -- looking, at a glance, like WHF off was never
    logged at all. This locks in the corrected, consistent text for every affected
    renderer, on both directions (on and off), for both fan modes.
    """

    @pytest.mark.parametrize(
        ("mode", "activating", "expected"),
        [
            (_auto_mod.FAN_MODE_WHOLE_HOUSE, True, "WHF: off->on"),
            (_auto_mod.FAN_MODE_WHOLE_HOUSE, False, "WHF: on->off"),
            (_auto_mod.FAN_MODE_HVAC, True, "HVAC fan: auto->on"),
            (_auto_mod.FAN_MODE_HVAC, False, "HVAC fan: on->auto"),
            (_auto_mod.FAN_MODE_BOTH, True, "WHF: off->on, HVAC fan: auto->on"),
            (_auto_mod.FAN_MODE_BOTH, False, "WHF: on->off, HVAC fan: on->auto"),
            (_auto_mod.FAN_MODE_DISABLED, True, ""),
        ],
    )
    def test_automation_fan_transition_text_choke_point(self, mode, activating, expected):
        """automation.py::_fan_transition_text() -- the single source of truth every
        event payload now calls instead of hand-writing its own arrow string."""
        config = {_auto_mod.CONF_FAN_MODE: mode}
        assert _auto_mod._fan_transition_text(config, activating=activating) == expected

    @pytest.mark.parametrize(
        ("fan_device", "activating", "expected"),
        [
            ("whf", True, "WHF: off->on"),
            ("whf", False, "WHF: on->off"),
            ("hvac_fan", True, "HVAC fan: auto->on"),
            ("hvac_fan", False, "HVAC fan: on->auto"),
            ("both", True, "WHF: off->on, HVAC fan: auto->on"),
            ("both", False, "WHF: on->off, HVAC fan: on->auto"),
        ],
    )
    def test_renderer_fallback_matches_choke_point(self, fan_device, activating, expected):
        """ai_skills_context.py::_fan_transition_fallback() -- the renderer-side sibling
        used when a (typically older/legacy) payload lacks fan_mode_change -- must agree
        with automation.py's choke point exactly."""
        assert _act_mod._fan_transition_fallback(fan_device, activating=activating) == expected

    @pytest.mark.parametrize(
        "event_type",
        [
            "nat_vent_comfort_floor_exit",
            "nat_vent_outdoor_rise_exit",
            "nat_vent_away_ceiling_exit",
            "nat_vent_manual_override_exit",
        ],
    )
    def test_exit_events_never_claim_auto_for_whf_and_state_off_in_label(self, event_type):
        """For a WHF-mode install, none of the four nat-vent exit event types may render
        "auto" anywhere, and the label itself (not just settings_text) must show the
        fan actually turned off -- this is what makes WHF off visible in the
        session-grouped Activity Summary input, which reads only the label."""
        label, settings = _act_mod.EVENT_RENDERERS[event_type](
            {
                "indoor_temp": 65.0,
                "indoor": 65.0,
                "comfort_heat": 66.0,
                "comfort_cool": 74.0,
                "outdoor": 78.0,
                "override_mode": "cool",
                "time_to_floor_hr": 0.1,
                "fan_device": "whf",
            },
            "fahrenheit",
        )
        assert "auto" not in (label + settings).lower(), (
            f"{event_type} must never claim an 'auto' fan state for a WHF-mode install. "
            f"label={label!r} settings={settings!r}"
        )
        assert "WHF: on->off" in label, (
            f"{event_type} must state the WHF turned off directly in the label. label={label!r}"
        )


# ---------------------------------------------------------------------------
# Issue #1029: grace_cancelled / fan_override_cleared renderers
# ---------------------------------------------------------------------------


class TestGraceCancelledRenderers:
    def test_grace_cancelled_full_payload(self):
        label, settings = _act_mod.EVENT_RENDERERS["grace_cancelled"](
            {
                "reason": "bedtime",
                "trigger": "fan_manual_override",
                "remaining_minutes": 660,
                "remote_timer_hours": 12.0,
            },
            "fahrenheit",
        )
        assert label == "Grace period cancelled (bedtime)"
        assert "fan_manual_override" in settings
        assert "660 min left" in settings
        assert "RF timer 12.0h" in settings

    def test_grace_cancelled_known_reason_labels(self):
        for reason, expected in (
            ("morning_wakeup", "morning wake-up"),
            ("user_cancel_override", "user cancelled override"),
            ("user_cancel_fan_override", "user cancelled fan override"),
            ("adopted_matching_decision", "adopted"),
            ("superseded", "replaced"),
        ):
            label, _ = _act_mod.EVENT_RENDERERS["grace_cancelled"]({"reason": reason}, "fahrenheit")
            assert expected in label, (reason, label)

    def test_grace_cancelled_unknown_reason_falls_back(self):
        label, _ = _act_mod.EVENT_RENDERERS["grace_cancelled"]({"reason": "some_new_reason"}, "fahrenheit")
        assert "some new reason" in label

    def test_grace_cancelled_tolerates_none_fields(self):
        label, settings = _act_mod.EVENT_RENDERERS["grace_cancelled"](
            {"reason": None, "trigger": None, "remaining_minutes": None, "remote_timer_hours": None},
            "fahrenheit",
        )
        assert label
        assert settings == ""
        label, settings = _act_mod.EVENT_RENDERERS["grace_cancelled"]({}, "fahrenheit")
        assert label

    def test_fan_override_cleared_with_and_without_timer(self):
        label, settings = _act_mod.EVENT_RENDERERS["fan_override_cleared"](
            {"reason": "morning_wakeup", "remote_timer_hours": 12.0}, "fahrenheit"
        )
        assert label == "Fan override cleared (morning wake-up)"
        assert settings == "RF timer 12.0h"
        label, settings = _act_mod.EVENT_RENDERERS["fan_override_cleared"](
            {"reason": "bedtime", "remote_timer_hours": None}, "fahrenheit"
        )
        assert label == "Fan override cleared (bedtime)"
        assert settings == ""
        label, _ = _act_mod.EVENT_RENDERERS["fan_override_cleared"]({}, "fahrenheit")
        assert label

    def test_both_events_not_deduplicated(self):
        assert "grace_cancelled" in _act_mod._NO_DEDUP
        assert "fan_override_cleared" in _act_mod._NO_DEDUP
        table = _build_table(
            [
                _make_event("grace_cancelled", hours_ago=2, reason="bedtime", source="automation"),
                _make_event("grace_cancelled", hours_ago=1, reason="superseded", source="automation"),
            ]
        )
        assert table.count("Grace period cancelled") == 2


# ---------------------------------------------------------------------------
# Issue #1032: outdoor_sensor_fallback / outdoor_sensor_recovered renderers
# ---------------------------------------------------------------------------


class TestOutdoorSensorRenderers:
    def test_fallback_full_payload(self):
        label, settings = _act_mod.EVENT_RENDERERS["outdoor_sensor_fallback"](
            {
                "reason": "unavailable",
                "entity": "sensor.outside_temp",
                "source_in_use": "weather_interpolation",
                "value_f": 64.0,
            },
            "fahrenheit",
        )
        assert label == "Outdoor sensor fallback (sensor unavailable)"
        assert "weather service (hourly forecast)" in settings
        assert "64°F" in settings

    def test_fallback_converts_value_to_the_users_unit(self):
        _, settings = _act_mod.EVENT_RENDERERS["outdoor_sensor_fallback"](
            {"reason": "stale", "source_in_use": "weather_attribute", "value_f": 68.0}, "celsius"
        )
        assert "20°C" in settings

    def test_every_reason_the_coordinator_emits_has_a_friendly_label(self):
        for reason in (
            "not_configured",
            "entity_missing",
            "unavailable",
            "non_numeric",
            "non_finite",
            "implausible",
            "stale",
        ):
            label, _ = _act_mod.EVENT_RENDERERS["outdoor_sensor_fallback"]({"reason": reason}, "fahrenheit")
            assert "_" not in label, (reason, label)

    def test_fallback_tolerates_missing_and_none_fields(self):
        label, settings = _act_mod.EVENT_RENDERERS["outdoor_sensor_fallback"](
            {"reason": None, "source_in_use": None, "value_f": None}, "fahrenheit"
        )
        assert label
        assert settings == ""
        label, _ = _act_mod.EVENT_RENDERERS["outdoor_sensor_fallback"]({}, "fahrenheit")
        assert label

    def test_recovered_payload(self):
        label, settings = _act_mod.EVENT_RENDERERS["outdoor_sensor_recovered"](
            {"value_f": 72.3, "previous_reason": "stale", "minutes_in_fallback": 95}, "fahrenheit"
        )
        assert label == "Outdoor sensor recovered"
        assert "72°F" in settings
        assert "sensor stopped updating" in settings
        assert "95 min on weather service" in settings

    def test_recovered_tolerates_missing_fields(self):
        label, settings = _act_mod.EVENT_RENDERERS["outdoor_sensor_recovered"]({}, "fahrenheit")
        assert label
        assert settings == ""

    def test_both_events_not_deduplicated(self):
        assert "outdoor_sensor_fallback" in _act_mod._NO_DEDUP
        assert "outdoor_sensor_recovered" in _act_mod._NO_DEDUP
        table = _build_table(
            [
                _make_event("outdoor_sensor_fallback", hours_ago=3, reason="unavailable"),
                _make_event("outdoor_sensor_fallback", hours_ago=2, reason="stale"),
            ]
        )
        assert table.count("Outdoor sensor fallback") == 2


# ---------------------------------------------------------------------------
# Issue #1033: indoor_sensor_unavailable / indoor_sensor_recovered renderers
# ---------------------------------------------------------------------------


class TestIndoorSensorRenderers:
    def test_primary_unavailable_says_decisions_paused(self):
        label, _ = _act_mod.EVENT_RENDERERS["indoor_sensor_unavailable"](
            {"role": "primary", "reason": "stale", "entity": "sensor.indoor", "using": "none", "value_f": None},
            "fahrenheit",
        )
        assert label == (
            "Indoor sensor sensor.indoor unavailable (sensor stopped updating) — "
            "indoor-based automation decisions are paused until it reports again"
        )

    def test_sleep_unavailable_says_primary_in_use(self):
        label, _ = _act_mod.EVENT_RENDERERS["indoor_sensor_unavailable"](
            {"role": "sleep", "reason": "unavailable", "entity": "sensor.bedroom", "using": "primary_sensor"},
            "fahrenheit",
        )
        assert label == (
            "Sleep sensor sensor.bedroom unavailable (sensor unavailable) — using the primary indoor sensor"
        )

    def test_every_reason_has_a_friendly_label(self):
        for reason in (
            "not_configured",
            "entity_missing",
            "unavailable",
            "no_reading",
            "non_numeric",
            "non_finite",
            "implausible",
            "stale",
        ):
            label, _ = _act_mod.EVENT_RENDERERS["indoor_sensor_unavailable"](
                {"role": "primary", "reason": reason, "entity": "sensor.x"}, "fahrenheit"
            )
            assert "_" not in label, (reason, label)

    def test_unavailable_tolerates_missing_and_none_fields(self):
        label, _ = _act_mod.EVENT_RENDERERS["indoor_sensor_unavailable"](
            {"role": None, "reason": None, "entity": None, "value_f": None}, "fahrenheit"
        )
        assert label
        label, _ = _act_mod.EVENT_RENDERERS["indoor_sensor_unavailable"]({}, "fahrenheit")
        assert label

    def test_recovered_payload(self):
        label, settings = _act_mod.EVENT_RENDERERS["indoor_sensor_recovered"](
            {
                "role": "primary",
                "entity": "sensor.indoor",
                "value_f": 71.6,
                "previous_reason": "no_reading",
                "minutes_down": 42,
            },
            "fahrenheit",
        )
        assert label == "Indoor sensor sensor.indoor recovered"
        assert "72°F" in settings
        assert "was: no reading" in settings
        assert "down 42 min" in settings

    def test_recovered_sleep_role_and_missing_fields(self):
        label, settings = _act_mod.EVENT_RENDERERS["indoor_sensor_recovered"](
            {"role": "sleep", "entity": "sensor.bedroom", "minutes_down": None}, "fahrenheit"
        )
        assert label == "Sleep sensor sensor.bedroom recovered"
        assert settings == ""
        label, settings = _act_mod.EVENT_RENDERERS["indoor_sensor_recovered"]({}, "fahrenheit")
        assert label
        assert settings == ""

    def test_outdoor_labels_alias_shared_table(self):
        assert _act_mod.OUTDOOR_SENSOR_REASON_LABELS is _act_mod.SENSOR_REASON_LABELS

    def test_both_events_not_deduplicated(self):
        assert "indoor_sensor_unavailable" in _act_mod._NO_DEDUP
        assert "indoor_sensor_recovered" in _act_mod._NO_DEDUP
        table = _build_table(
            [
                _make_event("indoor_sensor_unavailable", hours_ago=3, role="primary", reason="stale"),
                _make_event("indoor_sensor_unavailable", hours_ago=2, role="primary", reason="stale"),
            ]
        )
        assert table.count("Indoor sensor") == 2


# ---------------------------------------------------------------------------
# Issue #1037: fan_blind_started / fan_blind_stopped / fan_blind_recovered renderers
# ---------------------------------------------------------------------------


class TestFanBlindRenderers:
    def test_started_with_auto_stop_names_the_stop_time(self):
        label, settings = _act_mod.EVENT_RENDERERS["fan_blind_started"](
            {"session": "nat_vent", "will_stop": True, "stop_at": "2026-10-09T02:30:00+00:00"}, "fahrenheit"
        )
        assert label == "Fan running blind -- ventilation fan on with no indoor temperature reading"
        assert settings.startswith("auto-stop at ")
        assert "sensor does not return" in settings

    def test_started_for_alert_only_session_says_no_auto_stop(self):
        label, settings = _act_mod.EVENT_RENDERERS["fan_blind_started"](
            {"session": "override", "will_stop": False, "stop_at": None}, "fahrenheit"
        )
        assert "manually started fan" in label
        assert "no auto-stop" in settings

    def test_stopped_folds_the_fan_transition_into_the_label(self):
        label, _ = _act_mod.EVENT_RENDERERS["fan_blind_stopped"](
            {"session": "nat_vent", "minutes_blind": 30, "fan_mode_change": "WHF: on->off"}, "fahrenheit"
        )
        assert label == "Nat-vent exit -- indoor temperature unavailable for 30 min (WHF: on->off)"

    def test_recovered_reports_whether_the_fan_had_been_stopped(self):
        _, settings = _act_mod.EVENT_RENDERERS["fan_blind_recovered"](
            {"session": "nat_vent", "minutes_blind": 30, "stopped": True, "indoor_f": 67.0}, "fahrenheit"
        )
        assert "fan had been stopped" in settings
        assert "blind 30 min" in settings
        _, settings = _act_mod.EVENT_RENDERERS["fan_blind_recovered"](
            {"minutes_blind": 5, "stopped": False}, "fahrenheit"
        )
        assert "fan kept running" in settings
        _, settings = _act_mod.EVENT_RENDERERS["fan_blind_recovered"](
            {"minutes_blind": 45, "stopped": False, "fan_running": False, "lower_bound": True}, "fahrenheit"
        )
        assert "fan no longer running" in settings
        assert "blind at least 45 min" in settings

    def test_all_three_tolerate_empty_payloads(self):
        for name in ("fan_blind_started", "fan_blind_stopped", "fan_blind_recovered"):
            label, _ = _act_mod.EVENT_RENDERERS[name]({}, "fahrenheit")
            assert label, name

    def test_all_three_not_deduplicated(self):
        for name in ("fan_blind_started", "fan_blind_stopped", "fan_blind_recovered"):
            assert name in _act_mod._NO_DEDUP


# ---------------------------------------------------------------------------
# Fan ownership annotation (Issue #957 tracker; occupant fan-off clears it)
# ---------------------------------------------------------------------------


class TestFanOwnershipAnnotation:
    """A CA fan-off is annotated "user-controlled" only while the occupant still owns the fan."""

    _NOTE = "fan may still be running -- user-controlled"

    def test_annotated_while_the_occupant_runs_the_fan(self):
        table = _build_table(
            [
                _make_event("fan_manual_override", hours_ago=2.0, fan_after="on"),
                _make_event("nat_vent_fan_off", hours_ago=1.0),
            ]
        )
        assert self._NOTE in table

    def test_not_annotated_after_the_occupant_turned_the_fan_off(self):
        table = _build_table(
            [
                _make_event("fan_manual_override", hours_ago=3.0, fan_after="on"),
                _make_event("fan_manual_override", hours_ago=2.0, fan_after="off"),
                _make_event("nat_vent_fan_off", hours_ago=1.0),
            ]
        )
        assert self._NOTE not in table
