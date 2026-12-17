"""Room sensors of a zone: the stored list and its validation rules (Issue #1353, R3a PR 1).

Occupant view: a zone can list up to ``MAX_ROOMS`` extra temperature sensors, one per room ("Office",
"Kids' room"), so a later release can say per room whether it needs heat or cooling. This release only
stores the list; nothing reads it for control, learning or display yet. Spec: ``docs/rooms-spec.md``.

Storage (one-way, owner approved 2026-12-03): ``entry.data["rooms"]`` is a list of
``{"id": <uuid4 hex>, "name": str, "sensor": <sensor entity id>}``, at most ``MAX_ROOMS`` long. The id is
assigned when a room is added and never changes (future entity unique ids are built from it). A field
this release does not know (a later release's "drives" or own range) is kept when the room is saved
again. Older releases ignore the key; readers use ``stored_rooms`` (missing or malformed -> ``[]``).

Pure and hass-free: the options flow (``config_flow.py``) looks up the sensor's state and the
thermostat's own sensors and passes plain values in.
"""

from __future__ import annotations

import unicodedata
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from homeassistant.const import UnitOfTemperature

from .const import TEMP_SOURCE_INPUT_NUMBER, TEMP_SOURCE_SENSOR

CONF_ROOMS = "rooms"
MAX_ROOMS = 10
ROOM_NAME_MAX_LENGTH = 40
# The fields the options form writes; any other stored field on a room is kept as it is.
ROOM_FIELDS = ("id", "name", "sensor")
# Issue #1920 (one-way, owner approved): ``fireplace`` (bool) marks the room the zone's fireplace is in. Stored only as
# ``True``; absent (every room saved before 1.0.54) reads as False. An older release ignores it.
CONF_ROOM_FIREPLACE = "fireplace"
# Unicode categories a name may not contain: control, format (zero-width, bidi overrides), line/paragraph separators.
FORBIDDEN_NAME_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})
# Units a numeric reading may carry to count as a temperature when the sensor has no device class.
TEMPERATURE_UNITS = frozenset(unit.value for unit in UnitOfTemperature)


def stored_rooms(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The zone's rooms, in stored order: ``[]`` when the key is missing (an entry from before rooms) or not a list.

    An entry that is not a dict with a string ``id`` is skipped (never shown, never counted).
    """
    raw = config.get(CONF_ROOMS, [])
    if not isinstance(raw, list):
        return []
    return [dict(room) for room in raw if isinstance(room, dict) and isinstance(room.get("id"), str)]


# Issue #1930: the id a chart row's ``steer_by`` (and the Rooms payload's ``steering_now``) gives the bedroom (sleep)
# sensor when no room holds it.
BEDROOM_SENSOR_STEER_ID = "bedroom_sensor"


def bedroom_room_id(config: Mapping[str, Any]) -> str | None:
    """The id of the room whose sensor is the zone's bedroom (sleep) sensor, or None (no such room or no sensor)."""
    sensor = config.get("sleep_indoor_temp_entity")
    if not isinstance(sensor, str) or not sensor:
        return None
    return next((str(r["id"]) for r in stored_rooms(config) if r.get("sensor") == sensor), None)


def main_indoor_entity(config: Mapping[str, Any]) -> str:
    """The entity that is the zone's main indoor temperature: the configured indoor sensor (or ``input_number``) when
    that is the source, else the thermostat (its ``current_temperature``). Empty when neither is set. The one copy the
    live room offset, the balance panel, the overlap log and the options form all use. Never the sleep-window swap."""
    if config.get("indoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
        return str(config.get("indoor_temp_entity") or "")
    return str(config.get("climate_entity") or "")


def normalize_room_name(raw: object) -> str:
    """The name as stored: Unicode NFC, surrounding whitespace removed."""
    return unicodedata.normalize("NFC", raw).strip() if isinstance(raw, str) else ""


def room_name_error(name: str, rooms: Sequence[Mapping[str, Any]], editing_id: str | None) -> str | None:
    """The ``strings.json`` error for a normalized room name, or None when it is acceptable.

    Required; at most ``ROOM_NAME_MAX_LENGTH`` characters; no control, format (zero-width, bidi override) or
    line/paragraph separator characters (so a name of only such characters is refused too); unique within the
    zone after NFC normalisation, ignoring case.
    """
    if not name:
        return "room_name_required"
    if len(name) > ROOM_NAME_MAX_LENGTH or any(unicodedata.category(ch) in FORBIDDEN_NAME_CATEGORIES for ch in name):
        return "room_name_invalid"
    folded = normalize_room_name(name).casefold()
    if any(normalize_room_name(r.get("name")).casefold() == folded for r in rooms if r.get("id") != editing_id):
        return "room_name_duplicate"
    return None


def is_temperature_sensor(device_class: str | None, unit: str | None, state: str | None) -> bool:
    """A temperature device class, or a numeric reading in a temperature unit (a sensor with no class)."""
    if device_class == "temperature":
        return True
    if unit not in TEMPERATURE_UNITS or state is None:
        return False
    try:
        float(state)
    except ValueError:
        return False
    return True


def room_sensor_error(
    sensor: str,
    rooms: Sequence[Mapping[str, Any]],
    editing_id: str | None,
    *,
    exists: bool,
    is_temperature: bool,
    main_sensor: str | None,
    outdoor_sensor: str | None,
    companions: Sequence[str],
) -> str | None:
    """The ``strings.json`` error for a room's sensor, or None when it is acceptable.

    The sensor must exist and read temperature. It must not be the zone's main indoor sensor or one of the
    thermostat's own temperature sensors (both already feed the zone), the zone's outdoor sensor, or another
    room's sensor. The bedroom (sleep) sensor is allowed (owner decision Q7): listing it gives it a room output.
    """
    if not exists:
        return "room_sensor_not_found"
    if not is_temperature:
        return "room_sensor_not_temperature"
    if main_sensor and sensor == main_sensor:
        return "room_sensor_is_main"
    if outdoor_sensor and sensor == outdoor_sensor:
        return "room_sensor_is_outdoor"
    if sensor in companions:
        return "room_sensor_is_companion"
    if any(r.get("sensor") == sensor for r in rooms if r.get("id") != editing_id):
        return "room_sensor_duplicate"
    return None


def room_has_fireplace(room: Mapping[str, Any]) -> bool:
    """True when the room is marked "Has the fireplace" (only a stored ``True`` counts)."""
    return room.get(CONF_ROOM_FIREPLACE) is True


def fire_room(rooms: Sequence[Mapping[str, Any]], fireplace_room_sensor: object) -> Mapping[str, Any] | None:
    """The room the zone's fireplace is in, or None (Issue #1920).

    The first room marked "Has the fireplace"; with none marked, the room whose temperature sensor is the zone's
    Fireplace Room Sensor (so a zone set up before 1.0.54 needs no change). None when neither applies.
    """
    for room in rooms:
        if room_has_fireplace(room):
            return room
    if isinstance(fireplace_room_sensor, str) and fireplace_room_sensor:
        for room in rooms:
            if room.get("sensor") == fireplace_room_sensor:
                return room
    return None


def fireplace_form_error(fireplace: bool, rooms: Sequence[Mapping[str, Any]], editing_id: str | None) -> str | None:
    """The ``strings.json`` error for the Rooms form's "Has the fireplace", or None: only one room can have it."""
    if fireplace and any(room_has_fireplace(r) for r in rooms if r.get("id") != editing_id):
        return "room_fireplace_duplicate"
    return None


def fireplace_fields(fireplace: bool) -> dict[str, Any]:
    """The field to store for "Has the fireplace": ``{"fireplace": True}`` when ticked, none when not (the default)."""
    return {CONF_ROOM_FIREPLACE: True} if fireplace else {}


def build_room(existing: Mapping[str, Any] | None, name: str, sensor: str) -> dict[str, Any]:
    """The room to store: a new uuid when adding; when editing, the existing id plus every field the form hides."""
    kept = {k: v for k, v in (existing or {}).items() if k not in ROOM_FIELDS}
    room_id = existing["id"] if existing is not None else uuid.uuid4().hex
    return {**kept, "id": room_id, "name": name, "sensor": sensor}
