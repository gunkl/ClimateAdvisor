"""Repairs flows for Climate Advisor."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import selector

from .config_flow import _weather_forecast_warnings, commit_zone_settings
from .const import DOMAIN, ISSUE_THERMOSTAT_RECALIBRATION

if TYPE_CHECKING:
    import probatio as vol
    from homeassistant.components.repairs import RepairsFlowResult
    from homeassistant.config_entries import ConfigEntry
else:
    import voluptuous as vol


def _resolve_target_entry(hass: HomeAssistant, entry_id: str | None) -> tuple[ConfigEntry | None, str | None]:
    """Resolve ``(entry, entry_id)`` for a repair flow (Issue #812).

    Prefers the ``entry_id`` captured on the issue at creation time (via
    ``ir.async_create_issue(..., data={"entry_id": ...})``) over the previous
    "first config entry" fallback — this is the actual fix for the bug where
    a 2+ zone install's Repairs "Fix" button always patched/reloaded
    ``hass.config_entries.async_entries(DOMAIN)[0]`` regardless of which
    zone's issue was actually being fixed.

    Falls back to the old single-zone behavior
    (``hass.config_entries.async_entries(DOMAIN)[0]``) only when no
    ``entry_id`` was supplied — e.g. a stale issue instance raised by a
    pre-#812 version of this integration that's still open across an
    upgrade, or a caller/test that constructs the flow directly without one.
    For a single-zone install this is a no-op change: there is only ever one
    possible entry to fall back to.

    Returns ``(None, entry_id)`` when ``entry_id`` is known but no longer
    resolves to a live config entry (the zone was removed after the issue
    was raised) — callers use the still-known ``entry_id`` to clear the now
    orphaned Repairs card even though there's nothing left to fix, rather
    than crashing or leaving the card stuck open forever.
    """
    if entry_id is not None:
        return hass.config_entries.async_get_entry(entry_id), entry_id
    entries = hass.config_entries.async_entries(DOMAIN)
    entry = entries[0] if entries else None
    return entry, (entry.entry_id if entry else None)


def _issue_placeholders(flow: RepairsFlow) -> dict[str, str] | None:
    """The placeholders of the notice a fix step belongs to, for its own text (None when unknown)."""
    try:
        issue_id = flow.issue_id
    except AttributeError:  # a flow built outside the flow manager (tests) has no issue
        return None
    issue = ir.async_get(flow.hass).async_get_issue(DOMAIN, issue_id) if isinstance(issue_id, str) else None
    return dict(issue.translation_placeholders or {}) if issue is not None else None


class WeatherEntityRepairFlow(RepairsFlow):
    """Repair flow to select a new weather entity."""

    def __init__(self, entry_id: str | None = None) -> None:
        """Store the entry_id captured when the issue was raised (Issue #812)."""
        self._entry_id = entry_id

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Handle the repair step."""
        if user_input is not None and "weather_entity" in user_input:
            weather_entity = user_input["weather_entity"]

            # Validate the selected entity exists
            if not self.hass.states.get(weather_entity):
                return self.async_show_form(
                    step_id="init",
                    data_schema=vol.Schema(
                        {
                            vol.Required("weather_entity"): selector.EntitySelector(
                                selector.EntitySelectorConfig(domain="weather")
                            ),
                        }
                    ),
                    errors={"weather_entity": "entity_not_found"},
                )

            # Update the config entry with the new weather entity — resolved
            # via the entry_id captured on the issue (Issue #812), not
            # "whichever zone happens to be first".
            entry, entry_id = _resolve_target_entry(self.hass, self._entry_id)
            if entry is not None:
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "weather_entity": weather_entity}
                )
                # Defer the reload so the integration isn't torn down mid-flow.
                # Issue #1116: async_schedule_reload is HA's documented API for an
                # integration to reload its own entry (Teardown Contract) — not a bare
                # hass.async_create_task of async_reload.
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
            if entry_id is not None:
                ir.async_delete_issue(self.hass, DOMAIN, f"weather_entity_not_found_{entry_id}")

            return self.async_create_entry(title="", data={})

        # Issue #1864: the text names the missing entity ({entity_id}), so pass the notice's own placeholders.
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required("weather_entity"): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="weather")
                    ),
                }
            ),
            description_placeholders=_issue_placeholders(self),
        )


class ReloadNeededRepairFlow(RepairsFlow):
    """Repair flow offering to reload Climate Advisor to apply saved-but-pending settings.

    Raised by ClimateAdvisorOptionsFlow._commit_section() (Issue #573) every time
    an options-flow section is saved — the write is immediate, but the running
    coordinator/AI client only pick up the change on an actual reload. Rather
    than build a dedicated in-flow reload control (HA's menu-step UI can't
    render a real button, and a form step allows only one submit action — see
    #573's design history), this points at HA's own generic "Reload" action,
    which the confirm step here performs directly.
    """

    def __init__(self, entry_id: str | None = None) -> None:
        """Store the entry_id captured when the issue was raised (Issue #812)."""
        self._entry_id = entry_id

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Confirm and reload."""
        if user_input is not None:
            entry, entry_id = _resolve_target_entry(self.hass, self._entry_id)
            if entry is not None:
                await self.hass.config_entries.async_reload(entry.entry_id)
            if entry_id is not None:
                ir.async_delete_issue(self.hass, DOMAIN, f"reload_needed_{entry_id}")
            return self.async_create_entry(title="", data={})

        return self.async_show_form(step_id="init", data_schema=vol.Schema({}))


class WeatherNoForecastRepairFlow(RepairsFlow):
    """Fix step for "weather service gives no forecast" (Issues #1860, #1864): pick another weather service.

    Owner decision 2026-12-09: a fix step only shows the right setting, prefilled with the current value and
    explained, and the occupant saves it; nothing is written without that. Saving goes through
    ``config_flow.commit_zone_settings``, exactly as the Core Settings screen saves it (a "reload needed" notice
    follows). A weather service that gives no forecast either is warned about once, as on that screen.
    """

    def __init__(self, entry_id: str | None = None) -> None:
        """Store the entry_id captured when the issue was raised."""
        self._entry_id = entry_id
        self._acknowledged: str | None = None

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Show the weather service setting; save the occupant's choice."""
        entry, _entry_id = _resolve_target_entry(self.hass, self._entry_id)
        if entry is None:
            return self.async_create_entry(title="", data={})
        current = entry.data.get("weather_entity")
        errors: dict[str, str] = {}
        # Home Assistant opens a fix flow with ``{"issue_id": ...}`` as the first input; only a submit has the field.
        if user_input is not None and "weather_entity" in user_input:
            chosen = user_input["weather_entity"]
            warnings = _weather_forecast_warnings(self.hass, chosen)
            if warnings and self._acknowledged != chosen:
                self._acknowledged = chosen
                errors = warnings
            else:
                commit_zone_settings(self.hass, entry, {**entry.data, "weather_entity": chosen})
                return self.async_create_entry(title="", data={})
            current = chosen
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required("weather_entity", default=current): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="weather")
                    ),
                }
            ),
            errors=errors,
            description_placeholders=_issue_placeholders(self),
        )


class ThermostatRecalRepairFlow(RepairsFlow):
    """Fix step of the recalibration notice (Issues #1676, #1880): Home Assistant's core pattern (Shelly, Z-Wave JS,
    Synology DSM) of a menu with an Ignore choice, for a notice with nothing to set in Climate Advisor.

    * "It's been fixed" (the furnace was serviced): the notice is deleted now (Home Assistant deletes a notice whose
      fix step finishes); the next trip raises a new notice that shows.
    * "Ignore until it stops and comes back": ignored (as Home Assistant's own Ignore); deleted after
      ``RECAL_ISSUE_QUIET_DAYS`` without a trip, so the problem's next return shows again.
    * "Ignore forever": ignored, plus a flag on the zone so the quiet-spell delete skips it. Home Assistant's Unignore
      undoes it (the coordinator drops the flag when it sees the notice un-ignored).
    """

    def __init__(self, entry_id: str | None = None) -> None:
        """Store the entry_id captured when the issue was raised."""
        self._entry_id = entry_id

    def _target_issue_id(self) -> str:
        issue_id = getattr(self, "issue_id", None)
        if isinstance(issue_id, str):
            return issue_id
        return f"{ISSUE_THERMOSTAT_RECALIBRATION}_{self._entry_id or 'default'}"

    def _set_forever(self, forever: bool) -> None:
        """Tell the zone's coordinator (when it is loaded) whether the occupant chose "Ignore forever"."""
        entry, _entry_id = _resolve_target_entry(self.hass, self._entry_id)
        coordinator = getattr(entry, "runtime_data", None) if entry is not None else None
        setter = getattr(coordinator, "set_recal_notice_ignore_forever", None)
        if callable(setter):
            setter(forever)

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """The three choices."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["fixed", "ignore_until_back", "ignore_forever"],
            description_placeholders=_issue_placeholders(self),
        )

    async def async_step_fixed(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """It's been fixed: finishing the flow deletes the notice (Home Assistant's repairs flow manager)."""
        self._set_forever(False)
        ir.async_delete_issue(self.hass, DOMAIN, self._target_issue_id())
        return self.async_create_entry(data={})

    async def async_step_ignore_until_back(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Ignore until the trips stop and come back (the same as Home Assistant's own Ignore)."""
        self._set_forever(False)
        ir.async_ignore_issue(self.hass, DOMAIN, self._target_issue_id(), True)
        return self.async_abort(reason="issue_ignored")

    async def async_step_ignore_forever(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Ignore for good: the flag is set before the ignore, so the registry update sees it already set."""
        self._set_forever(True)
        ir.async_ignore_issue(self.hass, DOMAIN, self._target_issue_id(), True)
        return self.async_abort(reason="issue_ignored")


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data: dict | None) -> RepairsFlow:
    """Create a fix flow for the given issue.

    ``data`` is the dict passed to ``ir.async_create_issue(..., data=...)`` at
    issue-creation time (HA's RepairsFlowManager reads it off the persisted
    issue and forwards it here — see ``homeassistant/components/repairs/
    issue_handler.py``: ``flow = await platform.async_create_fix_flow(hass,
    issue_id, issue.data)``). Issue #812 uses it to carry ``entry_id`` so the
    fix flow targets the exact zone the issue was raised for.

    Issue ids for these two issue types are entry-scoped as of Issue #812
    (``f"weather_entity_not_found_{entry_id}"`` /
    ``f"reload_needed_{entry_id}"``) — matched here by prefix. The bare,
    unscoped literals are also still matched for backward compatibility with
    any issue instance raised by a pre-#812 version of this integration that
    is still open across an upgrade (see the one-time migration cleanup in
    ``__init__.py::async_setup_entry``, which clears those old ids outright —
    this fallback only covers the narrow race of a user clicking "Fix" before
    that cleanup has run).
    """
    if issue_id == "weather_entity_not_found" or issue_id.startswith("weather_entity_not_found_"):
        entry_id = data.get("entry_id") if data else None
        return WeatherEntityRepairFlow(entry_id)
    if issue_id.startswith("weather_no_forecast_"):
        entry_id = data.get("entry_id") if data else None
        return WeatherNoForecastRepairFlow(entry_id)
    if issue_id.startswith(f"{ISSUE_THERMOSTAT_RECALIBRATION}_"):
        entry_id = data.get("entry_id") if data else None
        return ThermostatRecalRepairFlow(entry_id or issue_id.removeprefix(f"{ISSUE_THERMOSTAT_RECALIBRATION}_"))
    if issue_id == "reload_needed" or issue_id.startswith("reload_needed_"):
        entry_id = data.get("entry_id") if data else None
        return ReloadNeededRepairFlow(entry_id)
    return ConfirmRepairFlow()
