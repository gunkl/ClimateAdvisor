"""Linked zones in the running home (Issue #1986): which zones belong together, and what happens when one changes.

Occupant view: a room zone linked to a main zone uses that zone's home/away and high-cost hours (unless told not to), so
they are set up once. A change to the main zone reaches its rooms when the main zone reloads. When the main zone is
deleted, its rooms become ordinary zones that use their own settings again, and a notice says so. While it is disabled
they use their own settings too.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from . import zone_registry
from .const import DOMAIN, ISSUE_LINKED_MAIN_REMOVED
from .linked_zones import LINK_KEYS, follows_occupancy, linked_rooms, main_zone_choices, main_zone_id, running_settings
from .temperature_settings import usable_settings

_LOGGER = logging.getLogger(__name__)


def _zones(hass: HomeAssistant) -> dict[str, Mapping[str, Any]]:
    return {entry.entry_id: entry.data for entry in hass.config_entries.async_entries(DOMAIN)}


def main_choices(hass: HomeAssistant, entry_id: str | None) -> list[tuple[str, str]]:
    """``(entry id, name)`` of the zones this zone can be linked to, in the usual order of zones."""
    allowed = main_zone_choices(_zones(hass), entry_id)
    return [(e.entry_id, e.title) for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id in allowed]


def main_entry(hass: HomeAssistant, data: Mapping[str, Any]) -> ConfigEntry | None:
    """The main zone of a room zone with the settings ``data``; None without a link, or while it is disabled."""
    main_id = main_zone_id(data)
    entry = hass.config_entries.async_get_entry(main_id) if main_id else None
    if entry is None or entry.domain != DOMAIN or entry.disabled_by is not None:
        return None
    return entry


def settings_for(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """The settings a zone runs with (``linked_zones.running_settings``), without unusable numbers."""
    main = main_entry(hass, entry.data)
    return usable_settings(
        running_settings(entry.data, main.data if main is not None and main.entry_id != entry.entry_id else None)
    )


def decide_anew(hass: HomeAssistant, data: Mapping[str, Any], entry_id: str, why: str) -> None:
    """A zone finished loading, was disabled or was deleted: the zones it is linked with decide anew."""
    coordinator = zone_registry.get_coordinator(hass, main_zone_id(data) or entry_id)
    if coordinator is not None:
        coordinator.check_linked_zones(why)


def room_ids(hass: HomeAssistant, main_id: str) -> list[str]:
    """The entry ids of the room zones linked to a main zone."""
    return linked_rooms(_zones(hass), main_id)


def room_titles(hass: HomeAssistant, main_id: str, hidden: Collection[str] = ()) -> list[str]:
    """The names of the room zones linked to a main zone, without the ``hidden`` ones (entry ids)."""
    rooms = {room for room in linked_rooms(_zones(hass), main_id) if room not in hidden}
    return [e.title for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id in rooms]


def update_rooms(hass: HomeAssistant, main_id: str) -> None:
    """The main zone was loaded, reloaded, disabled or deleted: its running room zones take over what changed."""
    for room_id in linked_rooms(_zones(hass), main_id):
        _update_room(hass, room_id)


def _update_room(hass: HomeAssistant, room_id: str) -> None:
    coordinator = zone_registry.get_coordinator(hass, room_id)
    entry = hass.config_entries.async_get_entry(room_id)
    if coordinator is not None and entry is not None:
        coordinator.apply_main_zone_settings(settings_for(hass, entry))
        follow_arrival(hass, entry)


def follow_arrival(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Issue #1981: a room that uses its main zone's home/away gets ready for the same arrival, on its own lead time."""
    # From the entry, not the registry of loaded zones: either zone may still be in its own setup here.
    room = getattr(entry, "runtime_data", None)
    if room is None or room.arrival is None:
        return
    main = main_entry(hass, entry.data)
    source = getattr(main, "runtime_data", None)
    follows = main is not None and main.entry_id != entry.entry_id and follows_occupancy(entry.data, main.data)
    room.arrival.follow(source.arrival if source is not None and follows else None)


def removed_issue_id(entry_id: str) -> str:
    """The Repairs notice of a room zone whose main zone was deleted."""
    return f"{ISSUE_LINKED_MAIN_REMOVED}_{entry_id}"


def unlink_rooms(hass: HomeAssistant, main: ConfigEntry) -> None:
    """The main zone was deleted: its room zones become ordinary zones, each with a notice."""
    for room_id in linked_rooms(_zones(hass), main.entry_id):
        entry = hass.config_entries.async_get_entry(room_id)
        if entry is None:
            continue
        hass.config_entries.async_update_entry(entry, data={k: v for k, v in entry.data.items() if k not in LINK_KEYS})
        _update_room(hass, room_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            removed_issue_id(room_id),
            is_fixable=False,
            is_persistent=False,  # said once: gone after the next restart
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_LINKED_MAIN_REMOVED,
            translation_placeholders={"zone": entry.title, "main": main.title},
        )
        _LOGGER.info("Zone %s is an ordinary zone again: its main zone was deleted", room_id)
