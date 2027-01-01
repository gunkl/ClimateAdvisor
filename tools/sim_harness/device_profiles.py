"""Device profiles: how a real thermostat or fan misbehaves, named once and usable in every test tier (Issue #1973).

Real devices do things an ideal fake never does: a cloud thermostat reports a setpoint minutes late, one ignores the
``hvac_mode`` kwarg of ``set_temperature`` or refuses a setpoint while off, one rounds what it is written, a fan keeps
running after "off". Each of those was found at home, then fixed with a test. A profile is that behaviour under one
name, so a scenario or test says ``device_profiles: ["sensi_like"]`` instead of knowing the knobs of three fakes:

* the harness ``FakeHass`` (unit tests, ``tools/simulate.py`` scenarios): ``set_entity_quirk`` / ``set_echo_delay`` /
  ``set_setpoint_step`` ... and a few scenario ``config`` keys;
* the real-HA dev thermostat (``dev_tools/ha_test_integrations/ca_dev_thermostat_sim``): entry options and runtime
  setters, reached through ``build_house(device_profiles=[...])``;
* the real-HA whole-house-fan fake (``tests_ha/house/fans.py``).

The registry is a layer over those existing knobs; they keep working on their own. This module imports no Home
Assistant code, so both tiers (and CI scripts) can import it.

Profiles are named by behaviour or device class, never by entity id. They compose: pass several names; a knob two
profiles set to different values is a ``ProfileConflictError`` (the same value twice is fine). An entry may also be
``{"profile": "cloud_late_echo", "echo_delay_s": 237}`` to override a knob the profile itself sets.

Adding a profile: register it below with the issue numbers it came from and the tiers whose fake really models it,
then give it a test in each of those tiers (``tests/test_device_profile_enforcement_1973.py`` fails otherwise). A device
quirk bug fix is recorded with ``tools/add_fix_entry.py --device-quirk <profile>`` and needs a test that names the
issue and the profile (``tools/check_device_quirk_tests.py``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

TIER_FAKEHASS = "fakehass"  # tools/sim_harness/fake_hass.py: unit tests and tools/simulate.py scenarios
TIER_REALHA = "realha"  # the real-HA test tier (tests_ha/): dev thermostat sim, WholeHouseFan
TIERS = (TIER_FAKEHASS, TIER_REALHA)

DEVICE_THERMOSTAT = "thermostat"
DEVICE_FAN = "fan"

# Quirk names (the FakeHass vocabulary in tools/sim_harness/fake_hass.py; kept as plain strings so this module needs
# no import of it).
Q_SENSI_LIKE = "sensi_like"
Q_MODE_KWARG_IGNORED = "mode_kwarg_ignored"
Q_REJECTS_SETPOINT_WHILE_OFF = "rejects_setpoint_while_off"
Q_NETATMO_LIKE = "netatmo_like"
Q_IGNORES_OFF = "ignores_off"
Q_REFUSES_HEAT_FROM_OFF = "refuses_heat_from_off"

# What "one native step" means for setpoint_quantized: a whole degree F, half a degree C (the common thermostat steps).
NATIVE_STEP = {"fahrenheit": 1.0, "celsius": 0.5}


class DeviceProfileError(ValueError):
    """A scenario or test asked for a device profile that cannot be used as written."""


class UnknownProfileError(DeviceProfileError):
    """A profile name that is not in the registry."""


class ProfileConflictError(DeviceProfileError):
    """Two profiles set the same knob to different values, or a profile is asked for a tier it does not model."""


@dataclass(frozen=True)
class DeviceProfile:
    """One named device behaviour and the knobs it sets (semantic names, shared by both tiers)."""

    name: str
    device: str  # DEVICE_THERMOSTAT | DEVICE_FAN
    summary: str
    issues: tuple[int, ...]
    tiers: tuple[str, ...]
    knobs: dict[str, Any] = field(default_factory=dict)
    includes: tuple[str, ...] = ()  # profiles this one is made of (a composite such as sensi_like)


# Knob vocabulary (thermostat): quirks (tuple, merged by union), echo_delay_s, mode_echo_delay_s, reports_hvac_action,
# fan_modes / fan_on_value / fan_off_value, setpoint_step ("native"), readback_drift (offset, delay_s),
# temp_range_f (min, max), native_unit. Fan: ignores_off, state_lag (on_lag_s, off_lag_s).
PROFILES: dict[str, DeviceProfile] = {
    p.name: p
    for p in (
        DeviceProfile(
            "cloud_late_echo",
            DEVICE_THERMOSTAT,
            "A cloud thermostat reports the setpoint it was told late, with none of Climate Advisor's Context.",
            (1194, 1232, 1862),
            (TIER_FAKEHASS, TIER_REALHA),
            {"echo_delay_s": 90.0},
        ),
        DeviceProfile(
            "cloud_late_mode_echo",
            DEVICE_THERMOSTAT,
            "A cloud thermostat reports an HVAC mode it was told late, with none of Climate Advisor's Context. "
            "The real-HA sim delays setpoint and mode together, so there it is the same delay as cloud_late_echo.",
            (1246, 1595),
            (TIER_FAKEHASS, TIER_REALHA),
            {"mode_echo_delay_s": 90.0},
        ),
        DeviceProfile(
            "mode_kwarg_ignored",
            DEVICE_THERMOSTAT,
            "set_temperature ignores the hvac_mode kwarg (Sensi, HA-core ecobee): the mode never changes with it.",
            (1048,),
            (TIER_FAKEHASS, TIER_REALHA),
            {"quirks": (Q_MODE_KWARG_IGNORED,)},
        ),
        DeviceProfile(
            "rejects_setpoint_while_off",
            DEVICE_THERMOSTAT,
            "set_temperature while the thermostat is off is rejected (a non-blocking call is dropped by HA).",
            (1048,),
            (TIER_FAKEHASS, TIER_REALHA),
            {"quirks": (Q_REJECTS_SETPOINT_WHILE_OFF,)},
        ),
        DeviceProfile(
            "sensi_like",
            DEVICE_THERMOSTAT,
            "mode_kwarg_ignored + rejects_setpoint_while_off: only an explicit set_hvac_mode turns heat on.",
            (1048,),
            (TIER_FAKEHASS, TIER_REALHA),
            includes=("mode_kwarg_ignored", "rejects_setpoint_while_off"),
        ),
        DeviceProfile(
            "auto_holds_setpoint",
            DEVICE_THERMOSTAT,
            "A heat-only valve (Netatmo-like): set_hvac_mode(heat) is a 30 C boost, a setpoint reads back as 'auto' "
            "holding exactly that setpoint, and the mode kwarg is ignored.",
            (1756,),
            (TIER_FAKEHASS, TIER_REALHA),
            {"quirks": (Q_NETATMO_LIKE,)},
        ),
        DeviceProfile(
            "restarts_only_with_turn_on",
            DEVICE_THERMOSTAT,
            "auto_holds_setpoint, and from Off the thermostat refuses heat and a setpoint (Netatmo's 403); only "
            "climate.turn_on starts it, back on its own schedule temperature (62 F).",
            (2170,),
            (TIER_FAKEHASS, TIER_REALHA),
            {"quirks": (Q_REFUSES_HEAT_FROM_OFF,)},
            includes=("auto_holds_setpoint",),
        ),
        DeviceProfile(
            "setpoint_readback_drift",
            DEVICE_THERMOSTAT,
            "After reporting a setpoint the thermostat reports it again 0.1 off (18.0 C, then 17.9 C), no Context.",
            (1397,),
            (TIER_FAKEHASS, TIER_REALHA),
            {"readback_drift": (-0.1, 31.0)},
        ),
        DeviceProfile(
            "no_hvac_action",
            DEVICE_THERMOSTAT,
            "The thermostat never reports an hvac_action attribute (Climate Advisor then records no runs).",
            (1310, 1416),
            (TIER_FAKEHASS, TIER_REALHA),
            {"reports_hvac_action": False},
        ),
        DeviceProfile(
            "setpoint_quantized",
            DEVICE_THERMOSTAT,
            "The thermostat rounds every setpoint it is written to its step (1 F, or 0.5 C), so the read-back "
            "differs from what Climate Advisor wrote.",
            (1973,),
            (TIER_FAKEHASS, TIER_REALHA),
            {"setpoint_step": "native"},
        ),
        DeviceProfile(
            "rejects_out_of_range",
            DEVICE_THERMOSTAT,
            "The thermostat advertises min_temp/max_temp (55-85 F) and refuses a setpoint outside them "
            "(HA temp_out_of_range).",
            (1367,),
            (TIER_FAKEHASS, TIER_REALHA),
            {"temp_range_f": (55.0, 85.0)},
        ),
        DeviceProfile(
            "native_celsius",
            DEVICE_THERMOSTAT,
            "The thermostat's own unit is Celsius; Home Assistant converts to and from the system unit, so a "
            "Fahrenheit install still sees the device's Celsius resolution. Real-HA only: FakeHass has no unit "
            "conversion layer for this to act on (use temp_unit for a Celsius scenario).",
            (1973,),
            (TIER_REALHA,),
            {"native_unit": "celsius"},
        ),
        DeviceProfile(
            "fan_vocab_auto_low",
            DEVICE_THERMOSTAT,
            "Honeywell T6 Pro vocabulary: fan modes ['Auto low', 'Low', 'Circulation'], 'Low' is fan ON.",
            (1556, 1566),
            (TIER_FAKEHASS, TIER_REALHA),
            {
                "fan_modes": ("Auto low", "Low", "Circulation"),
                "fan_on_value": "Low",
                "fan_off_value": "Auto low",
            },
        ),
        DeviceProfile(
            "fan_vocab_speed_tiers",
            DEVICE_THERMOSTAT,
            "A mini-split style vocabulary: fan modes ['auto', 'low', 'medium', 'high'].",
            (968, 1570),
            (TIER_FAKEHASS, TIER_REALHA),
            {
                "fan_modes": ("auto", "low", "medium", "high"),
                "fan_on_value": "low",
                "fan_off_value": "auto",
            },
        ),
        DeviceProfile(
            "whf_state_lag",
            DEVICE_FAN,
            "A whole-house fan whose command entity flips at once but whose power reading follows 5.5 s (on) / "
            "15.5 s (off) later, commands to an entity already in that state transmit nothing.",
            (1215,),
            (TIER_REALHA,),
            {"state_lag": (5.5, 15.5)},
        ),
        DeviceProfile(
            "whf_ignores_off",
            DEVICE_FAN,
            "A fan or switch that ignores the off command: it stays on until the occupant presses it off.",
            (1057, 1200),
            (TIER_FAKEHASS, TIER_REALHA),
            {"ignores_off": True},
        ),
    )
}


def profile_names() -> tuple[str, ...]:
    return tuple(PROFILES)


def profiles_for_tier(tier: str) -> tuple[DeviceProfile, ...]:
    return tuple(p for p in PROFILES.values() if tier in p.tiers)


def _normalize(entries: Any) -> list[tuple[str, dict[str, Any]]]:
    """``["a", {"profile": "b", "knob": 1}]`` -> ``[("a", {}), ("b", {"knob": 1})]`` (a bare string is one profile)."""
    if entries is None:
        return []
    if isinstance(entries, str | dict):
        entries = [entries]
    if not isinstance(entries, list | tuple):
        raise DeviceProfileError(f"device_profiles must be a list of profile names, got {entries!r}")
    out: list[tuple[str, dict[str, Any]]] = []
    for entry in entries:
        if isinstance(entry, str):
            out.append((entry, {}))
        elif isinstance(entry, dict) and isinstance(entry.get("profile"), str):
            out.append((entry["profile"], {k: v for k, v in entry.items() if k != "profile"}))
        else:
            raise DeviceProfileError(f"a device profile is a name or {{'profile': name, ...}}, got {entry!r}")
    return out


def _expand(name: str, overrides: dict[str, Any], _stack: tuple[str, ...] = ()) -> list[tuple[str, dict[str, Any]]]:
    """The (leaf profile name, its knobs) pairs a name stands for, with overrides applied."""
    profile = PROFILES.get(name)
    if profile is None:
        raise UnknownProfileError(f"unknown device profile {name!r}; known profiles: {', '.join(sorted(PROFILES))}")
    if name in _stack:
        raise DeviceProfileError(f"device profile {name!r} includes itself")
    bad = sorted(set(overrides) - set(profile.knobs))
    if bad:
        raise DeviceProfileError(
            f"device profile {name!r} has no knob(s) {bad}; it sets {sorted(profile.knobs) or 'none of its own'}"
        )
    pairs: list[tuple[str, dict[str, Any]]] = []
    for inner in profile.includes:
        pairs.extend(_expand(inner, {}, (*_stack, name)))
    if profile.knobs:
        pairs.append((name, {**profile.knobs, **overrides}))
    return pairs


@dataclass(frozen=True)
class ResolvedProfiles:
    """A validated composition of profiles: one merged knob dict per device kind, plus how each tier applies it."""

    names: tuple[str, ...]
    thermostat: dict[str, Any]
    fan: dict[str, Any]

    def __bool__(self) -> bool:
        return bool(self.names)

    # ------------------------------------------------------------------ FakeHass tier
    def fakehass_config(self) -> dict[str, Any]:
        """The scenario ``config`` keys these profiles set (applied under the scenario's own config)."""
        out: dict[str, Any] = {}
        t = self.thermostat
        if t.get("reports_hvac_action") is False:
            out["thermostat_reports_hvac_action"] = False
        if t.get("fan_modes"):
            out["thermostat_fan_modes"] = list(t["fan_modes"])
        return out

    def apply_fakehass(
        self,
        fake_hass: Any,
        climate_entity: str | None,
        *,
        fan_entity: str | None = None,
        temp_unit: str = "fahrenheit",
    ) -> None:
        """Set the profiles' knobs on a ``FakeHass`` (the thermostat's and, when given, the fan's entity)."""
        t = self.thermostat
        if t and climate_entity is None:
            raise DeviceProfileError(f"device profiles {list(self.names)} need a climate entity")
        if t:
            for quirk in t.get("quirks", ()):
                fake_hass.set_entity_quirk(climate_entity, quirk)
            if "echo_delay_s" in t:
                fake_hass.set_echo_delay(climate_entity, t["echo_delay_s"])
            if "mode_echo_delay_s" in t:
                fake_hass.set_mode_echo_delay(climate_entity, t["mode_echo_delay_s"])
            if t.get("setpoint_step") is not None:
                fake_hass.set_setpoint_step(climate_entity, _step(t["setpoint_step"], temp_unit))
            if "readback_drift" in t:
                offset, delay = t["readback_drift"]
                fake_hass.set_setpoint_drift(climate_entity, offset, delay)
            if "temp_range_f" in t:
                lo, hi = (_f_to_unit(v, temp_unit) for v in t["temp_range_f"])
                fake_hass.set_temp_range(climate_entity, lo, hi)
        if self.fan:
            if fan_entity is None:
                raise DeviceProfileError(f"device profiles {list(self.names)} need a fan entity (config 'fan_entity')")
            if self.fan.get("ignores_off"):
                fake_hass.set_entity_quirk(fan_entity, Q_IGNORES_OFF)

    # ------------------------------------------------------------------ real-HA tier
    def realha_sim_config(self) -> dict[str, Any]:
        """The ``ca_dev_thermostat_sim`` config-entry keys these profiles need before the entity is created."""
        t = self.thermostat
        out: dict[str, Any] = {}
        if t.get("reports_hvac_action") is False:
            out["report_hvac_action"] = False
        if t.get("fan_modes"):
            out["fan_modes"] = list(t["fan_modes"])
            out["fan_on_value"] = t["fan_on_value"]
            out["fan_off_value"] = t["fan_off_value"]
        native = t.get("native_unit", "fahrenheit")
        if native != "fahrenheit":
            out["native_unit"] = native
        if t.get("setpoint_step") is not None:
            out["setpoint_step"] = _step(t["setpoint_step"], native)
        if "temp_range_f" in t:
            out["min_temp_f"], out["max_temp_f"] = t["temp_range_f"]
        quirks = set(t.get("quirks", ()))
        if Q_MODE_KWARG_IGNORED in quirks:
            out["mode_kwarg_ignored"] = True
        if Q_REJECTS_SETPOINT_WHILE_OFF in quirks:
            out["reject_setpoint_while_off"] = True
        return out

    def apply_realha_sim(self, sim: Any) -> None:
        """Runtime setters on the live ``SimulatedThermostat`` (the knobs that are not entry keys)."""
        t = self.thermostat
        echo, mode_echo = t.get("echo_delay_s"), t.get("mode_echo_delay_s")
        if echo is not None and mode_echo is not None and echo != mode_echo:
            raise ProfileConflictError(
                "the real-HA dev thermostat delays setpoint and mode echoes together: "
                f"echo_delay_s={echo} and mode_echo_delay_s={mode_echo} differ"
            )
        if echo is not None or mode_echo is not None:
            sim.set_echo_delay(echo if echo is not None else mode_echo)
        if "readback_drift" in t:
            offset, delay = t["readback_drift"]
            sim.set_setpoint_drift(offset, delay)
        if Q_NETATMO_LIKE in t.get("quirks", ()):
            sim.set_netatmo_like(True)
            sim.set_refuses_heat_from_off(Q_REFUSES_HEAT_FROM_OFF in t.get("quirks", ()))
            sim._hvac_mode = type(sim._hvac_mode)("auto")  # the valve reports its schedule mode
            sim.async_write_ha_state()

    def whf_options(self) -> dict[str, Any]:
        """``WholeHouseFan`` options: ``ignore_off`` and ``state_lag`` ((on_s, off_s) or None)."""
        return {"ignore_off": bool(self.fan.get("ignores_off")), "state_lag": self.fan.get("state_lag")}

    def validate_tier(self, tier: str) -> None:
        """Raise unless every named profile models ``tier``."""
        for name in self.names:
            if tier not in PROFILES[name].tiers:
                raise ProfileConflictError(
                    f"device profile {name!r} is not modelled in the {tier} tier (it supports {PROFILES[name].tiers})"
                )


def _step(step: Any, unit: str) -> float:
    return NATIVE_STEP[unit] if step == "native" else float(step)


def _f_to_unit(value_f: float, unit: str) -> float:
    return round((value_f - 32.0) / 1.8, 4) if unit == "celsius" else float(value_f)


def resolve(entries: Any, *, tier: str | None = None) -> ResolvedProfiles:
    """Validate and compose ``entries`` (names or ``{"profile": name, knob: value}``)."""
    names: list[str] = []
    merged: dict[str, tuple[dict[str, Any], dict[str, str]]] = {
        DEVICE_THERMOSTAT: ({}, {}),
        DEVICE_FAN: ({}, {}),
    }
    for name, overrides in _normalize(entries):
        if name not in names:
            names.append(name)
        for leaf, knobs in _expand(name, overrides):
            knob_values, owners = merged[PROFILES[leaf].device]
            for key, value in knobs.items():
                if key == "quirks":
                    knob_values["quirks"] = tuple(dict.fromkeys((*knob_values.get("quirks", ()), *value)))
                    owners.setdefault(key, leaf)
                elif key in knob_values and knob_values[key] != value:
                    raise ProfileConflictError(
                        f"device profiles {owners[key]!r} and {leaf!r} both set {key!r} "
                        f"({knob_values[key]!r} vs {value!r}); they cannot be combined"
                    )
                else:
                    knob_values[key] = value
                    owners.setdefault(key, leaf)
    resolved = ResolvedProfiles(tuple(names), merged[DEVICE_THERMOSTAT][0], merged[DEVICE_FAN][0])
    if tier is not None:
        resolved.validate_tier(tier)
    return resolved


def apply_to_fake_hass(
    fake_hass: Any,
    climate_entity: str | None,
    *profiles: Any,
    fan_entity: str | None = None,
    temp_unit: str = "fahrenheit",
) -> ResolvedProfiles:
    """The unit-test helper: ``apply_to_fake_hass(hass, ENTITY, "sensi_like", "cloud_late_echo")``.

    Config-level knobs (``fakehass_config()``: no hvac_action, fan vocabulary) are read when the engine is built, so
    for those resolve first and pass them in:
    ``build_headless_engine(config={..., **resolve([...]).fakehass_config()})``.
    """
    resolved = resolve(list(profiles), tier=TIER_FAKEHASS)
    resolved.apply_fakehass(fake_hass, climate_entity, fan_entity=fan_entity, temp_unit=temp_unit)
    return resolved
