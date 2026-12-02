"""Issue #1775: a short door / window opening must not exclude a whole heating cycle.

Openings add up over the cycle window; under 120 s they are ignored, and once the total reaches 120 s the cycle is
cut where that opening began (the earlier part is judged as a normal cycle).
"""

from __future__ import annotations

from custom_components.climate_advisor import cycle_model as cm

T0 = 1_760_000_000.0
WIN = cm.FLAG_WINDOWS


def _cycle(run_min: float, opens: list[tuple[float, float]], *, extra_flag: int = 0, flags_on_old: bool = False):
    """Heating cycle on at T0, off at ``run_min``, 45 min tail; ``opens`` = (start_s, length_s) after the on edge.

    A flag change is stamped as an extra sample at the change time (as the recorder does)."""
    temp = lambda m: round(60.0 + 0.1 * min(m, run_min) - 0.01 * max(0.0, m - run_min), 2)  # noqa: E731
    times = {float(m * 60) for m in range(-1, int(run_min + 45) + 1)}
    for a, ln in opens:
        times |= {a, a + ln}
    rows = []
    for t in sorted(times):
        m = t / 60.0
        if m > run_min + 45:
            continue
        on = any(a <= t < a + ln for a, ln in opens)
        f = (1 if 0 <= m < run_min else 0) | (WIN if on else 0) | extra_flag
        rows.append([T0 + t, temp(m), f])
    return {
        "id": "heat-1",
        "mode": "heat",
        "t_on": T0,
        "t_off": T0 + run_min * 60.0,
        "cut": None,
        "res": 0.1,
        "samples": rows,
        "outdoor": [[T0, 30.0]],
    }


def _prep(cyc):
    return cm._prepare(cyc, 0.1, [])


def test_five_second_open_mid_run_is_eligible():
    pc, why = _prep(_cycle(480, [(240 * 60.0, 5.0)]))
    assert why is None and pc is not None
    assert abs(pc["toff"] - pc["ton"] - 480.0) < 1e-9 and pc["cut"] == ""


def test_three_fifty_second_opens_cut_at_third_start():
    opens = [(60 * 60.0, 50.0), (120 * 60.0, 50.0), (180 * 60.0, 50.0)]
    pc, why = _prep(_cycle(480, opens))
    assert why is None and pc is not None
    assert pc["cut"] == "door_open"
    assert pc["toff"] is None and abs(pc["rend"] - pc["ton"] - 180.0) < 1e-9
    assert max(pc["t"]) - pc["ton"] < 180.0


def test_ten_minute_open_at_200_cuts_at_200():
    pc, why = _prep(_cycle(480, [(200 * 60.0, 600.0)]))
    assert why is None and pc is not None
    assert abs(pc["rend"] - pc["ton"] - 200.0) < 1e-9 and pc["toff"] is None
    assert 190.0 < max(pc["t"]) - pc["ton"] < 200.0


def test_open_in_coast_tail_shortens_tail():
    pc, why = _prep(_cycle(60, [((60 + 20) * 60.0, 300.0)]))
    assert why is None and pc is not None
    assert abs(pc["toff"] - pc["ton"] - 60.0) < 1e-9 and pc["cut"] == "door_open"
    assert max(pc["t"]) - pc["ton"] < 80.0


def test_short_kept_part_is_too_short():
    pc, why = _prep(_cycle(480, [(60.0, 600.0)]))
    assert pc is None and why == cm.REASON_TOO_SHORT


def test_fan_flag_still_excludes():
    pc, why = _prep(_cycle(480, [], extra_flag=cm.FLAG_FAN))
    assert pc is None and why == cm.REASON_WINDOW_FAN


def test_old_stored_cycle_with_window_flag_whole_run_loads():
    # an old file: the windows flag on every sample after the first minute (no tolerance existed then)
    cyc = _cycle(60, [(60.0, 3600.0 * 2)])
    pc, why = _prep(cyc)
    assert why == cm.REASON_TOO_SHORT and pc is None
    # a stored cycle with no flags at all is untouched
    pc, why = _prep(_cycle(60, []))
    assert why is None and pc is not None
