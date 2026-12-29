"""Issue #1102: static guards so the reload leak cannot quietly come back.

Occupant experience being guarded: a timer or listener CA forgets to release keeps
a replaced ("dead") instance alive after a settings save, and that instance turns
the whole-house fan back on after the occupant switched it off.

- T7: no handle from ``async_call_later`` / ``async_track_*`` / ``async_at_start(ed)``
  / ``bus.async_listen(_once)`` is discarded anywhere in the integration. A discarded
  handle can never be cancelled on unload (that is how F1/F2/F6/F8 leaked).
- T7b: every ``hass.services.async_call`` in automation.py and coordinator.py sits in a
  function that itself checks the shut-down latch (``_refuse_if_shut_down``), except
  the read-only ``weather.get_forecasts`` fetches. A new command site added without
  the latch fails here instead of reaching a dead instance in production.
- T7c (Issue #1108): the same service-call sites must each honour observe-only mode
  (reference ``dry_run`` or ``_automation_enabled``), so a new command site cannot act
  while the automation switch is off.
- T7e (Issue #1183): every timer/listener coordinator.py registers goes through
  ``_zone_scoped``/``_zone_scoped_sync``, the wrapper that refuses once the instance is shut
  down or Home Assistant is stopping. An unwrapped door-debounce timer could otherwise record
  a pause (and save it) during a restart while its HVAC-off command was refused.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.helpers.part_files import zone_files

_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"

_HANDLE_RETURNING = {
    "async_call_later",
    "async_at_start",
    "async_at_started",
    "async_listen",
    "async_listen_once",
    # Issue #1580: the latch-aware guards every engine/coordinator timer now goes through (same handle contract)
    "_call_later",
    "_track_point_in_time",
    # the same guards as a zone part reaches them (``ZoneHost``)
    "call_later",
    "call_at",
}
# Issue #1580: the guards themselves pass the caller's (already zone-wrapped) callback through to HA.
_TIMER_GUARD_FUNCTIONS = {"_call_later", "_track_point_in_time"}

# Read-only data fetches (weather.get_forecasts): no device, no notification.
_SERVICE_CALL_ALLOWLIST = {
    ("coordinator.py", "_get_forecast_data"),
    ("coordinator.py", "_get_hourly_forecast_data"),
}


def _call_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _returns_handle(name: str | None) -> bool:
    return name is not None and (name in _HANDLE_RETURNING or name.startswith("async_track_"))


def test_no_discarded_listener_or_timer_handle():
    offenders = []
    for path in sorted(_PKG.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            # A bare expression statement throws the returned cancel handle away.
            if (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Call)
                and _returns_handle(_call_name(node.value))
            ):
                offenders.append(f"{path.relative_to(_PKG)}:{node.lineno} {_call_name(node.value)}(...)")
    assert offenders == [], "discarded handles (store them so unload can cancel them):\n" + "\n".join(offenders)


def _is_services_async_call(call: ast.Call) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "async_call"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "services"
    )


# The latch check and the name ``ZoneHost`` gives it (test_the_hosts_latch_check_is_the_real_one).
_LATCH_CHECKS = ("_refuse_if_shut_down", "refuse_if_shut_down")


def _calls_latch(fn: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and _call_name(n) in _LATCH_CHECKS for n in ast.walk(fn))


def test_the_hosts_latch_check_is_the_real_one():
    """A part asks ``host.refuse_if_shut_down``: it must be the engine's latch check, asked about the coordinator."""
    tree = ast.parse((_PKG / "zone_part.py").read_text(encoding="utf-8"))
    host = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ZoneHost")
    fn = next(n for n in host.body if isinstance(n, ast.FunctionDef) and n.name == "refuse_if_shut_down")
    returned = fn.body[-1]
    assert isinstance(returned, ast.Return)
    assert ast.unparse(returned.value).startswith("_refuse_if_shut_down(self._c, action")


def _service_call_sites(filename: str):
    tree = ast.parse((_PKG / filename).read_text(encoding="utf-8"))
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        # Direct body only: nested functions are visited as their own FunctionDef.
        stack = list(ast.iter_child_nodes(fn))
        while stack:
            node = stack.pop()
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                continue
            if isinstance(node, ast.Call) and _is_services_async_call(node):
                yield fn, node
            stack.extend(ast.iter_child_nodes(node))


def test_every_service_call_is_behind_the_shutdown_latch():
    unlatched = []
    seen = 0
    for filename in ("automation.py", *zone_files()):
        for fn, call in _service_call_sites(filename):
            seen += 1
            if (filename, fn.name) in _SERVICE_CALL_ALLOWLIST:
                continue
            if not _calls_latch(fn):
                unlatched.append(f"{filename}:{call.lineno} in {fn.name}()")
    assert seen > 0, "no hass.services.async_call found — the AST matcher is broken"
    assert unlatched == [], (
        "service calls in functions that do not check the #1102 shut-down latch "
        "(add `if _refuse_if_shut_down(self, ...): return <no-op result>` before the call):\n" + "\n".join(unlatched)
    )


# --- T7c (Issue #1108): every command site honours observe-only mode -----------------------

# The last one is the name a part's host gives ``_automation_enabled``.
_OBSERVE_ONLY_MARKERS = {"dry_run", "_automation_enabled", "automation_enabled"}


def _checks_observe_only(fn: ast.AST) -> bool:
    for n in ast.walk(fn):
        if isinstance(n, ast.Attribute) and n.attr in _OBSERVE_ONLY_MARKERS:
            return True
        if isinstance(n, ast.Name) and n.id in _OBSERVE_ONLY_MARKERS:
            return True
    return False


def test_every_service_call_honours_observe_only_mode():
    """T7c: with the automation switch OFF, no command may reach a device or notifier.

    Occupant experience being guarded: the person switched Climate Advisor to observe-only
    and expects it to be hands-off; a command site added without the dry_run gate (the class
    behind #589 and #1108) turns their fan or thermostat anyway. Every function in
    automation.py / coordinator.py that calls ``hass.services.async_call`` must itself
    reference ``dry_run`` or ``_automation_enabled``, except the read-only forecast fetches.
    """
    ungated = []
    seen = 0
    for filename in ("automation.py", *zone_files()):
        for fn, call in _service_call_sites(filename):
            seen += 1
            if (filename, fn.name) in _SERVICE_CALL_ALLOWLIST:
                continue
            if not _checks_observe_only(fn):
                ungated.append(f"{filename}:{call.lineno} in {fn.name}()")
    assert seen > 0, "no hass.services.async_call found — the AST matcher is broken"
    assert ungated == [], (
        "service calls in functions that do not honour observe-only mode "
        "(add `if self.dry_run is True: log '[DRY RUN] Would ...'; return <no-op result>` before the call):\n"
        + "\n".join(ungated)
    )


# ---------------------------------------------------------------------------
# T7d (Issue #1113): no new bare ``hass.async_create_task`` — ratcheting allowlist.
#
# Occupant experience being guarded: during a settings save (zone reload), a state
# save or thermal-observation commit spawned as a bare HA task can land AFTER the new
# zone instance has loaded, so a learned observation is lost or the state file is
# briefly stale. Coordinator work that must finish before the new instance starts goes
# through ``ClimateAdvisorCoordinator._spawn`` (config-entry task: unload waits for
# it). Every remaining bare call is counted per (file, enclosing function). A NEW bare
# call fails here; converting one means LOWERING its count below (the ratchet).
# ---------------------------------------------------------------------------

# Permanent: these must stay bare hass tasks.
_BARE_TASK_PERMANENT = {
    # The EVENT_HOMEASSISTANT_STOP listener: restart-only path. HA never unloads entries
    # on stop, and an entry/background task would gain nothing (background = cancelled).
    ("coordinator.py", "_async_homeassistant_stop"): 1,
    # _spawn's mandatory fallback when there is no config entry (tests, sim harness).
    ("coordinator.py", "_spawn"): 1,
    # Issue #1144: the engine's counterpart of _spawn -- uses the coordinator's config-entry spawner when
    # wired (production), and falls back to a plain hass task only for an engine with no coordinator
    # (bare tests, the shadow engine).
    ("automation.py", "_spawn_whf_task"): 1,
}

# Ratchet: groups B-D of Issue #1113 (engine/timer dispatch, refresh requests,
# notifications), tolerated at their current counts. Lower a count when a site is
# converted to an entry-tied task; never raise one.
_BARE_TASK_RATCHET = {
    ("api.py", "_apply_after_delay"): 1,
    ("automation.py", "_clear_fan_flags_and_start_grace"): 1,
    ("automation.py", "_confirm_override_expired"): 1,
    ("automation.py", "_grace_expired"): 1,
    ("automation.py", "_notify_indoor_blind"): 1,
    ("automation.py", "_on_grace_expired"): 2,
    ("automation.py", "_reconcile_fan_physical_drift"): 1,
    ("automation.py", "_retry"): 1,
    ("automation.py", "_revisit_fired"): 1,
    ("automation.py", "_schedule_check"): 1,
    ("automation.py", "_schedule_real_target"): 1,
    ("automation.py", "_schedule_retry"): 1,
    ("automation.py", "_thermo_tick"): 1,
    ("automation.py", "_turn_off"): 1,
    ("automation.py", "_turn_on"): 1,
    ("automation.py", "_post_fan_verify_due"): 1,  # Issue #1272: the two post-fan verify sites, merged
    ("automation.py", "clear_fan_override"): 1,
    ("automation.py", "handle_fan_manual_override"): 1,
    ("automation.py", "on_fan_turned_off"): 1,
    ("automation.py", "start_override_confirmation"): 1,
    ("coordinator.py", "_async_door_window_changed"): 2,
    ("coordinator.py", "_async_fan_entity_changed"): 1,
    ("coordinator.py", "_async_indoor_temp_changed"): 1,
    ("coordinator.py", "_async_outdoor_temp_changed"): 1,
    ("coordinator.py", "_async_thermostat_changed"): 1,
    ("coordinator.py", "_build_production_automation_callbacks"): 1,
    ("coordinator.py", "_burst_window_elapsed"): 1,
    ("coordinator.py", "_debounce_expired"): 1,
    ("coordinator.py", "_do_debounce"): 1,
    ("coordinator.py", "_do_startup_coalesce"): 1,
    ("coordinator.py", "_notify_in_background"): 1,
    ("coordinator.py", "_occupancy_away_timer_expired"): 1,
    ("coordinator.py", "_on_post_grace_fan_check"): 1,
    ("coordinator.py", "_on_startup_coalesce_timer"): 1,
    ("coordinator.py", "_schedule_retry"): 1,
    ("comfort_stall_live.py", "check"): 2,
    ("time_of_use_live.py", "_tou_av_window_start"): 1,
}


def _bare_hass_task_counts() -> dict[tuple[str, str], int]:
    """Count ``hass.async_create_task(...)`` / ``<x>.hass.async_create_task(...)`` calls
    per (package-relative file, nearest enclosing function)."""
    counts: dict[tuple[str, str], int] = {}

    def visit(node: ast.AST, rel: str, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            child_fn = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "async_create_task"
            ):
                owner = child.func.value
                if (isinstance(owner, ast.Name) and owner.id == "hass") or (
                    isinstance(owner, ast.Attribute) and owner.attr == "hass"
                ):
                    key = (rel, fn)
                    counts[key] = counts.get(key, 0) + 1
            visit(child, rel, child_fn)

    for path in sorted(_PKG.rglob("*.py")):
        rel = path.relative_to(_PKG).as_posix()
        visit(ast.parse(path.read_text(encoding="utf-8")), rel, "<module>")
    return counts


def test_no_new_bare_hass_async_create_task():
    allowed = dict(_BARE_TASK_RATCHET)
    for key, n in _BARE_TASK_PERMANENT.items():
        allowed[key] = allowed.get(key, 0) + n
    actual = _bare_hass_task_counts()
    problems = []
    for key in sorted(set(actual) | set(allowed)):
        have, may = actual.get(key, 0), allowed.get(key, 0)
        if have > may:
            problems.append(
                f"{key[0]}:{key[1]} has {have} bare hass.async_create_task call(s), allowlist {may} "
                "— use coordinator._spawn (config-entry task) instead"
            )
        elif have < may:
            problems.append(
                f"{key[0]}:{key[1]} has {have} bare call(s) but the allowlist says {may} "
                "— lower the ratchet entry (converted sites must not be re-addable)"
            )
    assert problems == [], "\n".join(problems)


# T7e (Issue #1183): registrations that must stay unwrapped, each with its reason.
_UNWRAPPED_REGISTRATION_ALLOWLIST = {
    # The briefing body latches itself (BriefingLive.send, see the #1102 latch table).
    "_send_scheduled",
    # Records an occupant-requested restart; it must run before EVENT_HOMEASSISTANT_STOP.
    "_async_call_service_event",
    # The STOP listener sets the stopping flag the wrapper reads.
    "_on_homeassistant_stop",
}


# The coordinator's wrappers and the names ``ZoneHost`` gives them.
_ZONE_WRAPPERS = ("_zone_scoped", "_zone_scoped_sync", "scoped", "scoped_sync")


def _registered_callback_name(arg: ast.AST) -> str | None:
    if isinstance(arg, ast.Name):
        return arg.id
    if isinstance(arg, ast.Attribute):
        return arg.attr
    return None


@pytest.mark.parametrize("filename", zone_files())
def test_every_coordinator_timer_and_listener_is_zone_wrapped(filename):
    tree = ast.parse((_PKG / filename).read_text(encoding="utf-8"))
    offenders = []
    guard_calls = {
        id(n)
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef) and fn.name in _TIMER_GUARD_FUNCTIONS
        for n in ast.walk(fn)
    }
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _returns_handle(_call_name(node))) or id(node) in guard_calls:
            continue
        callbacks = node.args[1:]  # args[0] is hass (or the event type for bus.async_listen)
        if _call_name(node) in ("async_listen", "async_listen_once"):
            callbacks = node.args[1:2]
        wrapped = any(isinstance(a, ast.Call) and _call_name(a) in _ZONE_WRAPPERS for a in callbacks)
        names = {_registered_callback_name(a) for a in callbacks}
        if not wrapped and not names & _UNWRAPPED_REGISTRATION_ALLOWLIST:
            offenders.append(f"{filename}:{node.lineno} {ast.unparse(node)[:100]}")
    assert offenders == [], "register through self._zone_scoped/_zone_scoped_sync:\n" + "\n".join(offenders)
