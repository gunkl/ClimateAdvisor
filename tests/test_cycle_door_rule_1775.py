"""Issue #1775: a short door / window opening must not exclude a whole heating cycle.

Openings add up over the cycle window; under 120 s they are ignored, and once the total reaches 120 s the cycle is
cut where that opening began (the earlier part is judged as a normal cycle).
"""

from __future__ import annotations

import pytest

from custom_components.climate_advisor import cycle_model as cm

T0 = 1_760_000_000.0
WIN = cm.FLAG_WINDOWS


def _cycle(run_min: float, opens: list[tuple[float, float]], *, extra_flag: int = 0):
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


def test_door_cut_that_leaves_too_little_is_the_exclusion_code():
    pc, why = _prep(_cycle(480, [(60.0, 600.0)]))
    assert pc is None and why == cm.REASON_WINDOW_FAN  # the door caused it


def test_fan_flag_still_excludes():
    pc, why = _prep(_cycle(480, [], extra_flag=cm.FLAG_FAN))
    assert pc is None and why == cm.REASON_WINDOW_FAN


def test_old_stored_cycle_with_window_flag_whole_run_loads():
    # an old file: the windows flag on every sample after the first minute (no tolerance existed then)
    cyc = _cycle(60, [(60.0, 3600.0 * 2)])
    pc, why = _prep(cyc)
    assert why == cm.REASON_WINDOW_FAN and pc is None
    # a stored cycle with no flags at all is untouched
    pc, why = _prep(_cycle(60, []))
    assert why is None and pc is not None


def test_exactly_120_s_cuts_119_s_does_not():
    pc, why = _prep(_cycle(480, [(100 * 60.0, 120.0)]))
    assert why is None and pc["cut"] == "door_open" and abs(pc["rend"] - pc["ton"] - 100.0) < 1e-9
    pc, why = _prep(_cycle(480, [(100 * 60.0, 119.0)]))
    assert why is None and pc["cut"] == "" and pc["toff"] is not None


def test_two_openings_add_up_to_the_threshold():
    pc, why = _prep(_cycle(480, [(60 * 60.0, 60.0), (90 * 60.0, 60.0)]))
    assert why is None and pc["cut"] == "door_open" and abs(pc["rend"] - pc["ton"] - 90.0) < 1e-9


def test_flag_set_before_the_on_edge_counts_from_the_on_edge():
    cyc = _cycle(480, [(-60.0, 60.0 + 30.0)])  # open 60 s before on, closes 30 s after it
    pc, why = _prep(cyc)
    assert why is None and pc["cut"] == ""  # only 30 s inside the window
    cyc = _cycle(480, [(-60.0, 60.0 + 200.0)])
    pc, why = _prep(cyc)
    assert pc is None and why == cm.REASON_WINDOW_FAN  # cut at the on edge: nothing kept


def test_threshold_crossed_in_the_tail():
    pc, why = _prep(_cycle(60, [((60 + 5) * 60.0, 60.0), ((60 + 25) * 60.0, 60.0)]))
    assert why is None and pc["cut"] == "door_open"
    assert abs(pc["toff"] - pc["ton"] - 60.0) < 1e-9 and max(pc["t"]) - pc["ton"] < 85.0


def test_fan_after_the_cut_is_dropped_with_the_rest():
    cyc = _cycle(480, [(200 * 60.0, 600.0)])
    for s in cyc["samples"]:
        if s[0] - T0 > 300 * 60.0:
            s[2] |= cm.FLAG_FAN  # the fan ran later, after the cut: nothing after the cut is used
    pc, why = _prep(cyc)
    assert why is None and pc["cut"] == "door_open"
    cyc = _cycle(480, [(200 * 60.0, 600.0)])
    for s in cyc["samples"]:
        if s[0] - T0 > 100 * 60.0:
            s[2] |= cm.FLAG_FAN  # the fan before the cut still excludes
    pc, why = _prep(cyc)
    assert pc is None and why == cm.REASON_WINDOW_FAN


def test_earlier_stored_cut_keeps_its_reason_and_cut():
    cyc = _cycle(480, [(300 * 60.0, 600.0)])
    cyc["cut"] = "restart"
    for s in cyc["samples"]:
        if s[0] - T0 >= 100 * 60.0:
            s[2] |= cm.FLAG_GAP_BEFORE
            break
    pc, why = _prep(cyc)
    assert why is None and pc["cut"] == "restart" and abs(pc["rend"] - pc["ton"] - 100.0) < 1e-9
    assert cm.door_cut_time(cyc) is None


@pytest.mark.parametrize("shift", range(12))
def test_recorder_thinning_keeps_a_short_open_end_to_end(shift):
    from custom_components.climate_advisor.cycle_recorder import CycleRecorder

    rec = CycleRecorder(True)
    rec.on_edge(T0, "heat", 60.0, 30.0, 70.0)
    t_open = T0 + 236 * 60.0 + 20.0 * shift + 5.0  # a 5 s opening between two readings
    for i in range(1, 8 * 180 + 1):  # 8 h run, a reading every 20 s (well past the 400 sample cap)
        t = T0 + 20.0 * i
        if t - 20.0 < t_open < t:
            rec.flags(t_open, True, False, False)
            rec.flags(t_open + 5.0, False, False, False)
        rec.reading(t, 60.0 + 0.0002 * i, "sensor.x")
    rec.off_edge(T0 + 8 * 3600.0, 60.0 + 0.0002 * 1440)
    (c,) = rec.tick(T0 + 8 * 3600.0 + 3000.0)
    assert c["thinned"] > 0
    pc, why = _prep(c)
    assert why is None and pc["cut"] == "" and pc["toff"] is not None, (why, pc and pc["cut"])


def test_cycle_values_show_the_door_cut():
    from custom_components.climate_advisor.coordinator import _cycle_values

    v = _cycle_values(_cycle(480, [(200 * 60.0, 600.0)]), 0.1)
    assert v["cut"] == "door_open" and abs(v["minutes"] - 200.0) < 0.1
    assert _cycle_values(_cycle(480, []), 0.1)["cut"] is None


def test_thin_keeps_every_flag_change_stamp():
    from custom_components.climate_advisor.cycle_recorder import CycleRecorder

    rows = [[float(i), 60.0, 1] for i in range(40)]
    rows[11][2] = 1 | WIN  # an open stamp at an odd index
    rows[12][2] = 1 | WIN
    rows[13][2] = 1  # its close stamp, also odd
    c = {"samples": rows, "t_off": None}
    CycleRecorder._thin(c)
    kept = {s[0] for s in c["samples"]}
    assert 11.0 in kept and 13.0 in kept


def _flap(rec, t_start, n, period=3.0, first_open=True):
    """A chattering door sensor: ``n`` changes ``period`` s apart (each with a reading), starting at ``t_start``."""
    open_ = first_open
    for k in range(n):
        t = t_start + k * period
        rec.flags(t, open_, False, False)
        rec.reading(t + 0.5, 60.0 + 0.00001 * k, "sensor.x")
        open_ = not open_


def test_chattering_door_keeps_the_cycle_bounded_and_the_cut_right():
    from custom_components.climate_advisor.cycle_recorder import CycleRecorder

    cap = 400
    rec = CycleRecorder(True)
    rec.on_edge(T0, "heat", 60.0, 30.0, 70.0)
    for i in range(1, 60 * 3 + 1):  # 60 min of 20 s readings
        rec.reading(T0 + 20.0 * i, 60.0 + 0.0002 * i, "sensor.x")
    t_flap = T0 + 60 * 60.0 + 7.0
    # a short opening first (under the tolerance), then the sensor chatters for the rest of the 8 h run
    rec.flags(t_flap - 100.0, True, False, False)
    rec.flags(t_flap - 95.0, False, False, False)
    _flap(rec, t_flap, 9000)  # ~7.5 h of changes every 3 s
    (open_cycle,) = rec._open.values()
    assert len(open_cycle["samples"]) <= 2 * cap
    rec.off_edge(T0 + 8 * 3600.0, 62.0)
    (c,) = rec.tick(T0 + 8 * 3600.0 + 3000.0)
    assert len(c["samples"]) <= 2 * cap and "_thin_at" not in c
    pc, why = _prep(c)
    assert why is None and pc["cut"] == "door_open"
    # openings of 3 s every 6 s reach 120 s after about 4 minutes of chatter (40 openings): the cut is there, not later
    assert 63.5 <= pc["rend"] - pc["ton"] <= 64.5
