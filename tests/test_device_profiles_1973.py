"""Device profiles (Issue #1973): the registry, and the FakeHass tier of each profile.

Occupant view: real thermostats and fans misbehave in ways an ideal fake does not (a setpoint reported late, a mode
kwarg ignored, a setpoint rounded, a fan that stays on after "off"). Each of those was found at home and fixed with a
test; a profile names the behaviour once so any scenario or test can ask for it in one word. These tests pin the
registry rules (names, composition, conflicts, tiers) and that the FakeHass really behaves as each profile says.
The real-HA tier of the same profiles is in ``tests_ha/test_device_profiles_1973.py``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from tools.sim_harness import device_profiles as dp
from tools.sim_harness.build_engine import build_headless_engine
from tools.sim_harness.fake_hass import FakeHomeAssistantError
from tools.sim_harness.scenario_model import merged_scenario_config

ENTITY = "climate.test_thermostat"
FAN = "fan.whf"
START = datetime(2026, 1, 12, 7, 0, 0, tzinfo=UTC)
CONFIG = {"comfort_heat": 70, "comfort_cool": 75, "setback_heat": 60, "setback_cool": 80, "fan_mode": "disabled"}


def _build(state: str = "heat", *profiles, temp_unit: str = "fahrenheit", config: dict | None = None):
    resolved = dp.resolve(list(profiles), tier=dp.TIER_FAKEHASS)
    cfg = {**CONFIG, **resolved.fakehass_config(), **(config or {})}
    engine, hass, scheduler, event_log = build_headless_engine(
        config=cfg,
        climate_entity=ENTITY,
        climate_state=state,
        climate_attributes={"current_temperature": 68.0},
        start_time=START,
    )
    resolved.apply_fakehass(hass, ENTITY, fan_entity=FAN, temp_unit=temp_unit)
    return engine, hass, scheduler, event_log


def _call(hass, service: str, data: dict, **kw):
    asyncio.run(hass.services.async_call("climate", service, {"entity_id": ENTITY, **data}, **kw))


def _advance(scheduler, seconds: float) -> None:
    with scheduler.installed():
        scheduler.advance_by(seconds)


# ---------------------------------------------------------------------------------------------------- the registry
class TestRegistry:
    def test_every_profile_is_documented_and_tiered(self):
        for name, p in dp.PROFILES.items():
            assert p.name == name and p.summary and p.issues, name
            assert p.tiers and set(p.tiers) <= set(dp.TIERS), name
            assert p.device in (dp.DEVICE_THERMOSTAT, dp.DEVICE_FAN), name
            assert all(isinstance(n, int) for n in p.issues), name
            assert "." not in name, "named by behaviour, never an entity id"

    def test_unknown_name_is_a_clear_error_listing_the_known_ones(self):
        with pytest.raises(dp.UnknownProfileError, match=r"unknown device profile 'ecobee'.*sensi_like"):
            dp.resolve(["ecobee"])

    def test_empty_and_none_resolve_to_nothing(self):
        assert not dp.resolve(None) and not dp.resolve([])
        assert dp.resolve(None).fakehass_config() == {}

    def test_a_bare_string_is_one_profile(self):
        assert dp.resolve("sensi_like").names == ("sensi_like",)

    def test_malformed_entries_are_rejected(self):
        for bad in ([3], [{"nope": 1}], 5):
            with pytest.raises(dp.DeviceProfileError):
                dp.resolve(bad)

    def test_composite_expands_to_its_parts(self):
        t = dp.resolve(["sensi_like"]).thermostat
        assert set(t["quirks"]) == {dp.Q_MODE_KWARG_IGNORED, dp.Q_REJECTS_SETPOINT_WHILE_OFF}

    def test_profiles_compose_and_the_same_knob_value_twice_is_fine(self):
        r = dp.resolve(["sensi_like", "mode_kwarg_ignored", "cloud_late_echo", "setpoint_quantized"])
        assert r.thermostat["echo_delay_s"] == 90.0 and r.thermostat["setpoint_step"] == "native"
        assert dp.resolve(["cloud_late_echo", "cloud_late_echo"]).names == ("cloud_late_echo",)

    def test_conflicting_knobs_are_an_error_naming_both_profiles(self):
        with pytest.raises(dp.ProfileConflictError, match="fan_vocab_auto_low.*fan_vocab_speed_tiers|fan_modes"):
            dp.resolve(["fan_vocab_auto_low", "fan_vocab_speed_tiers"])
        with pytest.raises(dp.ProfileConflictError, match="echo_delay_s"):
            dp.resolve(["cloud_late_echo", {"profile": "cloud_late_echo", "echo_delay_s": 30}])

    def test_a_profile_knob_can_be_overridden_but_only_one_it_sets(self):
        assert dp.resolve([{"profile": "cloud_late_echo", "echo_delay_s": 237}]).thermostat["echo_delay_s"] == 237
        with pytest.raises(dp.DeviceProfileError, match="no knob"):
            dp.resolve([{"profile": "cloud_late_echo", "quirks": ("x",)}])

    def test_a_profile_the_tier_does_not_model_is_refused(self):
        with pytest.raises(dp.ProfileConflictError, match="native_celsius.*fakehass"):
            dp.resolve(["native_celsius"], tier=dp.TIER_FAKEHASS)
        dp.resolve(["native_celsius"], tier=dp.TIER_REALHA)

    def test_realha_sim_config_per_profile(self):
        cfg = dp.resolve(["no_hvac_action", "fan_vocab_auto_low", "rejects_out_of_range", "sensi_like"])
        out = cfg.realha_sim_config()
        assert out["report_hvac_action"] is False
        assert out["fan_modes"] == ["Auto low", "Low", "Circulation"] and out["fan_on_value"] == "Low"
        assert (out["min_temp_f"], out["max_temp_f"]) == (55.0, 85.0)
        assert out["mode_kwarg_ignored"] is True and out["reject_setpoint_while_off"] is True
        assert dp.resolve(["setpoint_quantized"]).realha_sim_config()["setpoint_step"] == 1.0
        both = dp.resolve(["setpoint_quantized", "native_celsius"]).realha_sim_config()
        assert both["native_unit"] == "celsius" and both["setpoint_step"] == 0.5

    def test_realha_echo_must_agree_between_setpoint_and_mode(self):
        class Sim:
            def set_echo_delay(self, s):  # pragma: no cover - never reached
                raise AssertionError

        r = dp.resolve(["cloud_late_echo", {"profile": "cloud_late_mode_echo", "mode_echo_delay_s": 30}])
        with pytest.raises(dp.ProfileConflictError, match="together"):
            r.apply_realha_sim(Sim())

    def test_fan_profile_needs_a_fan_entity(self):
        with pytest.raises(dp.DeviceProfileError, match="fan entity"):
            dp.resolve(["whf_ignores_off"]).apply_fakehass(object(), ENTITY, fan_entity=None)

    def test_whf_options(self):
        assert dp.resolve(["whf_ignores_off"]).whf_options() == {"ignore_off": True, "state_lag": None}
        assert dp.resolve(["whf_state_lag"]).whf_options() == {"ignore_off": False, "state_lag": (5.5, 15.5)}


class TestScenarioKey:
    def test_profile_config_keys_fold_under_the_scenario_config(self):
        cfg = merged_scenario_config({"device_profiles": ["no_hvac_action", "fan_vocab_auto_low"], "config": {"x": 1}})
        assert cfg["thermostat_reports_hvac_action"] is False and cfg["x"] == 1
        assert cfg["thermostat_fan_modes"] == ["Auto low", "Low", "Circulation"]

    def test_scenario_config_that_contradicts_a_profile_is_an_error(self):
        scenario = {"device_profiles": ["no_hvac_action"], "config": {"thermostat_reports_hvac_action": True}}
        with pytest.raises(dp.ProfileConflictError, match="thermostat_reports_hvac_action"):
            merged_scenario_config(scenario)

    def test_unknown_profile_in_a_scenario_fails_before_anything_runs(self):
        with pytest.raises(dp.UnknownProfileError):
            merged_scenario_config({"device_profiles": ["no_such_device"]})

    def test_no_key_changes_nothing(self):
        assert merged_scenario_config({"config": {"a": 1}}) == merged_scenario_config(
            {"device_profiles": [], "config": {"a": 1}}
        )


# ------------------------------------------------------------------------------- FakeHass: each profile's behaviour
class TestSensiHalves:
    def test_mode_kwarg_ignored_alone_still_accepts_the_setpoint_while_off(self):
        _, hass, _, _ = _build("off", "mode_kwarg_ignored")
        _call(hass, "set_temperature", {"hvac_mode": "heat", "temperature": 70.0})
        st = hass.states.get(ENTITY)
        assert st.state == "off" and st.attributes["temperature"] == 70.0

    def test_rejects_setpoint_while_off_alone_honours_the_mode_kwarg_when_on(self):
        _, hass, _, _ = _build("cool", "rejects_setpoint_while_off")
        _call(hass, "set_temperature", {"hvac_mode": "heat", "temperature": 70.0})
        assert hass.states.get(ENTITY).state == "heat"

    def test_rejects_setpoint_while_off_drops_or_raises(self):
        _, hass, _, _ = _build("off", "rejects_setpoint_while_off")
        _call(hass, "set_temperature", {"temperature": 70.0})
        assert "temperature" not in hass.states.get(ENTITY).attributes
        with pytest.raises(FakeHomeAssistantError):
            _call(hass, "set_temperature", {"temperature": 70.0}, blocking=True)

    def test_sensi_like_is_both(self):
        _, hass, _, _ = _build("off", "sensi_like")
        _call(hass, "set_temperature", {"hvac_mode": "heat", "temperature": 70.0})
        assert hass.states.get(ENTITY).state == "off" and "temperature" not in hass.states.get(ENTITY).attributes


class TestSetpointQuantized:
    @pytest.mark.parametrize(
        ("unit", "written", "reported"),
        [("fahrenheit", 71.4, 71.0), ("fahrenheit", 71.5, 72.0), ("celsius", 21.7, 21.5), ("celsius", 21.8, 22.0)],
    )
    def test_the_readback_is_the_rounded_setpoint(self, unit, written, reported):
        _, hass, _, _ = _build("heat", "setpoint_quantized", temp_unit=unit)
        _call(hass, "set_temperature", {"temperature": written})
        assert hass.states.get(ENTITY).attributes["temperature"] == reported

    def test_a_heat_cool_range_is_rounded_too(self):
        _, hass, _, _ = _build("heat", "setpoint_quantized")
        _call(hass, "set_temperature", {"target_temp_low": 66.4, "target_temp_high": 74.6})
        attrs = hass.states.get(ENTITY).attributes
        assert (attrs["target_temp_low"], attrs["target_temp_high"]) == (66.0, 75.0)

    def test_default_thermostat_keeps_the_exact_value(self):
        _, hass, _, _ = _build("heat")
        _call(hass, "set_temperature", {"temperature": 71.4})
        assert hass.states.get(ENTITY).attributes["temperature"] == 71.4

    def test_climate_advisor_writes_the_exact_value_and_reads_back_the_rounded_one(self):
        """CA behaves: a 0.4 F rounding is not a rejected write (no ``setpoint_rejected``, no nudge)."""
        engine, hass, scheduler, event_log = _build("heat", "setpoint_quantized")
        with scheduler.installed():
            asyncio.run(engine._set_temperature(71.4, reason="test", mode="heat"))
            scheduler.advance_by(30)
        sent = [a for a in hass.action_log if a["service"] == "set_temperature"]
        assert sent[0]["data"]["temperature"] == 71.4
        assert hass.states.get(ENTITY).attributes["temperature"] == 71.0
        assert not [e for e in event_log if "setpoint_rejected" in str(e) or "setpoint_nudge" in str(e)]


class TestSetpointReadbackDrift:
    """``setpoint_readback_drift`` (#1397): 18.0 C reported, then 17.9 C, with none of Climate Advisor's Context."""

    def test_reports_the_setpoint_then_drifts(self):
        _, hass, scheduler, _ = _build("heat", "setpoint_readback_drift")
        with scheduler.installed():
            _call(hass, "set_temperature", {"temperature": 64.4})
            assert hass.states.get(ENTITY).attributes["temperature"] == 64.4
            scheduler.advance_by(40)
        assert hass.states.get(ENTITY).attributes["temperature"] == pytest.approx(64.3)

    def test_a_newer_setpoint_is_not_overwritten_by_an_older_drift(self):
        _, hass, scheduler, _ = _build("heat", "setpoint_readback_drift")
        with scheduler.installed():
            _call(hass, "set_temperature", {"temperature": 64.4})
            scheduler.advance_by(10)
            _call(hass, "set_temperature", {"temperature": 70.0})
            scheduler.advance_by(22)  # the first drift is due now, 70.0 was set after it
        assert hass.states.get(ENTITY).attributes["temperature"] == 70.0

    def test_composes_with_a_late_echo(self):
        _, hass, scheduler, _ = _build("heat", "cloud_late_echo", "setpoint_readback_drift")
        with scheduler.installed():
            _call(hass, "set_temperature", {"temperature": 64.4})
            scheduler.advance_by(60)
            assert "temperature" not in hass.states.get(ENTITY).attributes  # the echo is 90 s late
            scheduler.advance_by(40)  # reported at 90 s
            assert hass.states.get(ENTITY).attributes["temperature"] == 64.4
            scheduler.advance_by(40)  # drifted 31 s after that
        assert hass.states.get(ENTITY).attributes["temperature"] == pytest.approx(64.3)


class TestRejectsOutOfRange:
    """``rejects_out_of_range`` (#1367): HA refuses a setpoint outside the thermostat's min_temp / max_temp."""

    def test_publishes_limits_and_refuses_a_setpoint_outside_them(self):
        _, hass, _, _ = _build("heat", "rejects_out_of_range")
        attrs = hass.states.get(ENTITY).attributes
        assert (attrs["min_temp"], attrs["max_temp"]) == (55.0, 85.0)
        _call(hass, "set_temperature", {"temperature": 50.0})
        assert hass.states.get(ENTITY).attributes.get("temperature") != 50.0
        with pytest.raises(FakeHomeAssistantError, match="temp_out_of_range"):
            _call(hass, "set_temperature", {"temperature": 90.0}, blocking=True)
        _call(hass, "set_temperature", {"temperature": 85.0})
        assert hass.states.get(ENTITY).attributes["temperature"] == 85.0

    def test_limits_are_in_the_entity_unit(self):
        _, hass, _, _ = _build("heat", "rejects_out_of_range", temp_unit="celsius")
        attrs = hass.states.get(ENTITY).attributes
        assert attrs["min_temp"] == pytest.approx(12.7778, abs=1e-3)
        _call(hass, "set_temperature", {"temperature": 10.0})
        assert hass.states.get(ENTITY).attributes.get("temperature") != 10.0

    def test_climate_advisor_fits_a_below_minimum_setback_to_the_limit_1367(self):
        """CA behaves: an away heat below the thermostat's minimum is sent as the minimum, so it is applied."""
        engine, hass, scheduler, _ = _build("heat", "rejects_out_of_range")
        with scheduler.installed():
            asyncio.run(engine._set_temperature(50.0, reason="away setback", mode="heat"))
        assert hass.states.get(ENTITY).attributes["temperature"] == 55.0


class TestFanVocabulary:
    """``fan_vocab_auto_low`` (#1566, Honeywell T6 Pro) and ``fan_vocab_speed_tiers`` (#968, a mini-split)."""

    def test_speed_tier_vocabulary_is_advertised_and_ca_sends_one_of_its_own_values(self):
        engine, hass, scheduler, _ = _build(
            "heat", "fan_vocab_speed_tiers", config={"fan_mode": "hvac_fan", "fan_min_runtime_per_hour": 0}
        )
        modes = ["auto", "low", "medium", "high"]
        assert hass.states.get(ENTITY).attributes["fan_modes"] == modes
        with scheduler.installed():
            asyncio.run(engine.fan_owner.activate(reason="test"))
        sent = {a["data"]["fan_mode"] for a in hass.action_log if a["service"] == "set_fan_mode"}
        assert sent and sent <= set(modes), f"CA sent a value the thermostat does not offer: {sent}"

    def test_the_thermostat_advertises_the_vendor_modes(self):
        _, hass, _, _ = _build("heat", "fan_vocab_auto_low")
        assert hass.states.get(ENTITY).attributes["fan_modes"] == ["Auto low", "Low", "Circulation"]

    def test_climate_advisor_sends_the_vendors_own_on_and_off_values_1566(self):
        engine, hass, scheduler, _ = _build(
            "heat", "fan_vocab_auto_low", config={"fan_mode": "hvac_fan", "fan_min_runtime_per_hour": 0}
        )
        with scheduler.installed():
            asyncio.run(engine.fan_owner.activate(reason="test"))
        sent = [a["data"]["fan_mode"] for a in hass.action_log if a["service"] == "set_fan_mode"]
        assert sent and set(sent) == {"Low"}, f"CA must send the T6's fan-ON value, not a literal 'on': {sent}"


class TestNoHvacAction:
    """``no_hvac_action`` (#1416, #1310): a thermostat that never reports whether it heats or cools."""

    def test_the_thermostat_has_no_hvac_action_attribute(self):
        _, hass, _, _ = _build("heat", "no_hvac_action")
        assert "hvac_action" not in hass.states.get(ENTITY).attributes
        _, plain, _, _ = _build("heat")
        assert "hvac_action" in plain.states.get(ENTITY).attributes


class TestWholeHouseFanIgnoresOff:
    """``whf_ignores_off`` (#1200, #1057): the fan accepts the off command and keeps running."""

    def _fan(self, *profiles):
        _, hass, _, _ = _build("off", *profiles)
        hass.states.set_simple(FAN, "off")
        return hass

    def test_the_off_command_changes_nothing(self):
        hass = self._fan("whf_ignores_off")
        asyncio.run(hass.services.async_call("fan", "turn_on", {"entity_id": FAN}))
        asyncio.run(hass.services.async_call("fan", "turn_off", {"entity_id": FAN}))
        assert hass.states.get(FAN).state == "on"
        assert [a["service"] for a in hass.action_log if a["domain"] == "fan"] == ["turn_on", "turn_off"]

    def test_a_normal_fan_turns_off(self):
        hass = self._fan()
        asyncio.run(hass.services.async_call("fan", "turn_on", {"entity_id": FAN}))
        asyncio.run(hass.services.async_call("fan", "turn_off", {"entity_id": FAN}))
        assert hass.states.get(FAN).state == "off"


def test_legacy_quirk_and_echo_knobs_still_work_without_a_profile():
    """The registry is a layer over the existing knobs; they keep working on their own."""
    from tools.sim_harness.fake_hass import QUIRK_SENSI_LIKE

    _, hass, scheduler, _ = _build("off")
    hass.set_entity_quirk(ENTITY, QUIRK_SENSI_LIKE)
    _call(hass, "set_temperature", {"temperature": 70.0})
    assert "temperature" not in hass.states.get(ENTITY).attributes
    hass.set_echo_delay(ENTITY, 30)
    assert hass.services._echo_delay_s[ENTITY] == 30.0
