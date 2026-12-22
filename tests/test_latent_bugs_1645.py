"""Three latent bugs the strict-typing review of #1645 found (none caused by typing).

Occupant view:
- After a restart shortly before the overnight pre-cool, the pre-cool still runs (it used to crash and be lost).
- The debug status page does not break if a promise check has no label.
- Resetting the learned thermal model while Climate Advisor is saving does not interrupt that update.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from unittest.mock import patch

import pytest

from custom_components.climate_advisor import automation as automation_mod
from custom_components.climate_advisor import coordinator as coordinator_mod
from custom_components.climate_advisor.const import OCCUPANCY_HOME
from custom_components.climate_advisor.invariant_watchdog import PROMISES
from tests.test_pre_cool import _make_classification, _make_engine
from tests.test_promise_summary import _coord, _stats
from tests.test_swing_hysteresis_1234 import _T0, _past, _Rig, _settled

# Issue #1982: the pre-cool tests run at 02:30 on the household's clock (Home Assistant's zone), in every zone.
pytestmark = pytest.mark.tz_sensitive

# ---------------------------------------------------------------------------
# 1. Pre-cool after a restart: the engine has no classification yet, the coordinator does
# ---------------------------------------------------------------------------


@pytest.fixture
def _night(monkeypatch):
    """02:30 on the household's clock, inside the sleep window where the real overnight trigger lands."""
    from custom_components.climate_advisor import automation

    at = datetime(2026, 7, 2, 2, 30, tzinfo=automation.dt_util.DEFAULT_TIME_ZONE)  # Issue #1982: HA's zone
    monkeypatch.setattr(automation.dt_util, "now", lambda *a, **k: at)


def _restart_engine():
    engine = _make_engine({"sleep_cool": 78.0, "comfort_heat": 70.0})
    emitted: list[tuple] = []
    engine._emit_event_callback = lambda e, d: emitted.append((e, d))
    engine.set_occupancy_mode(OCCUPANCY_HOME)
    assert engine._current_classification is None  # apply_classification() is skipped by the start-up coalesce
    return engine, emitted


def test_pre_cool_inside_the_restart_coalesce_uses_the_callers_classification(_night):
    engine, emitted = _restart_engine()
    result = asyncio.run(
        engine.handle_pre_cool(76.5, False, modifier=-3.0, classification=_make_classification(setback_modifier=-3.0))
    )
    assert result.code == "applied", result
    applied = [d for e, d in emitted if e == "pre_cool_applied"]
    assert len(applied) == 1 and applied[0]["target"] == pytest.approx(75.0)
    assert engine._pre_cool_band_in_force is not None


def test_engine_classification_wins_over_the_callers(_night):
    """The engine and the caller hold different plans (heat vs cool day); the band is selected from the engine's."""
    engine, emitted = _restart_engine()
    engine.config.update({"sleep_heat": 60.0, "sleep_cool": 78.0})
    engine._current_classification = _make_classification(hvac_mode="heat", setback_modifier=-3.0)
    seen = []
    real = automation_mod.select_comfort_band

    def spy(classification, *a, **k):
        seen.append(classification)
        return real(classification, *a, **k)

    with patch.object(automation_mod, "select_comfort_band", spy):
        result = asyncio.run(
            engine.handle_pre_cool(76.5, False, modifier=-3.0, classification=_make_classification(hvac_mode="cool"))
        )
    assert result.code == "applied", result
    assert seen and seen[0] is engine._current_classification
    assert seen[0].hvac_mode == "heat"


def test_without_any_classification_the_engine_still_judges_not_eligible():
    engine, _ = _restart_engine()
    assert asyncio.run(engine.handle_pre_cool(76.5, False)).code == "skipped_not_eligible"


def test_the_coordinator_hands_its_own_classification_to_the_engine():
    from tests.test_pre_cool_midnight_1378 import _DEC, _HOT, _at, _c, _coord, _fire

    coord = _coord(_c(95, 75, today_low=70), now=_at(_HOT, 2, 30))
    coord._pre_cool_decided = _DEC
    handle = _fire(coord, _at(_HOT, 2, 30))
    handle.assert_awaited_once()
    assert handle.await_args.kwargs["classification"] is coord._current_classification


# ---------------------------------------------------------------------------
# 2. Promise label
# ---------------------------------------------------------------------------


def test_every_promise_has_a_label_key():
    assert {p.key for p in PROMISES} <= set(coordinator_mod._PROMISE_LABEL_KEYS)


def test_unmapped_promise_falls_back_to_the_generic_label():
    coord = _coord(_stats())
    labels = {k: v for k, v in coordinator_mod._PROMISE_LABEL_KEYS.items() if k != "settling_flip"}
    with patch.object(coordinator_mod, "_PROMISE_LABEL_KEYS", labels):
        summary = coord._promise_summary()
    row = next(r for r in summary["promises"] if r["promise"] == "settling_flip")
    assert row["label"].endswith("settling flip"), row
    assert row["label_msg"]["params"]["promise"] == "settling flip"


# ---------------------------------------------------------------------------
# 3. Thermal cache reset while the swing sample is being saved
# ---------------------------------------------------------------------------


def test_thermal_model_reset_during_the_swing_save_does_not_break_the_update(tmp_path, caplog):
    """The guarded INFO log is the last statement of ``_close_swing_cycle``; the checks below prove the sample was
    still recorded and saved, and the handler (whose own try/except would log a warning) completed."""
    rig = _Rig(tmp_path, "heat", source="sensor")
    sp = 69.0
    _settled(rig, sp)
    learning = rig.coord.learning
    real_save = learning.save_state

    saves: list[int] = []

    def save_then_reset() -> None:
        saves.append(1)
        real_save()
        learning._state.thermal_model_cache = None  # learning.reset("thermal_model") landing during the await

    learning.save_state = save_then_reset
    with caplog.at_level(logging.INFO):
        rig.cycle(_T0, sp=sp, on_indoor=_past("heat", sp, 1.36), off_indoor=_past("heat", sp, -0.18))
    assert "Swing sampling edge handling failed" not in caplog.text
    assert "Swing sample accepted" in caplog.text
    assert "n=unknown" in caplog.text
    assert saves  # the save ran (the reset landed inside it)
