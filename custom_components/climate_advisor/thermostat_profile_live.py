"""What the zone's thermostat was seen to do, in the running zone (Issues #1566-#1569).

Occupant view: thermostats differ in what a fan mode does and in whether they tell when they heat or cool. Climate
Advisor learns both from the thermostat's own reports, keeps them per device, and says so when a thermostat never
reports a run.

``thermostat_profile`` holds the rules and the store. This part looks at the thermostat every 5 minutes and answers for
the zone. It never commands anything.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import i18n
from .const import THERMOSTAT_NO_ACTION_NOTICE_S
from .hvac_action import is_hvac_compressor_active
from .thermostat_profile import (
    FanProfile,
    ThermostatIdentity,
    ThermostatProfile,
    ThermostatProfileStore,
    evidence_kind,
    live_fan_profile,
)
from .zone_part import ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class ThermostatProfileLive(ZonePart):
    """One zone's thermostat as observed. Event loop only.

    Its two saved values keep their own keys and places in the zone's state file, so the coordinator calls
    ``reports_to_state`` / ``restore_reports`` and ``profiles_to_state`` / ``restore_profiles`` there: the reports come
    back before yesterday's record is closed, whose cost depends on them.
    """

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        # Owner decision 2026-11-13: a run exists only when the thermostat reports heating/cooling. For the notice of a
        # thermostat that never does: the climate entity watched, the heat/cool-mode seconds since its last
        # heating/cooling report, and whether it ever reported one (saved as ``hvac_action_report``).
        self._report_watch: dict[str, Any] = {}
        # What this zone's thermostat(s) were observed to do, per device fingerprint (saved as ``thermostat_profiles``);
        # the timestamp of the last evidence sample; the last profile line logged.
        self._profiles = ThermostatProfileStore()
        self._last_ts: float | None = None
        self._logged: tuple[Any, ...] | None = None

    # ---- what is saved ----

    def reports_to_state(self) -> dict[str, Any]:
        return {k: v for k, v in self._report_watch.items() if k != "last_ts"}

    def restore_reports(self, raw: Any) -> None:
        """Take over whether the thermostat reports its runs, for the same climate entity only."""
        if isinstance(raw, dict) and raw.get("entity") == self.host.config.get("climate_entity"):
            self._report_watch = {
                "entity": raw.get("entity"),
                "unreported_s": float(raw.get("unreported_s") or 0.0),
                "ever_reported": bool(raw.get("ever_reported", False)),
            }

    def profiles_to_state(self) -> dict[str, Any]:
        return self._profiles.to_dict()

    def restore_profiles(self, raw: Any) -> None:
        """Take over what each thermostat's fan modes were observed to do, kept across restarts and releases."""
        if isinstance(raw, dict):
            self._profiles.load(raw)

    # ---- does it report its runs ----

    def reports_runs(self) -> bool:
        """This climate entity has reported heating/cooling (so a run can follow its fan lead-in, Issue #1535)."""
        watch = self._report_watch
        return bool(watch.get("ever_reported")) and watch.get("entity") == self.host.config.get("climate_entity")

    def note_run_reported(self) -> None:
        """The thermostat reported heating/cooling: it is not a thermostat that never does."""
        entity = self.host.config.get("climate_entity")
        self._report_watch = {"entity": entity, "unreported_s": 0.0, "ever_reported": True}

    def tick_report_watch(self) -> None:
        """5-minute tick: count the time a thermostat that has NEVER reported heating/cooling spends in a heating or
        cooling mode. Once this climate entity has reported a run it is never counted again (verification 2026-11-13:
        idle time of a reporting thermostat during a mild spell or a vacation raised a false notice)."""
        entity = self.host.config.get("climate_entity")
        state = self.host.hass.states.get(entity) if entity else None
        now = dt_util.now().timestamp()
        watch = dict(self._report_watch)
        if watch.get("entity") != entity:
            watch = {"entity": entity, "unreported_s": 0.0, "ever_reported": False}
        last = watch.get("last_ts")
        watch["last_ts"] = now
        if state is not None and is_hvac_compressor_active(state.attributes.get("hvac_action", "")):
            watch.update(unreported_s=0.0, ever_reported=True)
        elif watch.get("ever_reported"):
            pass  # this thermostat reports its runs: idle time in a heating mode (a mild spell) is not "unreported"
        elif state is not None and state.state in ("heat", "cool", "heat_cool", "auto") and isinstance(last, float):
            watch["unreported_s"] = float(watch.get("unreported_s") or 0.0) + max(0.0, min(now - last, 900.0))
        self._report_watch = watch

    def no_report_notice(
        self, decisions: str | None = None, engine_learning: str | None = None
    ) -> dict[str, Any] | None:
        """Occupant notice for a thermostat that has never reported when it heats or cools, or None (owner 2026-11-13).

        Shown once this climate entity, never having reported ``heating``/``cooling``, has spent
        THERMOSTAT_NO_ACTION_NOTICE_S (3 days) in a heating/cooling mode; never for an entity that has reported a run.
        Climate Advisor then measures no runtime and learns no heating/cooling rate from it; the notice names what the
        decisions use instead: ``decisions`` (the primary engine in control when it is not v3), the defaults while
        ``engine_learning`` (a primary engine that is not ready yet: the decisions use the blank default model), else
        the rates learned before or the defaults."""
        watch = self._report_watch
        if watch.get("entity") != self.host.config.get("climate_entity") or watch.get("ever_reported"):
            return None
        if float(watch.get("unreported_s") or 0.0) < THERMOSTAT_NO_ACTION_NOTICE_S:
            return None
        cache = getattr(getattr(getattr(self.host, "learning", None), "_state", None), "thermal_model_cache", None)
        cache = cache if isinstance(cache, dict) else {}
        rate_prior = cache.get("rate_prior")
        rp: dict[str, Any] = rate_prior if isinstance(rate_prior, dict) else {}
        learned = any(
            isinstance(rp.get(f"k_active_{m}"), dict) or (cache.get(f"observation_count_{m}") or 0) > 0
            for m in ("heat", "cool")
        )
        if decisions:
            in_use = str(decisions)
            use = i18n.Msg("status.thermostat_notice.use_engine", engine=str(decisions))
        elif engine_learning:
            in_use = "default"
            use = i18n.Msg("status.thermostat_notice.use_defaults_learning", engine=str(engine_learning))
        elif learned:
            in_use = "learned"
            use = i18n.Msg("status.thermostat_notice.use_learned")
        else:
            in_use = "default"
            use = i18n.Msg("status.thermostat_notice.use_defaults")
        msg = i18n.Msg("status.thermostat_notice.text", use=use)
        # English text: this row also feeds the AI context (D9); ``text_msg`` is what a surface renders in the
        # viewer's language.
        return {"rate_in_use": in_use, "ever_reported": False, "text": i18n.render_en(msg), "text_msg": msg.to_wire()}

    # ---- what its fan modes do ----

    def fan_profile(self) -> FanProfile:
        """Issue #1556/#1566: what each of the live thermostat's fan modes does -- learned evidence over the name guess.

        The one source every fan_mode read and write uses (the engine reaches it through ``_fan_profile_provider``).
        """
        entity = self.host.config.get("climate_entity")
        if self.host.sources.router is not None:
            entity = self.host.controlled_thermostat()  # Issue #1546: fan writes go to the source in use
        hass = self.host.hass
        state = hass.states.get(entity) if entity else None
        return live_fan_profile(self._profiles, state)

    def _identity(self, entity: str) -> ThermostatIdentity:
        """Issue #1568: the configured thermostat's fingerprint -- its device registry entry, else its entity id.

        A replaced thermostat is a new device (a new profile); the same device keeps its profile across a restart,
        an update and a renamed entity. Read-only registry lookups; any failure falls back to the entity id.
        """
        try:
            entry = er.async_get(self.host.hass).async_get(entity)
            device_id = entry.device_id if entry is not None else None
            if isinstance(device_id, str) and device_id:
                device = dr.async_get(self.host.hass).async_get(device_id)
                manufacturer = getattr(device, "manufacturer", None) if device is not None else None
                model = getattr(device, "model", None) if device is not None else None
                return ThermostatIdentity(
                    f"device:{device_id}",
                    manufacturer if isinstance(manufacturer, str) else None,
                    model if isinstance(model, str) else None,
                )
        except Exception:  # noqa: BLE001 - a registry hiccup must not stop learning; the entity id still identifies it
            _LOGGER.debug("Thermostat identity: registry lookup failed for %s", entity, exc_info=True)
        return ThermostatIdentity(f"entity:{entity}")

    def tick_profile(self) -> None:
        """5-minute tick (Issues #1566-#1568): learn what each fan mode does from the thermostat's own reports.

        1. Select the configured thermostat's profile by fingerprint (a swapped device starts fresh and the old one
           is archived; a device seen before is restored; a changed mode list keeps evidence for unchanged modes).
        2. Add the minutes since the last tick to the current fan mode's evidence when ``hvac_action`` reads
           ``fan`` or ``idle`` (heating/cooling carries no fan-mode evidence). Nothing is inferred from temperatures.
        3. Log the profile once whenever a role, a sent value or a problem changes (INFO), and a WARNING while no
           safe fan-off value exists.
        """
        entity: str | None = self.host.config.get("climate_entity")
        router = self.host.sources.router
        if router is not None:
            entity = (
                self.host.controlled_thermostat()
            )  # Issue #1546: the profile of the source in use (each device its own)
        state = self.host.hass.states.get(entity) if entity else None
        if not entity or state is None or state.state in ("unavailable", "unknown"):  # no entity -> no state
            self._last_ts = None  # no reading: do not credit the gap to any mode
            return
        store = self._profiles
        now = dt_util.now()
        attrs = state.attributes
        fan_modes = attrs.get("fan_modes") if isinstance(attrs.get("fan_modes"), (list, tuple)) else None
        identity = self._identity(entity)
        previous = store.active
        change = store.select(identity, fan_modes, now.isoformat())
        if change.kind == "new":
            _LOGGER.info("Thermostat profile started: device=%s fan_modes=%s", identity.label, list(fan_modes or []))
        elif (
            change.kind in ("swapped", "restored")
            and router is not None
            and previous is not None
            and previous.identity.label in {self._identity(e).label for e in router.sources}
        ):
            # Issue #1546: the other heat source took over; each keeps its own profile (not a replaced thermostat)
            _LOGGER.info("Thermostat profile: heat source in use is now device=%s", identity.label)
        elif change.kind in ("swapped", "restored"):
            _LOGGER.warning(
                "Thermostat changed: device=%s (was %s) -- %s; fan_modes=%s",
                identity.label,
                previous.identity.label if previous else "unknown device",
                "restored the profile learned for it earlier" if change.kind == "restored" else "learning it fresh",
                list(fan_modes or []),
            )
        if change.added or change.removed:
            _LOGGER.info(
                "Thermostat fan modes changed: device=%s added=%s removed=%s -- evidence kept for unchanged modes",
                identity.label,
                list(change.added),
                list(change.removed),
            )
        action = attrs.get("hvac_action")
        if action not in (None, "") and store.note_reports_hvac_action():
            _LOGGER.info("Thermostat reports hvac_action: device=%s -- fan modes can be learned", identity.label)
        if str(action).strip().lower() == "fan" and store.note_reports_fan():
            _LOGGER.info("Thermostat reports its blower (hvac_action=fan): device=%s", identity.label)
        # Issue #1566 review H2: in fan_only/dry the system itself runs the blower, whatever the fan mode says.
        kind = evidence_kind(action) if state.state not in ("fan_only", "dry") else None
        last = self._last_ts
        self._last_ts = now.timestamp()
        if kind is not None and isinstance(last, float):
            store.record(attrs.get("fan_mode"), fan=kind, minutes=max(0.0, min(now.timestamp() - last, 900.0)) / 60.0)
        profile = self.profile(identity)
        signature = profile.signature()
        if signature != self._logged:
            self._logged = signature
            _LOGGER.info("Thermostat profile: %s", profile.describe())
            if profile.fan.modes and profile.fan.off_value is None:
                _LOGGER.warning(
                    "Fan control held back: no fan mode on this thermostat is known to leave the blower idle "
                    "(device=%s fan_modes=%s) -- Climate Advisor will not send a fan-off command it cannot trust",
                    identity.label,
                    list(profile.fan.modes),
                )

    def profile(self, identity: ThermostatIdentity | None = None) -> ThermostatProfile:
        """Issue #1569: the configured thermostat in one object -- identity, learned fan roles, declared capabilities
        (through the engine's single accessor) and whether it has reported heating/cooling."""
        if identity is None:
            active = self._profiles.active
            entity_identity = ThermostatIdentity(f"entity:{self.host.config.get('climate_entity')}")
            identity = active.identity if active is not None else entity_identity
        return ThermostatProfile(
            identity=identity,
            fan=self.fan_profile(),
            capabilities=self.host.engine._get_thermostat_capabilities(),
            reports_runs=self.reports_runs(),
        )

    def diagnostics(self) -> dict[str, Any]:
        """Issue #1566: the live profile with its evidence, plus the archived thermostats, for diagnostics."""
        out = self.profile().as_dict()
        out["archived_devices"] = [
            {
                "device": a.identity.label,
                "fan_modes": list(a.fan_modes),
                "last_seen": a.last_seen,
            }
            for a in self._profiles.archived()
        ]
        return out
