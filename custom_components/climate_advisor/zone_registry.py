"""Zone (config-entry) resolution for Climate Advisor's multi-zone support.

Issue #796 Gap 4: ``api.py``'s ``_get_coordinator(hass)`` used to return
``next(iter(entries.values()))`` — an arbitrary "first" entry HA's dict
iteration happened to hand back — across all 21 of its REST view classes.
This module is the single source of truth for resolving one or more zone
coordinators out of the loaded config entries' ``runtime_data``, following the same precedent as
``fan_status.py``: a small, dependency-light plain-function module (no HA
subclassing) that multiple call sites can share instead of each hand-rolling
the same lookup. The functions carry no module-level globals — the one piece
of across-call bookkeeping (``get_default_coordinator()``'s warning throttle,
see its docstring) is stored under a ``hass.data`` key, scoped to that Home
Assistant instance, the same storage idiom ``log_capture.py``'s
``_HASS_DATA_KEY`` and ``__init__.py``'s ``_PANEL_HASS_DATA_KEY`` already use
for "has this already happened" tracking — not a module-level dict, which
would leak state across HA instances (and tests) sharing one process.

Deliberately NOT placed in ``api.py`` — that would force a future non-REST
caller (the Zone Influence FSM sketched in docs/multi-zone-spec.md) to import
the REST layer just to resolve a coordinator — and NOT in ``__init__.py``,
which is setup/teardown orchestration only; nothing else in this codebase
imports from ``__init__.py``. ``get_coordinator``/``iter_coordinators`` serve
both Gap 4 (dashboard/API resolving the RIGHT entry) and the future Zone
Influence feature (enumerating siblings, resolving one by entry_id) off the
same underlying data.

Issue #1639 (quality scale runtime-data): each zone's coordinator lives on its own config entry
(``entry.runtime_data``, set in ``__init__.py``'s ``async_setup_entry()``), not in ``hass.data[DOMAIN]``. A zone
counts as loaded only while Home Assistant reports its entry LOADED
(``hass.config_entries.async_loaded_entries(DOMAIN)``, already in the stable ``async_entries()`` order). HA
drops ``runtime_data`` itself when the entry unloads, so an unloaded or failed zone can never be resolved here.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import (
    CONF_FAN_ENTITY,
    CONF_FAN_MODE,
    DOMAIN,
    FAN_MODE_BOTH,
    FAN_MODE_WHOLE_HOUSE,
    ISSUE_ZONE_RESOLUTION_AMBIGUOUS,
    ZONE_AMBIGUOUS_QUIET_DAYS,
)
from .fireplace import signal_is_control_entity
from .time_utils import seconds_since

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .coordinator import ClimateAdvisorCoordinator

# Issue #1639: the typed config entry of one zone (``entry.runtime_data`` is its coordinator). A ``type`` alias is
# evaluated lazily, so this module still imports nothing from coordinator.py at run time.
type ClimateAdvisorConfigEntry = ConfigEntry[ClimateAdvisorCoordinator]

_LOGGER = logging.getLogger(__name__)

# Verification fix (Issue #796 Phase C rejection): get_default_coordinator()'s
# ambiguous-zone WARNING used to fire unconditionally on every call. With no
# dashboard zone selector yet (PR9 not shipped), the dashboard's _pollCycle
# sends no entry_id and hits 5 endpoints every 60s — with 2+ zones configured
# that's 5 warnings/min through this path alone, which fully evicted
# log_capture.py's LOG_CAPTURE_CAP=200 ring buffer roughly every 40 seconds,
# silently blanking the AI Investigator's "System Errors/Warnings" section for
# the entire life of any multi-zone install (a real occupant-facing
# regression: the operator loses error visibility, not just noisier logs).
#
# Fix: log at most once per distinct resolved outcome ("token") for a given
# hass instance, via _warn_once() below. A repeated call that resolves to the
# SAME outcome (e.g. the same fallback entry_id, poll after poll) is
# suppressed; a call that resolves to a DIFFERENT outcome (zone set changed,
# or a different one of the three fallback branches fired) still logs, since
# that's new information. clear_ambiguous_issue() clears this state in
# lockstep with the zone_resolution_ambiguous Repairs issue, so the
# next time the ambiguous condition recurs it warns again from a clean slate.
_WARNED_STATE_KEY = "climate_advisor_zone_registry_warned"


def _warn_once(hass: HomeAssistant, token: str, message: str, *args: object) -> bool:
    """Log a WARNING at most once per distinct `token` for this hass instance.

    Re-logs when `token` differs from the last-logged token (a new/changed
    outcome) but suppresses a repeat of the identical outcome. See the
    _WARNED_STATE_KEY comment above for why this exists and why hass.data
    (not a module-level global or a time-based rate limiter) is the storage
    mechanism — no live-clock dependency, and no cross-instance/cross-test
    state leakage.

    Returns True when this call actually logged (a new/changed outcome),
    False when suppressed as a repeat — Issue #813 uses this to raise the
    zone_resolution_ambiguous Repairs issue in lockstep with the log line,
    instead of unconditionally at zone setup regardless of whether ambiguity
    was ever actually hit.
    """
    state = hass.data.setdefault(_WARNED_STATE_KEY, {})
    if state.get("token") == token:
        return False
    state["token"] = token
    _LOGGER.warning(message, *args)
    return True


def reset_warning_state(hass: HomeAssistant) -> None:
    """Clear get_default_coordinator()'s WARNING throttle state.

    Called by ``clear_ambiguous_issue()`` in lockstep with clearing the
    zone_resolution_ambiguous Repairs issue (zone count down to <= 1, or a
    quiet week without such a request, Issue #1880) — so if the ambiguous
    condition recurs later (a zone re-added, a tool sends one again),
    it warns again from a clean slate instead of staying suppressed by a
    token left over from this now-resolved episode. A no-op if no warning
    has been logged yet.
    """
    hass.data.pop(_WARNED_STATE_KEY, None)


def loaded_zones(hass: HomeAssistant) -> dict[str, ClimateAdvisorCoordinator]:
    """Every loaded zone as ``{entry_id: coordinator}``, in the stable ``async_entries()`` order (Issue #1639).

    The one place that reads ``entry.runtime_data``. An entry that is still setting up, unloading, failed or
    disabled is not LOADED, so it is not listed.
    """
    return {
        entry.entry_id: entry.runtime_data
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if getattr(entry, "runtime_data", None) is not None
    }


def get_coordinator(hass: HomeAssistant, entry_id: str) -> ClimateAdvisorCoordinator | None:
    """Resolve one zone's coordinator by entry_id, or None if not found/unloaded."""
    return loaded_zones(hass).get(entry_id)


def iter_coordinators(hass: HomeAssistant) -> Iterable[ClimateAdvisorCoordinator]:
    """All currently-loaded zone coordinators."""
    return loaded_zones(hass).values()


def list_zones(hass: HomeAssistant) -> list[dict[str, str]]:
    """List every loaded zone as ``{"entry_id": ..., "title": ...}``, in stable order.

    Issue #796 PR9 (dashboard zone selector): the frontend needs a stable,
    human-readable list of zones to render the selector row and to decide
    whether to render it at all (``zone_count > 1``, see
    ``ClimateAdvisorStatusView.get()`` in ``api.py``). Ordered via
    ``hass.config_entries.async_entries(DOMAIN)`` — the same stable-order
    precedent already used by ``get_default_coordinator()`` above and by
    ``repairs.py:38,77``. Only entries with a loaded coordinator are included, matching
    ``iter_coordinators()``'s scope (Issue #1639: ``async_loaded_entries()`` keeps that order).
    """
    return [
        {"entry_id": entry.entry_id, "title": entry.title}
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if getattr(entry, "runtime_data", None) is not None
    ]


def resolve_zone_display_name(hass: HomeAssistant, entry_id: str | None) -> str | None:
    """Resolve an entry_id to its human-readable zone title, for display only.

    Issue #976: the AI Investigator report was rendering the raw ``zone_label``
    (``coordinator.zone_label`` — always the config-entry ``entry_id``, an opaque ULID)
    directly to the user, e.g. ``(zone=01KM12CQSGFV91EPEJXSHZ5Y1K)``, instead of the
    human-readable zone name (``entry.title``, Gap 7) the dashboard's own zone selector
    already shows. Falls back to the raw ``entry_id`` when the entry can no longer be
    resolved (removed, reloading, or a lightweight test/harness ``hass`` with no
    ``config_entries``) — the same value callers already saw before this helper existed,
    so nothing regresses.

    Never use this for identity/scoping comparisons — titles are not guaranteed unique
    across zones (see ``config_flow.py``'s ``_suggest_zone_name()`` docstring: "No
    uniqueness check against sibling zone names is performed"), unlike ``entry_id``,
    which is (this is exactly why ``coordinator.zone_label`` itself stays entry_id-based
    — see its own docstring). Returns ``entry_id`` unchanged (including ``None``) when
    it is falsy.
    """
    if not entry_id:
        return entry_id
    try:
        entry = hass.config_entries.async_get_entry(entry_id)
    except AttributeError:
        return entry_id
    return entry.title if entry is not None and entry.title else entry_id


def default_briefing_notifications_enabled(hass: HomeAssistant, entry_id: str | None = None) -> bool:
    """Whether a zone should default to being the one that sends daily briefing notifications.

    Issue #817 Part 3: on a multi-zone install, every zone independently sending its own
    briefing push/email spams the same person with one copy per zone. True only for the
    stably-first zone (or when this would be the only zone), via
    ``hass.config_entries.async_entries(DOMAIN)``'s stable order — the same precedent already
    used by ``get_default_coordinator()``/``list_zones()`` above and ``repairs.py:38,77``, never
    dict/``hass.data`` iteration order, which is not guaranteed stable across restarts.

    One function shared by two callers that must agree (the DRY point for this feature, not two
    independent "pick the stably-first zone" implementations that could silently diverge):
    - ``__init__.py``'s v19->v20 migration, where ``entry_id`` is the config entry being
      migrated and every sibling entry is already registered in
      ``hass.config_entries.async_entries()``.
    - ``config_flow.py``'s first-run default for a brand-new zone being added, where
      ``entry_id`` is ``None`` (the entry doesn't exist yet) — ``True`` only when no zone is
      configured yet, i.e. this will be the first.
    """
    existing = hass.config_entries.async_entries(DOMAIN)
    if entry_id is None:
        return len(existing) == 0
    if not existing:
        return True
    return existing[0].entry_id == entry_id


def fan_entity_owned_by_other_zone(hass: HomeAssistant, fan_entity: str | None, entry_id: str | None = None) -> bool:
    """Whether another Climate Advisor zone already controls this whole-house fan entity.

    Issue #1144 (owner decision 9): a whole-house fan shared across zones is not allowed -- two
    engines commanding one fan cannot honour "off within 30 s on a sealed house" or the WHF/HVAC
    mutex coherently. Reads only this integration's own config entries (HA boundary). Only zones
    that themselves use a whole-house fan mode count; a blower-only zone never commands the fan
    entity. ``entry_id`` excludes the zone being edited (``None`` for a zone being created).
    """
    if not fan_entity:
        return False
    wanted = str(fan_entity).strip().lower()
    for other in hass.config_entries.async_entries(DOMAIN):
        if entry_id is not None and other.entry_id == entry_id:
            continue
        data: Mapping[str, Any] = other.data or {}
        if data.get(CONF_FAN_MODE) not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            continue
        other_fan = data.get(CONF_FAN_ENTITY)
        if other_fan and str(other_fan).strip().lower() == wanted:
            return True
    return False


def thermostat_owned_by_other_zone(hass: HomeAssistant, climate_entity: str | None, entry_id: str | None) -> bool:
    """Whether another Climate Advisor zone already runs this thermostat (Issue #1646).

    A zone's unique id is its thermostat, so two zones on one thermostat is a duplicate. Checks the other zones'
    unique ids, their stored ``climate_entity`` (an entry can lack a unique id) and their second thermostat (#1546).
    ``entry_id`` excludes the zone being changed. Reads only this integration's own config entries (HA boundary).
    """
    if not climate_entity:
        return False
    wanted = str(climate_entity).strip().lower()
    for other in hass.config_entries.async_entries(DOMAIN):
        if entry_id is not None and other.entry_id == entry_id:
            continue
        other_data: Mapping[str, Any] = other.data or {}
        # Issue #1546: a zone's second thermostat is owned by that zone too.
        for owned in (other.unique_id, other_data.get("climate_entity"), other_data.get("second_climate_entity")):
            if owned and str(owned).strip().lower() == wanted:
                return True
    return False


def fireplace_signal_is_control_entity(
    hass: HomeAssistant, signal: str | None, zone: Mapping[str, Any], entry_id: str | None
) -> bool:
    """Whether a fireplace signal is one of the control entities of this zone (``zone``, its config being saved or in
    use) or of any other zone: a fan, a fan remote or state sensor, an occupancy toggle or a thermostat. Climate
    Advisor turns a fireplace signal off, so it must never be one of those (security review M2). ``entry_id``
    excludes the zone's own stored entry (``zone`` stands for it). Reads only this integration's own config entries."""
    zones: list[Mapping[str, Any]] = [zone]
    for other in hass.config_entries.async_entries(DOMAIN):
        if entry_id is None or other.entry_id != entry_id:
            zones.append(other.data or {})
    return signal_is_control_entity(signal, zones)


ZONE_PARAM_HINT = "add ?zone=<entry_id> to the request (GET /api/climate_advisor/status lists each zone's entry_id)"


def _zone_title(hass: HomeAssistant, entry_id: str) -> str:
    """The zone's config entry title, or its entry_id when there is none (display only)."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == entry_id:
            return str(getattr(entry, "title", None) or entry_id)
    return entry_id


def _raise_ambiguous_issue(hass: HomeAssistant, *, request: str | None, outcome: str) -> None:
    """Raise or refresh the ``zone_resolution_ambiguous`` Repairs issue.

    Shared by both the guess path in ``get_default_coordinator()`` below and
    the refuse path in ``resolve_zone()`` — same underlying condition (an
    unscoped caller hit a multi-zone install), same issue key. Factored out
    so the ``ir.async_create_issue()`` call exists in exactly one place.
    is_fixable=False: nothing to configure in Climate Advisor — the fix is in
    whatever sent the request. Issue #1418: the card names that request and
    what happened to it (``request``/``outcome`` placeholders) and says how
    to fix it, instead of only "may resolve to the wrong one".

    Called on EVERY unscoped request on a multi-zone install, from any caller
    (owner's rule, Issue #1418: "it still needs to be flagged the same way
    when it happens") — never behind the WARNING log's throttle. Re-creating
    an existing issue refreshes its placeholders to the latest request.

    Issue #1880 (Home Assistant's Repairs pattern): a card the occupant
    ignored is NOT deleted and created again any more (that made Ignore
    useless: it came back at the next request). It stays ignored while such
    requests keep coming, and is deleted once none has come for
    ``ZONE_AMBIGUOUS_QUIET_DAYS`` (``expire_ambiguous_issue``) or the install
    is down to one zone, so the problem's next return shows a new card. The
    time of the latest request is kept in the issue's own ``data``, which Home
    Assistant saves with a persistent issue, so the quiet spell survives a
    restart.
    """
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_ZONE_RESOLUTION_AMBIGUOUS,
        data={"last_request": dt_util.utcnow().isoformat()},
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_ZONE_RESOLUTION_AMBIGUOUS,
        translation_placeholders={"request": request or "a request", "outcome": outcome},
    )


def _last_unscoped_request(issue: ir.IssueEntry) -> datetime | None:
    """The time of the latest unscoped request stored on the card, or None (raised before Issue #1880)."""
    raw = (issue.data or {}).get("last_request")
    if not isinstance(raw, str):
        return None
    parsed = dt_util.parse_datetime(raw)
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def expire_ambiguous_issue(hass: HomeAssistant, now: datetime | None = None) -> bool:
    """Delete the "Ambiguous zone selection" card when its problem is gone (Issue #1880); True when deleted.

    Gone = no request named no zone for ``ZONE_AMBIGUOUS_QUIET_DAYS``. A card with no stored request time (raised
    by a version before #1880) starts its quiet spell now. Called from every zone's 5-minute tick; cheap when there
    is no card. Never raises.
    """
    try:
        now = now or dt_util.utcnow()
        issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ZONE_RESOLUTION_AMBIGUOUS)
        if issue is None or getattr(issue, "issue_id", None) != ISSUE_ZONE_RESOLUTION_AMBIGUOUS:
            return False  # no card (or a registry stand-in without one)
        last = _last_unscoped_request(issue)
        if last is None:
            ir.async_create_issue(
                hass,
                DOMAIN,
                ISSUE_ZONE_RESOLUTION_AMBIGUOUS,
                data={"last_request": now.isoformat()},
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_ZONE_RESOLUTION_AMBIGUOUS,
                translation_placeholders=dict(issue.translation_placeholders or {}),
            )
            return False
        if seconds_since(last, now=now) < ZONE_AMBIGUOUS_QUIET_DAYS * 86400:
            return False
        _LOGGER.info(
            'Climate Advisor: no request without a zone since %s (%d days): the "Ambiguous zone selection" notice'
            " is removed; the next such request raises a new one",
            last.isoformat(),
            ZONE_AMBIGUOUS_QUIET_DAYS,
        )
        clear_ambiguous_issue(hass)
        return True
    except Exception:  # noqa: BLE001 - a notice must never break a tick
        _LOGGER.debug("Ambiguous-zone notice expiry failed", exc_info=True)
        return False


def clear_ambiguous_issue(hass: HomeAssistant) -> None:
    """Delete the card and the WARNING throttle together (quiet spell over, or the install is down to one zone)."""
    ir.async_delete_issue(hass, DOMAIN, ISSUE_ZONE_RESOLUTION_AMBIGUOUS)
    reset_warning_state(hass)


def active_zone_count(hass: HomeAssistant, *, excluding: str | None = None) -> int:
    """The number of configured zones that are not disabled (a reload keeps its zone in the count; Issue #1880)."""
    return sum(
        1
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.entry_id != excluding and getattr(entry, "disabled_by", None) is None
    )


def flag_unscoped_request(hass: HomeAssistant, *, request: str, outcome: str) -> None:
    """Flag a request that named no zone on a multi-zone install even though nothing was guessed (Issue #1418).

    Used by ``GET /status``'s bootstrap answer (the zone list): the owner's rule is that every unscoped request is
    flagged, whichever endpoint and caller. Same throttled WARNING idiom and the same Repairs card as the guess and
    refuse paths.
    """
    _warn_once(
        hass,
        f"unscoped:{request}",
        "Climate Advisor: %s named no zone and several zones are loaded — %s. To fix it, %s.",
        request,
        outcome,
        ZONE_PARAM_HINT,
    )
    _raise_ambiguous_issue(hass, request=request, outcome=outcome)


def get_default_coordinator(hass: HomeAssistant, *, context: str | None = None) -> ClimateAdvisorCoordinator | None:
    """Single-zone convenience path.

    Returns the coordinator when exactly one zone is loaded — this is the
    common case and preserves today's single-zone behavior exactly.

    When zero zones are loaded, returns None (nothing to resolve).

    When more than one zone is loaded, this does NOT return None — see
    "Transitional Safety Window" in docs/multi-zone-spec.md. Any caller that
    doesn't (or can't yet) pass an explicit entry_id degrades to a
    deterministic first-entry selection, via
    ``hass.config_entries.async_entries(DOMAIN)``'s stable order (NOT
    dict-iteration order, which is unstable across restarts — this exact
    precedent is already used in this codebase at ``repairs.py:38,77``),
    plus a WARNING log — throttled to once per distinct resolved outcome per
    hass instance (see ``_warn_once()`` above), not once per call, since every
    caller that doesn't yet send an entry_id (the dashboard's 60s/5-endpoint
    ``_pollCycle`` before PR9 ships) would otherwise re-trigger it constantly.
    The native HA Repairs issue (``zone_resolution_ambiguous``) that also
    signals this condition is raised below on every such request (Issue
    #1418) and deleted when its problem is gone (Issue #1880:
    ``expire_ambiguous_issue``, ``clear_ambiguous_issue``).

    Issue #885: ``context`` is an optional free-form description of the
    caller (e.g. "GET /api/climate_advisor/briefing from 192.168.1.50") used
    only to enrich the WARNING message and its throttle token — a prior
    incident's warning carried no caller information at all, making it
    impossible to determine after the fact which request produced it.
    Defaults to None so any caller that doesn't pass it keeps today's exact
    message text.
    """
    entries = loaded_zones(hass)
    if not entries:
        return None
    if len(entries) == 1:
        return next(iter(entries.values()))

    # Issue #1639: loaded_zones() is already in async_entries()' stable order, so the first one is the stably-first
    # loaded zone. (The old "hass.data has a zone that config_entries does not" fallbacks cannot happen any more:
    # both now come from the same config entries.)
    entry_id, coordinator = next(iter(entries.items()))
    _warn_once(
        hass,
        f"ambiguous:{entry_id}:{context}",
        "Multiple Climate Advisor zones are loaded and this request%s did not "
        "specify a zone — answered with zone %r (entry_id=%s), which may not be "
        "the zone the caller wanted. To fix it, %s.",
        f" ({context})" if context else "",
        _zone_title(hass, entry_id),
        entry_id,
        ZONE_PARAM_HINT,
    )
    # Issue #813: raised here — at the moment an ambiguous fallback is
    # actually taken — not unconditionally at zone setup. Issue #1418:
    # on every such request (only the log line above is throttled).
    _raise_ambiguous_issue(
        hass,
        request=context,
        outcome=f'answered with the data of zone "{_zone_title(hass, entry_id)}"',
    )
    return coordinator


def resolve_zone(
    hass: HomeAssistant,
    entry_id: str | None,
    *,
    context: str,
    allow_guess: bool = True,
) -> tuple[ClimateAdvisorCoordinator | None, bool]:
    """Resolve a coordinator for a request, centralizing ambiguous-zone handling.

    Issue #885: previously each of api.py's 21 REST views independently
    guessed via ``get_default_coordinator()`` when no ``entry_id`` was given
    — including 10 POST/action views, where guessing means silently
    actuating whichever zone happens to be "stably first" instead of the one
    the caller intended. This is the single decision point all of them now
    go through instead.

    Returns ``(coordinator, refused)``. ``refused`` is True only when the
    request was genuinely ambiguous (2+ zones loaded, no entry_id) AND
    ``allow_guess`` is False — callers MUST NOT execute any control action
    against the returned (None) coordinator in that case.

    ``context`` is a plain descriptive string (e.g. method + path + remote),
    not the aiohttp ``Request`` type — this module stays REST-independent by
    design (see module docstring: a future non-REST caller, e.g. the Zone
    Influence FSM, must not need to import the REST layer to resolve a zone).
    """
    if entry_id:
        return get_coordinator(hass, entry_id), False
    entries = loaded_zones(hass)
    if len(entries) <= 1:
        return get_default_coordinator(hass), False
    if not allow_guess:
        _warn_once(
            hass,
            f"explicit_required:{context}",
            "Climate Advisor: %s requires an explicit zone but none was given "
            "and %d zones are loaded — refusing to guess (no action taken). "
            "To fix it, %s.",
            context,
            len(entries),
            ZONE_PARAM_HINT,
        )
        _raise_ambiguous_issue(hass, request=context, outcome="refused, and nothing was changed")
        return None, True
    return get_default_coordinator(hass, context=context), False
