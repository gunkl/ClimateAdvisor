"""The radiator / underfloor model as a selectable prediction engine (Issue #1775, phase 3).

Occupant view: a home that says it heats with radiators or underfloor heating can pick the "Radiator /
underfloor model" as its prediction engine (Settings -> Prediction engine) or as the comparison line. Then it drives
v4 drives (pre-heat timing, ceiling guard, window-close time, setback depth, the Status chart's main line and the Next
24 hours plan). It is never offered to, or picked for, a forced-air home; while it is still learning the decisions use
their default behaviour exactly as for v4 (never the other engine) and the chart shows the schedule estimate; switching
the heating system back to forced air falls back to the default engine without losing the stored choice.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.climate_advisor import emitter_shadow
from custom_components.climate_advisor import prediction_engines as pe
from custom_components.climate_advisor import predictor_emitter as pem
from custom_components.climate_advisor import predictor_v4 as p4
from custom_components.climate_advisor.const import EMITTER_ENGINE_LABEL, ENGINE_EMITTER
from tests.test_emitter_shadow_1775 import fitted  # noqa: F401  (the module-scoped fitted model fixture)
from tests.test_v4_shadow_wiring import _START, _bands, _build, _hourly, _seed_cycle_inputs
from tests.test_v4_shadow_wiring import fake as fake  # noqa: PLC0414  (v4 predictor stub for the display cycle)
from tools.sim_harness._loop import run_coro
from tools.sim_harness.scenario_model import v4_model_from_spec

RADIATORS = {"heating_system": "radiators"}
UNDERFLOOR = {"heating_system": "underfloor"}
FORCED_AIR = {"heating_system": "forced_air"}


@pytest.fixture(autouse=True)
def _fresh_warnings() -> Any:
    pe._warned.clear()
    yield
    pe._warned.clear()


# ---------------------------------------------------------------------------------------------------- registry
def test_the_engine_is_registered_with_the_contract_and_its_label() -> None:
    engine = pe.ENGINES["emitter"]
    assert isinstance(engine, pe.PredictionEngine)
    assert engine.id == ENGINE_EMITTER == pem.EMITTER_ENGINE_ID == "emitter"
    assert engine.label == EMITTER_ENGINE_LABEL == pem.EMITTER_ENGINE_LABEL == "Radiator / underfloor model"
    assert engine.state_file == "climate_advisor_emitter_model.json"
    assert engine.archive_file == "climate_advisor_emitter_archive.json"
    assert pe.control_capable(engine)


@pytest.mark.parametrize(
    ("config", "offered"),
    [
        (RADIATORS, True),
        (UNDERFLOOR, True),
        (FORCED_AIR, False),
        ({}, False),  # an entry from before the option is forced air
        ({"heating_system": "heat_pump_of_the_future"}, False),
        (None, False),
    ],
)
def test_the_engine_is_offered_only_for_radiators_and_underfloor(config: dict | None, offered: bool) -> None:
    ids = [i for i, _ in pe.options(False, config)]
    assert ("emitter" in ids) is offered
    assert ids[:2] == ["v3", "v4"]
    assert ("emitter" in [i for i, _ in pe.options(True, config)]) is offered
    assert pe.options(True, config)[0] == ("none", "None")
    # the same rule validates what the options form submits
    assert pe.validate("emitter", "none", config) is (None if offered else "unknown_engine")
    assert pe.validate("v4", "emitter", config) is (None if offered else "unknown_engine")
    assert pe.validate("v4", "v3", config) is None


def test_primary_and_comparison_must_still_differ() -> None:
    assert pe.validate("emitter", "emitter", RADIATORS) == "shadow_same_as_primary"
    assert pe.validate("emitter", "v4", RADIATORS) is None
    assert pe.validate("v4", "emitter", RADIATORS) is None
    assert pe.validate("emitter", "none", RADIATORS) is None
    assert pe.validate("bogus", "none", RADIATORS) == "unknown_engine"


def test_a_stored_emitter_choice_reads_as_the_default_on_forced_air_and_is_never_rewritten(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = {"primary_engine": "emitter", "shadow_engine": "emitter", "heating_system": "forced_air"}
    snapshot = dict(config)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            assert pe.primary_id(config) == "v4"
            assert pe.shadow_id(config) == "none"
            assert pe.running_ids(config) == ["v4"]
    assert config == snapshot, "the stored choice is kept so switching back restores it"
    assert len([r for r in caplog.records if "not available" in r.getMessage()]) == 2, "one warning per bad value"
    # switched back: the choice is restored
    config["heating_system"] = "underfloor"
    assert pe.primary_id(config) == "emitter"
    assert pe.running_ids(config) == ["emitter"]
    config["shadow_engine"] = "v4"
    assert pe.running_ids(config) == ["emitter", "v4"]


def test_a_comparison_emitter_with_the_default_primary_runs_both_only_for_radiators() -> None:
    cfg = {"primary_engine": "v4", "shadow_engine": "emitter"}
    assert pe.running_ids({**cfg, **RADIATORS}) == ["v4", "emitter"]
    assert pe.running_ids({**cfg, **FORCED_AIR}) == ["v4"]


def test_the_primary_that_fell_back_to_v4_does_not_double_as_its_own_comparison() -> None:
    config = {"primary_engine": "emitter", "shadow_engine": "v4", "heating_system": "forced_air"}
    assert (pe.primary_id(config), pe.shadow_id(config)) == ("v4", "none")


def test_the_display_catalogue_leaves_the_engine_out_for_forced_air() -> None:
    src = SimpleNamespace(emitter=SimpleNamespace(store=SimpleNamespace(model=None), fit_running=False))
    fa = pe.engine_state(src, {"primary_engine": "emitter", **FORCED_AIR})
    assert [e["id"] for e in fa["engines"]] == ["v3", "v4"] and fa["primary"] == "v4"
    rad = pe.engine_state(src, {"primary_engine": "emitter", **RADIATORS})
    assert [e["id"] for e in rad["engines"]] == ["v3", "v4", "emitter"] and rad["primary"] == "emitter"


# ------------------------------------------------------------------------------- learning gate (v4's pattern)
def test_while_the_model_is_learning_the_decisions_read_the_defaults_and_the_chart_the_schedule_estimate() -> None:
    cfg = {"primary_engine": "emitter", **RADIATORS}
    for model in (None, {"schema_version": 1, "confidence": "none"}):
        src = SimpleNamespace(
            emitter=SimpleNamespace(store=SimpleNamespace(model=model), fit_running=False),
            v4=SimpleNamespace(
                store=SimpleNamespace(v4_model={"confidence": "ok", "primary": "x"})
            ),  # a fitted v4 must NOT stand in
        )
        state = pe.engine_state(src, cfg)
        assert state["fallback"] is True and state["primary_state"] == "learning"
        assert state["control"]["source"] == "defaults" and state["control"]["ready"] is False
        assert "Radiator / underfloor model" in state["control"]["text"]
        assert "schedule estimate" in state["text"]
        assert pe.control_ready(src, cfg) is False
        blank = pe.control_model(src, cfg, {"k_active_heat": 2.0, "swing_heat_f": 1.0})
        assert blank["k_active_heat"] is None and blank["confidence"] == "none" and blank["swing_heat_f"] == 1.0
        assert pe.control_path(src, cfg, _START) is None
        assert pe.control_stepper(src, cfg) is None
    src.emitter.fit_running = True
    assert "is fitting from your history" in pe.engine_state(src, cfg)["text"]


def test_a_fitted_model_is_usable_at_low_and_ok_as_v4s_is(fitted: dict[str, Any]) -> None:  # noqa: F811
    for grade, usable in (("low", True), ("ok", True), ("none", False)):
        src = SimpleNamespace(
            emitter=SimpleNamespace(store=SimpleNamespace(model={**fitted["model"], "confidence": grade}))
        )
        assert pe.usable(pe.ENGINES["emitter"], src) is usable


# ---------------------------------------------------------------------------------- control model and stepper
def test_control_model_lays_the_emitters_rate_scalars_over_the_v3_model(fitted: dict[str, Any]) -> None:  # noqa: F811
    model = fitted["model"]
    src = SimpleNamespace(emitter=SimpleNamespace(store=SimpleNamespace(model=model)))
    cfg = {"primary_engine": "emitter", **RADIATORS}
    base = {"confidence": "none", "swing_heat_f": 1.25, "k_active_heat": 9.0}
    out = pe.control_model(src, cfg, base)
    em = pem.from_dict(model)
    assert em is not None
    rates = pem.control_rates(em)
    assert out["k_passive"] == pytest.approx(-min(max(em.house["a_o"], 0.001), 0.5))
    assert out["k_active_heat"] == rates["k_active_heat"] != 9.0 and out["k_active_heat"] > 0
    assert out["swing_heat_f"] == 1.25, "v3's own observations stay"
    assert out["confidence"] in ("low", "medium")
    assert set(rates) >= {"k_active_heat", "k_active_cool", "k_passive", "confidence", "k_vent_window"}


def test_the_emitters_control_rates_are_v4s_arithmetic_on_the_emitters_house() -> None:
    """Parity, not emitter-aware control: v4's scalars from the emitter's own nine house parameters."""
    spec = {"confidence": "ok", "house": {"a_o": 0.06, "q_h": 10.0, "q_c": 11.0, "c_hm": 0.6, "c_mh": 0.2}}
    v4_rates = p4.control_rates(p4.from_dict(v4_model_from_spec(spec)))
    house = {k: float(v) for k, v in p4.from_dict(v4_model_from_spec(spec)).house.items()}  # type: ignore[union-attr]
    emitter = pem.EmitterModel(
        schema_version=pem.EMITTER_SCHEMA_VERSION,
        fitted_at="2026-01-01T00:00:00+00:00",
        primary="_ca",
        house={**house, "tau_e": 1.5},  # the lag is not used by the rate decisions in phase 3
        thermostat=p4.from_dict(v4_model_from_spec(spec)).thermostat,  # type: ignore[union-attr]
        forecast=p4.from_dict(v4_model_from_spec(spec)).forecast,  # type: ignore[union-attr]
        fit={},
        confidence="ok",
    )
    assert pem.control_rates(emitter) == v4_rates
    assert pem.control_rates(pem.EmitterModel(**{**emitter.__dict__, "confidence": "none"})) == {}


def test_the_house_stepper_of_an_emitter_primary_is_its_own_house(fitted: dict[str, Any]) -> None:  # noqa: F811
    src = SimpleNamespace(emitter=SimpleNamespace(store=SimpleNamespace(model=fitted["model"])))
    stepper = pe.control_stepper(src, {"primary_engine": "emitter", **RADIATORS})
    assert stepper is not None
    em = pem.from_dict(fitted["model"])
    assert em is not None
    assert stepper.heat_gain == pytest.approx(max(em.house["q_h"], 0.0))
    h, m = stepper.step(68.0, 68.0, 30.0, 0.0, 0.0, 12.0)
    assert h < 68.0, "equipment off, cold outside: the room drifts down"
    assert pe.control_stepper(src, {"primary_engine": "emitter", **FORCED_AIR}) is None


def test_the_control_path_is_this_cycles_or_none() -> None:
    now = _START
    fut = {
        "at": now.isoformat(),
        "predictions": {"_ca": [(now + timedelta(minutes=15 * k), 70.0 - k) for k in range(1, 4)]},
    }
    src = SimpleNamespace(emitter=SimpleNamespace(control_future=fut))
    engine = pe.ENGINES["emitter"]
    assert len(engine.control_path(src, now)["_ca"]) == 3  # type: ignore[attr-defined]
    assert engine.control_path(src, now + timedelta(minutes=50)) == {}  # type: ignore[attr-defined]
    assert engine.control_path(SimpleNamespace(emitter=SimpleNamespace(control_future=None)), now) == {}  # type: ignore[attr-defined]


def test_the_display_path_and_the_archive_come_from_the_emitters_own_state() -> None:
    now = _START
    curve = [(now + timedelta(minutes=15 * k), 66.0 + k) for k in range(1, 5)]
    archive = SimpleNamespace(
        series=lambda sensor, lead, start, end: {1800: 66.5} if (sensor, lead) == ("_ca", "4h") else {}
    )
    src = SimpleNamespace(
        emitter=SimpleNamespace(last_future={"at": now.isoformat(), "predictions": {"_ca": curve}}, archive=archive)
    )
    engine = pe.ENGINES["emitter"]
    assert pe.primary_path(engine.future_path(src)) == curve
    assert engine.past(src, "_ca", "4h", 0.0, 9999.0) == {1800: 66.5}
    assert engine.past(SimpleNamespace(), "_ca", "4h", 0.0, 9999.0) == {}
    assert engine.future_path(SimpleNamespace()) == {}


# --------------------------------------------------------------------------- the engine contract (fit / predict)
def test_the_engine_fits_and_predicts_through_the_registry_contract(fitted: dict[str, Any]) -> None:  # noqa: F811
    from tests.test_predictor_emitter import TZ

    engine = pe.ENGINES["emitter"]
    model = engine.fit(  # type: ignore[attr-defined]
        {
            "chart_entries": fitted["rows"], "snapshots_fn": lambda *_a, **_k: [], "tz": TZ, "now": fitted["now"],
            "heating_system": "radiators", "train_days": 30.0,
        }
    )  # fmt: skip
    assert model["primary"] == "_ca" and engine.confidence(model) in ("low", "ok")
    start = fitted["now"].astimezone(TZ).replace(hour=20, minute=0, second=0, microsecond=0)
    fields = {
        "outdoor_f": 35.0, "forecast_outdoor_f": 35.0, "hvac_action": "idle", "fan_running": False,
        "windows_open": False, "heat_sp_f": 66.0, "cool_sp_f": None,
    }  # fmt: skip
    plan = dict(
        now=start, tz=TZ, reading=65.0, mass_f=None, emitter_f=None, steps=1, sample_fields=fields,
        inputs=_inputs(start, 24),
    )  # fmt: skip
    out = engine.predict(model, 2.0, plan)
    assert list(out) == ["_ca"] and 0 < len(out["_ca"]) <= 9, "cut at the horizon (2 h of 15-minute points + the first)"
    assert len(engine.predict(model, 5.0, plan)["_ca"]) > 9
    assert engine.predict({**model, "confidence": "none"}, 2.0, plan) == {}, "still learning: nothing predicted"


def test_the_engine_skips_an_empty_curve_and_keeps_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    now = _START
    curve = [(now + timedelta(minutes=15 * k), 66.0) for k in range(1, 6)]
    monkeypatch.setattr(emitter_shadow, "run_cycle", lambda **_kw: ({"empty": [], "_ca": curve}, None, None))
    out = pe.ENGINES["emitter"].predict({}, 0.5, {})
    assert list(out) == ["_ca"] and len(out["_ca"]) == 3


def test_the_models_one_line_is_copied_to_the_reading_climate_advisor_uses() -> None:
    now = _START
    curve = [(now + timedelta(minutes=15), 66.0)]
    engine = pe.ENGINES["emitter"]
    src = SimpleNamespace(emitter=SimpleNamespace(last_future={"predictions": {"_ca_node": curve, "none": []}}))
    paths = engine.future_path(src)
    assert paths == {"_ca_node": curve, "_ca": curve} and paths["_ca"] is not curve
    own = SimpleNamespace(emitter=SimpleNamespace(last_future={"predictions": {"_ca": curve}}))
    assert list(engine.future_path(own)) == ["_ca"]
    assert engine.future_path(SimpleNamespace(emitter=SimpleNamespace(last_future={"predictions": "bad"}))) == {}


def test_control_model_of_a_missing_or_unreadable_state_is_the_base_model_and_the_rates_are_cached(
    fitted: dict[str, Any],  # noqa: F811
) -> None:
    engine = pe.ENGINES["emitter"]
    base = {"k_active_heat": 2.0}
    assert engine.control_model(None, base) == base and engine.control_model("junk", None) == {}  # type: ignore[attr-defined]
    assert engine.control_model({"schema_version": 999}, base)["k_active_heat"] == 2.0  # type: ignore[attr-defined]
    first = engine.control_model(fitted["model"], base)  # type: ignore[attr-defined]
    cached = engine._rates_cache  # type: ignore[attr-defined]
    assert engine.control_model(fitted["model"], base) == first  # type: ignore[attr-defined]
    assert engine._rates_cache is cached, "the same fit reads the cached scalars"  # type: ignore[attr-defined]


# ------------------------------------------------------------------------------------------- sleep loop parity
class _Raise(p4.SleepLoop):
    """A remote loop that lifts the heat setpoint by 3 F in the sleep window and records what it was asked."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def setpoints(
        self, *, in_window: bool, target_f: float, heat_sp: float | None, cool_sp: float | None, running: int
    ):
        self.calls.append({"in_window": in_window, "target_f": target_f, "running": running})
        if in_window and heat_sp is not None:
            return heat_sp + 3.0, cool_sp
        return heat_sp, cool_sp


def _model(fitted: dict[str, Any]) -> pem.EmitterModel:  # noqa: F811
    model = pem.from_dict(fitted["model"])
    assert model is not None
    return model


def _inputs(start, n: int = 64):  # 16 h of 15-minute steps from `start` (local evening into the night)
    return [
        p4.V4Input(ts=start + timedelta(minutes=15 * (i + 1)), outdoor_f=35.0, heat_sp_f=66.0, cool_sp_f=None)
        for i in range(n)
    ]


def _predict(model: pem.EmitterModel, fitted: dict[str, Any], **kw: Any):  # noqa: F811
    from tests.test_predictor_emitter import TZ

    start = fitted["now"].astimezone(TZ).replace(hour=20, minute=0, second=0, microsecond=0)
    return pem.predict(model, now=start, reading=64.0, mass_f=None, emitter_f=None, inputs=_inputs(start), tz=TZ, **kw)


def test_a_loop_that_changes_nothing_reproduces_the_plain_forecast(fitted: dict[str, Any]) -> None:  # noqa: F811
    model = _model(fitted)
    plain = _predict(model, fitted)
    noop = _predict(model, fitted, ca_sleep_time="22:00", ca_wake_time="06:00", sleep_loop=p4.SleepLoop())
    assert plain is not None and noop is not None
    assert [v for _t, v in noop] == pytest.approx([v for _t, v in plain], abs=1e-9)


def test_the_sleep_loop_moves_the_forecast_only_inside_the_sleep_window(fitted: dict[str, Any]) -> None:  # noqa: F811
    model = _model(fitted)
    plain = _predict(model, fitted)
    loop = _Raise()
    looped = _predict(model, fitted, ca_sleep_time="22:00", ca_wake_time="06:00", sleep_loop=loop)
    assert plain is not None and looped is not None
    assert (
        len(loop.calls) == 64
        and any(c["in_window"] for c in loop.calls)
        and not all(c["in_window"] for c in loop.calls)
    )
    # before bedtime the paths are the same; once the loop lifts the setpoint the room is predicted warmer
    first_window = next(i for i, c in enumerate(loop.calls) if c["in_window"])
    assert [v for _t, v in looped[:first_window]] == pytest.approx([v for _t, v in plain[:first_window]], abs=1e-9)
    assert max(v for _t, v in looped) > max(v for _t, v in plain) + 0.3
    # the loop is told the room's own predicted reading (the model has no sleep node) and the run in progress
    assert loop.calls[0]["target_f"] == pytest.approx(64.0)
    assert loop.calls[1]["target_f"] == pytest.approx(plain[0][1], abs=1e-9)


def test_no_sleep_window_or_no_loop_means_no_emulation(fitted: dict[str, Any]) -> None:  # noqa: F811
    model = _model(fitted)
    plain = _predict(model, fitted)
    loop = _Raise()
    same = _predict(model, fitted, sleep_loop=loop)  # no window configured: never in the window
    assert same == plain and not loop.calls
    assert _predict(model, fitted, ca_sleep_time="22:00", ca_wake_time="06:00") == plain  # no loop given


def test_the_loop_carries_the_emitter_state_through_the_steps(fitted: dict[str, Any]) -> None:  # noqa: F811
    """A run that is going when the window opens keeps releasing stored emitter heat (E carried step to step)."""
    model = _model(fitted)
    from tests.test_predictor_emitter import TZ

    start = fitted["now"].astimezone(TZ).replace(hour=21, minute=30, second=0, microsecond=0)
    kw = dict(now=start, reading=62.0, mass_f=None, inputs=_inputs(start, 24), tz=TZ, hvac_action_now="heating")
    cold = pem.predict(model, emitter_f=0.0, ca_sleep_time="22:00", ca_wake_time="06:00", sleep_loop=_Raise(), **kw)
    hot = pem.predict(
        model, emitter_f=model.house["q_h"], ca_sleep_time="22:00", ca_wake_time="06:00", sleep_loop=_Raise(), **kw
    )
    assert cold is not None and hot is not None
    assert hot[4][1] > cold[4][1], "a charged emitter warms the room more than a cold one, inside the loop too"


def test_a_cooling_run_is_carried_through_the_loop_steps_like_a_heating_one(fitted: dict[str, Any]) -> None:  # noqa: F811
    """A hot night with the cool setpoint far below the room: the run in progress is cooling step after step, so
    the loop is told ``running=-1`` and the result equals the plain rollout when the loop changes nothing."""
    from tests.test_predictor_emitter import TZ

    model = _model(fitted)
    start = fitted["now"].astimezone(TZ).replace(hour=21, minute=0, second=0, microsecond=0)
    hot = [
        p4.V4Input(ts=start + timedelta(minutes=15 * (i + 1)), outdoor_f=98.0, heat_sp_f=None, cool_sp_f=60.0)
        for i in range(24)
    ]
    kw = dict(now=start, reading=85.0, mass_f=None, emitter_f=0.0, inputs=hot, tz=TZ, hvac_action_now="cooling")
    window = dict(ca_sleep_time="22:00", ca_wake_time="06:00")
    loop = _Raise()
    looped = pem.predict(model, sleep_loop=loop, run_elapsed_min=30.0, **window, **kw)
    plain = pem.predict(model, run_elapsed_min=30.0, **kw)
    assert looped is not None and plain is not None
    assert any(c["running"] == -1 for c in loop.calls), "the cooling run carries from step to step"
    assert looped[-1][1] < looped[0][1], "cooling pulls the room down"
    same = pem.predict(model, sleep_loop=p4.SleepLoop(), run_elapsed_min=30.0, **window, **kw)
    assert same is not None and [v for _t, v in same] == pytest.approx([v for _t, v in plain], abs=1e-9)


def test_the_baseline_has_no_setpoints_and_no_loop(fitted: dict[str, Any]) -> None:  # noqa: F811
    from tests.test_predictor_emitter import TZ

    start = fitted["now"].astimezone(TZ).replace(hour=20, minute=0, second=0, microsecond=0)
    fields = {
        "outdoor_f": 35.0, "forecast_outdoor_f": 35.0, "hvac_action": "heating", "fan_running": False,
        "windows_open": False, "heat_sp_f": 66.0, "cool_sp_f": None,
    }  # fmt: skip
    loop = _Raise()
    common = dict(
        model_dict=fitted["model"], now=start, tz=TZ, reading=60.0, mass_f=None, emitter_f=None, steps=1,
        sample_fields=fields, inputs=_inputs(start, 24), hvac_action_now="heating", run_elapsed_min=10.0,
    )  # fmt: skip
    plan, _m, _e = emitter_shadow.run_cycle(**common)  # type: ignore[arg-type]
    base, _m2, _e2 = emitter_shadow.run_cycle(
        **common, baseline=True, ca_sleep_time="22:00", ca_wake_time="06:00", sleep_loop=loop
    )  # type: ignore[arg-type]
    assert plan is not None and base is not None and not loop.calls, "the baseline never uses the loop"
    p, b = next(iter(plan.values())), next(iter(base.values()))
    # the plan holds the room at its 66 F setpoint; the house on its own (35 F outside, nothing heating) just falls
    assert max(v for _t, v in p) > 63.0 and b[-1][1] < p[-1][1] - 1.0
    assert b[-1][1] < 60.0


# ------------------------------------------------------------------------------------------- the coordinator
def _ready(coord, scheduler, fitted: dict[str, Any], *, primary: str = "emitter", system: str = "radiators") -> None:  # noqa: F811
    now = scheduler.now()
    coord.config.update({"primary_engine": primary, "shadow_engine": "none", "heating_system": system})
    coord.weather.hourly = _hourly(now, base=55.0)
    coord._target_band_schedule = _bands(now)
    coord.emitter.store.model = fitted["model"] if fitted else None


def _refresh(coord, scheduler) -> None:
    with scheduler.installed():
        run_coro(coord.predictions.refresh_control_prediction())


def test_an_emitter_primary_with_a_fit_feeds_the_decisions_its_own_path(
    fitted: dict[str, Any],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord, _hass, scheduler = _build()
    _ready(coord, scheduler, fitted)
    coord.predictions.last_predicted_indoor = [
        {"ts": scheduler.now().isoformat(), "temp": 12.3}
    ]  # v3's curve must not leak
    with caplog.at_level(logging.INFO):
        _refresh(coord, scheduler)
    path = coord.predictions.control_predicted_indoor()
    assert path and path is coord.predictions.control_path and all(set(e) == {"ts", "temp"} for e in path)
    assert all(50.0 < e["temp"] < 90.0 for e in path)
    with scheduler.installed():
        grid = coord.predictions._control_grid()
    assert {e["ts"] for e in path} <= {g.isoformat() for g in grid}
    assert coord.emitter.control_future is not None and coord.v4.control_future is None, "v4 did not run"
    model = coord.predictions.control_thermal_model({"confidence": "none"})
    assert model["confidence"] in ("low", "medium") and model["k_active_heat"] > 0
    assert "Decisions now use prediction engine emitter (was: startup)" in caplog.text
    assert (
        coord.predictions.primary_engine_id() == "emitter"
        and coord.predictions.engine_running("emitter")
        and not coord.predictions.engine_running("v4")
    )
    assert path[-1]["temp"] < path[0]["temp"]


def test_the_decisions_path_is_the_no_thermostat_baseline_that_can_leave_the_band(
    fitted: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``EmitterLive.control_cycle`` must ask for the BASELINE (the house on its own), as v4's does: the ceiling
    guard and the nat-vent plan ask "when does the house leave the band by itself?", which a held path never answers."""
    coord, _hass, scheduler = _build()
    _ready(coord, scheduler, fitted)
    coord.weather.hourly = _hourly(scheduler.now(), base=0.0)  # a cold day: the house sinks fast on its own
    seen: dict[str, Any] = {}
    real = emitter_shadow.run_cycle

    def spy(**kw: Any) -> Any:
        seen.update(kw)
        return real(**kw)

    monkeypatch.setattr(emitter_shadow, "run_cycle", spy)
    _refresh(coord, scheduler)
    assert seen["baseline"] is True, "the control cycle must request the no-thermostat baseline"
    path = coord.predictions.control_predicted_indoor()
    assert path
    low = 68.0  # the band's lower edge in _bands()
    assert min(e["temp"] for e in path) < low - 2.0, "with nothing heating the house falls well below the band edge"
    # the same inputs as the plain plan (thermostat acting) hold the band edge: the two are not the same path
    held, _m, _e = real(**{**seen, "baseline": False})
    assert held is not None and min(v for _t, v in next(iter(held.values()))) > low - 2.0
    assert min(e["temp"] for e in path) < min(v for _t, v in next(iter(held.values()))) - 2.0


def test_an_emitter_primary_still_learning_runs_the_defaults_and_never_borrows_v4(
    fitted: dict[str, Any],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord, _hass, scheduler = _build()
    _ready(coord, scheduler, {})
    coord.v4.store.v4_model = v4_model_from_spec(
        {"confidence": "ok", "primary": coord.config["climate_entity"], "house": {"a_o": 0.08}}
    )  # a fitted v4 sits there and must not be consulted
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            _refresh(coord, scheduler)
    assert coord.emitter.control_future is None and coord.v4.control_future is None
    assert coord.predictions.control_path is not None, "the schedule estimate"
    assert (
        coord.predictions.control_thermal_model(dict(base_v3 := {"k_passive": -0.2, "k_active_heat": 2.0}))["k_passive"]
        is None
    )
    assert base_v3["k_passive"] == -0.2
    assert len([r for r in caplog.records if "has no usable fit yet" in r.getMessage()]) == 1
    state = pe.engine_state(coord, coord.config)
    assert state["fallback"] is True and state["control"]["source"] == "defaults"
    # the fit lands: the next cycle reads the emitter
    coord.emitter.store.model = fitted["model"]
    _refresh(coord, scheduler)
    assert coord.emitter.control_future is not None
    assert coord.predictions.control_thermal_model({})["k_active_heat"] > 0


def test_switching_to_forced_air_falls_back_to_v4_and_switching_back_restores_the_emitter(
    fitted: dict[str, Any],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    coord, _hass, scheduler = _build()
    _ready(coord, scheduler, fitted)
    coord.v4.store.v4_model = v4_model_from_spec(
        {"confidence": "ok", "primary": coord.config["climate_entity"], "house": {"a_o": 0.08}}
    )
    _refresh(coord, scheduler)
    assert coord.emitter.control_future is not None
    # heating_system goes back to forced air: no crash, v4 is the engine, the stored value is untouched
    coord.config["heating_system"] = "forced_air"
    coord.emitter.control_future = None
    with caplog.at_level(logging.WARNING):
        _refresh(coord, scheduler)
        _refresh(coord, scheduler)
    assert (
        coord.predictions.primary_engine_id() == "v4"
        and coord.predictions.engine_running("v4")
        and not coord.predictions.engine_running("emitter")
    )
    assert coord.v4.control_future is not None and coord.emitter.control_future is None
    assert coord.config["primary_engine"] == "emitter"
    assert coord.predictions.control_thermal_model({})["k_passive"] == pytest.approx(-0.08)
    assert len([r for r in caplog.records if "not available" in r.getMessage()]) == 1, "logged once"
    assert [e["id"] for e in pe.engine_state(coord, coord.config)["engines"]] == ["v3", "v4"]
    # and back
    coord.config["heating_system"] = "underfloor"
    _refresh(coord, scheduler)
    assert coord.predictions.primary_engine_id() == "emitter" and coord.emitter.control_future is not None


def test_a_failed_pre_decision_prediction_falls_back_to_the_schedule_estimate(
    fitted: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coord, _hass, scheduler = _build()
    _ready(coord, scheduler, fitted)

    def boom(**_kw: Any) -> Any:
        raise RuntimeError("predict failed")

    monkeypatch.setattr(emitter_shadow, "run_cycle", boom)
    _refresh(coord, scheduler)
    assert coord.emitter.control_future is None
    assert coord.predictions.control_path is not None


def test_the_pre_decision_prediction_writes_no_emitter_state(fitted: dict[str, Any]) -> None:  # noqa: F811
    coord, _hass, scheduler = _build()
    _ready(coord, scheduler, fitted)
    store = coord.emitter.store
    before = (store.mass_f, store.emitter_f, store.state_at, store.dirty, coord.emitter.last_future)
    for _ in range(3):
        _refresh(coord, scheduler)
    assert (store.mass_f, store.emitter_f, store.state_at, store.dirty, coord.emitter.last_future) == before
    assert coord.emitter.archive.slot_count() == {}


def test_the_display_cycle_draws_the_emitter_line_and_the_plan_with_a_week(
    fake: Any,  # noqa: F811
    fitted: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coord, _hass, scheduler = _build()
    _ready(coord, scheduler, fitted)
    coord.config.update({"sleep_indoor_temp_entity": "sensor.bedroom", "sleep_time": "22:00", "wake_time": "06:00"})
    _seed_cycle_inputs(coord, scheduler)
    seen: dict[str, Any] = {}
    real = emitter_shadow.run_cycle

    def spy(**kw: Any) -> Any:
        seen.update(kw)
        return real(**kw)

    monkeypatch.setattr(emitter_shadow, "run_cycle", spy)
    with scheduler.installed():
        run_coro(coord.emitter.shadow_cycle())
    assert seen["sleep_loop"] is None and seen["ca_sleep_time"] is None, "v4's rule: no bedroom node, no loop"
    assert len(seen["inputs"]) > 96, "a week while the model is the primary, like v4's display line"
    future = coord.emitter.last_future
    assert future is not None and future["predictions"]["_ca"]
    path = pe.primary_path(pe.ENGINES["emitter"].future_path(coord))
    assert path and path == future["predictions"]["_ca"]
    with scheduler.installed():
        block = coord.emitter.chart_series(
            now=scheduler.now(), start=scheduler.now().timestamp() - 86400, end=scheduler.now().timestamp(),
            range_str="24h", unit="fahrenheit", historical=False, raw_log=[],
        )  # fmt: skip
    assert block["ready"] is True and "_ca" in block["sensors"] and block["future"]["_ca"]
    summary = coord.emitter.model_summary()
    assert summary is not None and summary["label"] == "Radiator / underfloor model" and summary["primary"] is True


def test_the_sleep_loop_is_added_only_when_the_model_separates_the_bedroom_node(
    fake: Any,  # noqa: F811
    fitted: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v4's rule (``V4Live.sleep_node``): the outer loop is emulated only when the sleep sensor is a node of the model.
    The emitter model's one ``_ca`` node never is, so the same sensor and window leave it without the loop; a model
    that lists the sensor as a node gets the loop with the window."""
    coord, _hass, scheduler = _build()
    _ready(coord, scheduler, fitted)
    coord.config.update({"sleep_indoor_temp_entity": "sensor.bedroom", "sleep_time": "22:00", "wake_time": "06:00"})
    assert coord.emitter._sleep_window(fitted["model"]) == (None, None)
    assert coord.emitter._sleep_window({**fitted["model"], "sensors": ["sensor.bedroom"]}) == ("22:00", "06:00")
    coord.emitter.store.model = {**fitted["model"], "sensors": ["sensor.bedroom"]}
    _seed_cycle_inputs(coord, scheduler)
    seen: dict[str, Any] = {}
    real = emitter_shadow.run_cycle
    monkeypatch.setattr(emitter_shadow, "run_cycle", lambda **kw: (seen.update(kw), real(**kw))[1])
    with scheduler.installed():
        run_coro(coord.emitter.shadow_cycle())
    assert seen["sleep_loop"] is not None and (seen["ca_sleep_time"], seen["ca_wake_time"]) == ("22:00", "06:00")


def test_as_a_shadow_only_it_keeps_the_24_hour_plain_forecast_and_the_shadow_label(
    fake: Any,  # noqa: F811
    fitted: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coord, _hass, scheduler = _build()
    _ready(coord, scheduler, fitted, primary="v4")  # v4 primary, emitter not chosen: phase 2 behaviour
    _seed_cycle_inputs(coord, scheduler)
    seen: dict[str, Any] = {}
    real = emitter_shadow.run_cycle
    monkeypatch.setattr(emitter_shadow, "run_cycle", lambda **kw: (seen.update(kw), real(**kw))[1])
    with scheduler.installed():
        run_coro(coord.emitter.shadow_cycle())
    assert seen["sleep_loop"] is None, "no sleep sensor configured: no loop"
    assert len(seen["inputs"]) <= 96
    summary = coord.emitter.model_summary()
    assert summary is not None and summary["label"].endswith("(shadow)") and summary["primary"] is False
    assert not coord.predictions.engine_running("emitter")
    with scheduler.installed():
        block = coord.emitter.chart_series(
            now=scheduler.now(), start=0.0, end=1.0, range_str="24h", unit="fahrenheit", historical=False, raw_log=[]
        )
    assert block["ready"] is False and block["reason"] == "not_running"
