"""Issue #1775: a heat-only (or cool-only) thermostat is graded on the mode it can provide.

Occupant view: a home whose equipment cannot cool stayed "low confidence" forever ("cooling not seen"), which switched
off leak-aware pre-heat, the TOU setback depth and the night plan. The owner reversed #1469's "ok needs both" for
EQUIPMENT only: the season setting and the outdoor lockouts are policy, not equipment, and keep requiring both.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor import coordinator as coord_mod
from custom_components.climate_advisor import predictor_v4 as p4
from custom_components.climate_advisor import v4_shadow
from custom_components.climate_advisor import zone_capability as zc

from .test_predictor_v4 import HALL, T0, TZ, simulate


def _fit(samples, **kw):
    return p4.fit(samples[: 12 * 96], primary=HALL, sensors=[HALL], tz=TZ, now=samples[12 * 96].ts, **kw)


@pytest.fixture(scope="module")
def heat_samples():
    return simulate(T0, 16, noise=0.03)[0]


@pytest.fixture(scope="module")
def cool_samples():
    return simulate(T0 + timedelta(days=150), 16, base=78.0, amp=8.0, heat=False, cool=True, cool_sp=74.0, noise=0.03)[
        0
    ]


class TestFit:
    def test_heat_only_equipment_is_graded_on_heating(self, heat_samples):
        both = _fit(heat_samples)
        assert both.confidence == "low" and both.fit["reason"] == "heating or cooling not yet observed"
        served = _fit(heat_samples, served_modes=["heat"])
        assert served.confidence == "ok", served.fit["reason"]
        assert served.fit["served_modes"] == ["heat"]
        assert served.fit["modes"]["cool"]["grade"] == "unserved"
        assert served.fit["modes"]["heat"]["grade"] == "ok"

    def test_cool_only_equipment_mirror(self, cool_samples):
        both = _fit(cool_samples)
        assert both.confidence == "low" and both.fit["reason"] == "heating or cooling not yet observed"
        served = _fit(cool_samples, served_modes=["cool"])
        assert served.confidence == "ok", served.fit["reason"]
        assert served.fit["modes"]["heat"]["grade"] == "unserved"

    def test_dual_equipment_missing_cooling_stays_low(self, heat_samples):
        """Both modes served (policy lock or not): a never-cooled house is still low, as #1469 decided."""
        m = _fit(heat_samples, served_modes=["heat", "cool"])
        assert m.confidence == "low" and m.fit["reason"] == "heating or cooling not yet observed"
        assert m.fit["modes"]["cool"]["grade"] == "unseen"

    def test_served_heat_that_was_never_seen_stays_low(self, cool_samples):
        """Heat-only equipment whose window holds no heating is not ok: the served mode must be observed."""
        m = _fit(cool_samples, served_modes=["heat"])
        assert m.confidence == "low" and m.fit["reason"] == "heating or cooling not yet observed"

    def test_absent_served_modes_is_exactly_today(self, heat_samples):
        a, b = _fit(heat_samples), _fit(heat_samples, served_modes=None)
        assert p4.to_dict(a) == p4.to_dict(b)
        assert "served_modes" not in a.fit
        assert _fit(heat_samples, served_modes=[]).confidence == a.confidence == "low"  # nothing recognisable = both

    def test_round_trips_through_storage(self, heat_samples):
        m = _fit(heat_samples, served_modes=["heat"])
        assert p4.from_dict(p4.to_dict(m)).fit["served_modes"] == ["heat"]


class TestPayloadAndRunFit:
    def test_payload_key_is_additive(self):
        kw = {
            "chart_entries": [], "snapshots_fn": None, "tz": TZ, "now": T0, "primary": HALL, "sensors": [HALL],
        }  # fmt: skip
        assert "served_modes" not in v4_shadow.fit_job_payload(**kw)
        assert v4_shadow.fit_job_payload(**kw, served_modes=["heat"])["served_modes"] == ["heat"]

    def test_job_passes_served_modes_only_when_present(self, monkeypatch):
        seen: list[dict] = []

        def fake(**kwargs):
            seen.append(kwargs)
            return {}, 0.0, ""

        monkeypatch.setattr(v4_shadow, "run_fit", fake)
        base = v4_shadow.fit_job_payload(
            chart_entries=[], snapshots_fn=None, tz=TZ, now=T0, primary=HALL, sensors=[HALL]
        )
        v4_shadow.run_fit_job(base)
        v4_shadow.run_fit_job({**base, "served_modes": ["cool"]})
        assert "served_modes" not in seen[0] and seen[1]["served_modes"] == ["cool"]


def _coord(**kw):
    svc = zc.ZoneService(**kw)
    return SimpleNamespace(zone_service=lambda: svc)


class TestCoordinatorModes:
    @pytest.fixture(autouse=True)
    def _service(self, monkeypatch):
        monkeypatch.setattr(coord_mod, "_zone_service_of", lambda c: c.zone_service())

    def call(self, coord):
        return coord_mod.ClimateAdvisorCoordinator._v4_equipment_modes(coord)

    def test_equipment_missing_cooling(self):
        assert self.call(_coord(cool=False, cool_reason=zc.REASON_EQUIPMENT)) == ["heat"]

    def test_equipment_missing_heating(self):
        assert self.call(_coord(heat=False, heat_reason=zc.REASON_EQUIPMENT)) == ["cool"]

    def test_season_policy_keeps_both(self):
        assert self.call(_coord(cool=False, cool_reason=zc.REASON_SEASON)) is None

    def test_outdoor_lockout_keeps_both(self):
        assert self.call(_coord(heat=False, heat_reason=zc.REASON_OUTDOOR_LOCKOUT)) is None

    def test_dual_equipment_is_none(self):
        assert self.call(_coord()) is None


class TestWords:
    def _summary(self, heat_samples, served):
        m = _fit(heat_samples, served_modes=served) if served else _fit(heat_samples)
        return v4_shadow.model_summary(p4.to_dict(m))

    def test_unserved_mode_reads_not_available(self, heat_samples):
        why, by_mode = v4_shadow.describe_grade(self._summary(heat_samples, ["heat"]))
        assert "cooling not available on this thermostat" in by_mode
        assert "cooling not seen" not in by_mode and why == "every check passes"

    def test_why_line_has_no_ok_needs_both(self):
        fit = {
            "span_days": 30, "sample_days": 30, "heat_seen": False, "cool_seen": False,
            "reason": "heating or cooling not yet observed", "served_modes": ["heat"],
            "starts_accepted": {"heat": 0, "cool": 0}, "starts_total": {"heat": 0, "cool": 0},
        }  # fmt: skip
        s = v4_shadow.model_summary({"confidence": "low", "fitted_at": "x", "primary": "_ca", "fit": fit})
        why, by_mode = v4_shadow.describe_grade(s)
        assert why.startswith("heating not seen in the last 30 days") and "both" not in why
        assert "cooling not available on this thermostat" in by_mode

    def test_older_model_keeps_the_old_words(self):
        fit = {
            "span_days": 30, "sample_days": 30, "cool_seen": False, "heat_seen": True,
            "reason": "heating or cooling not yet observed",
            "starts_accepted": {"heat": 45}, "starts_total": {"heat": 61, "cool": 0},
        }  # fmt: skip
        s = v4_shadow.model_summary({"confidence": "low", "fitted_at": "x", "primary": "_ca", "fit": fit})
        assert s["served_modes"] is None
        why, _ = v4_shadow.describe_grade(s)
        assert "both heating and cooling" in why


def _stub(service_kwargs, *, climate_modes=("heat", "cool"), stored_fit=None):
    state = SimpleNamespace(attributes={"hvac_modes": list(climate_modes)}) if climate_modes is not None else None
    stub = SimpleNamespace(
        config={"climate_entity": "climate.t"},
        hass=SimpleNamespace(states=SimpleNamespace(get=lambda _e: state)),
        _v4_store=SimpleNamespace(v4_model={"fit": stored_fit} if stored_fit is not None else None),
        zone_service=lambda: zc.ZoneService(**service_kwargs),
    )
    stub._v4_thermostat_modes_unknown = lambda: coord_mod.ClimateAdvisorCoordinator._v4_thermostat_modes_unknown(stub)
    return stub


class TestStickyServedModes:
    @pytest.fixture(autouse=True)
    def _service(self, monkeypatch):
        monkeypatch.setattr(coord_mod, "_zone_service_of", lambda c: c.zone_service())

    def call(self, stub):
        return coord_mod.ClimateAdvisorCoordinator._v4_equipment_modes(stub)

    def test_unavailable_thermostat_keeps_the_stored_modes(self):
        stub = _stub({}, climate_modes=None, stored_fit={"served_modes": ["heat"]})
        assert self.call(stub) == ["heat"]

    def test_unavailable_with_no_stored_modes_is_both(self):
        assert self.call(_stub({}, climate_modes=None, stored_fit={})) is None
        assert self.call(_stub({}, climate_modes=None)) is None

    def test_a_thermostat_that_advertises_both_overrides_the_stored_modes(self):
        stub = _stub({}, stored_fit={"served_modes": ["heat"]})
        assert self.call(stub) is None

    def test_live_answer_wins_over_stored(self):
        stub = _stub(
            {"heat": False, "heat_reason": zc.REASON_EQUIPMENT}, climate_modes=("cool",),
            stored_fit={"served_modes": ["heat"]},
        )  # fmt: skip
        assert self.call(stub) == ["cool"]


class TestRunFitWiring:
    def test_run_fit_passes_the_equipment_modes_into_the_payload(self):
        import asyncio
        import functools
        from unittest.mock import AsyncMock, MagicMock

        captured: dict = {}

        async def process_job(_job, payload_fn, _timeout):
            captured["fn"] = payload_fn
            raise RuntimeError("stop after capturing the payload")  # the fit's own failure path keeps the model

        lock = MagicMock()
        lock.__aenter__ = AsyncMock()
        lock.__aexit__ = AsyncMock(return_value=False)
        stub = MagicMock()
        stub.zone_label = "z"
        stub._v4_persist_attempt = AsyncMock()
        stub._v4_node_inputs.return_value = {
            "primary": HALL, "sensors": [HALL], "aliases": [], "sleep_window": None,
        }  # fmt: skip
        stub._v4_fit_lock.return_value = lock
        stub._process_job = process_job
        stub._executor_job = AsyncMock()
        stub._chart_log.raw_entries.return_value = []
        stub.config = {}
        stub._v4_equipment_modes.return_value = ["heat"]
        asyncio.run(coord_mod.ClimateAdvisorCoordinator._v4_run_fit(stub, "nightly"))
        fn = captured["fn"]
        assert isinstance(fn, functools.partial) and fn.keywords["served_modes"] == ["heat"]
