"""Issue #1881: every notification type the code sends has a Settings switch, or is a listed always-on safety notice.

What the occupant gets: every notice Climate Advisor sends can be turned off by push and/or email in Settings
(Notifications), except the safety notices, which Settings says are always sent. Before #1881 the fireplace notices
(and four other types) arrived by push and email with no way to turn them off.

The guard scans the package source (AST) for every place a notification type is chosen:

- ``._notify(message, title, "<type>", ...)`` / ``notification_type="<type>"``;
- ``._notify_in_background(title, message, "<type>", email=...)``;
- ``notify_type="<type>"`` passed to the door/window pause helpers, which hand it to ``_notify``.

A type given as a variable is accepted only inside the pass-through helpers (``_notify_in_background``,
``_pause_for_door_window`` and ``_pause_for_door_window_action``), whose callers are scanned instead. Any
other non-literal type fails: the guard must be able to see every type. A new type must be added to
``const.NOTIFICATION_SWITCHES`` (with its keys in ``CONFIG_METADATA``, the options form and the Settings tab)
or to ``const.NOTIFICATION_ALWAYS_ON``.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import json
import re
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import const
from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.const import (
    CONFIG_METADATA,
    NOTIFICATION_ALWAYS_ON,
    NOTIFICATION_SWITCHES,
)

PKG = Path(__file__).resolve().parents[1] / "custom_components" / "climate_advisor"

# Helpers that receive the type as a parameter and pass it on to ``_notify``; their callers are scanned.
_PASS_THROUGH = {
    "_notify_in_background": "notification_type",
    "notify": "kind",  # ZoneHost.notify, how a zone part tells the user (Issue #2113)
    "_pause_for_door_window": "notify_type",
    "_pause_for_door_window_action": "notify_type",
}
# The daily briefing reads push_briefing / email_briefing itself (coordinator._async_send_briefing); it never goes
# through _notify, so it is the one switch with no _notify call site.
_SENT_DIRECTLY = {"briefing"}
# The only functions allowed to call the notify domain: the filtered sender and the briefing.
_NOTIFY_SENDERS = {"_notify", "_async_send_briefing"}


@dataclass(frozen=True)
class Site:
    type: str
    emails: bool
    where: str


def _const_str(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _kw(call: ast.Call, name: str) -> ast.AST | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _email_off(call: ast.Call) -> bool:
    node = _kw(call, "email")
    return isinstance(node, ast.Constant) and node.value is False


def _is_host_notify(call: ast.Call) -> bool:
    """``self.host.notify(title, message, "<type>")`` in a zone part (Issue #2113)."""
    return ast.unparse(call.func).endswith("host.notify")


def _scan() -> tuple[list[Site], list[str], list[str]]:
    """Return (sites, problems, notify_domain_callers)."""
    sites: list[Site] = []
    problems: list[str] = []
    domain_callers: list[str] = []
    for path in sorted(PKG.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node

        def enclosing_all(node: ast.AST, parents: dict[ast.AST, ast.AST] = parents) -> list[str]:
            """Enclosing function names, innermost first (a nested ``_send`` inside a helper counts as the helper)."""
            names: list[str] = []
            cur = parents.get(node)
            while cur is not None:
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names.append(cur.name)
                cur = parents.get(cur)
            return names or ["<module>"]

        def enclosing(node: ast.AST) -> str:
            return enclosing_all(node)[0]

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            where = f"{path.name}:{node.lineno}"
            fname = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            # hass.services.async_call("notify", ...) only from the two senders
            if fname == "async_call" and node.args and _const_str(node.args[0]) == "notify":
                domain_callers.append(f"{where} in {enclosing(node)}")
            type_node: ast.AST | None = None
            if fname in ("_notify", "_notify_in_background") or _is_host_notify(node):
                type_node = _kw(node, "notification_type") or (node.args[2] if len(node.args) > 2 else None)
            elif _kw(node, "notify_type") is not None:
                type_node = _kw(node, "notify_type")
            else:
                continue
            if type_node is None:
                problems.append(f"{where}: {fname}() call without a notification type")
                continue
            literal = _const_str(type_node)
            if literal is not None:
                sites.append(Site(literal, not _email_off(node), where))
                continue
            funcs = enclosing_all(node)
            func = funcs[0]
            if isinstance(type_node, ast.Name) and any(_PASS_THROUGH.get(f) == type_node.id for f in funcs):
                continue  # the pass-through helper's own forward; its callers are scanned
            problems.append(
                f"{where}: {fname}() gets a notification type the guard cannot read ({ast.unparse(type_node)} in"
                f" {func}); pass a literal or route it through a pass-through helper"
            )
    return sites, problems, domain_callers


@functools.cache
def _scanned() -> tuple[list[Site], list[str], list[str], set[str]]:
    """The scan, run once on first use instead of at import: it parses every module of the package, which took about a
    third of the whole suite's collection time in every CI slice even when the slice ran none of these tests."""
    sites, problems, domain_callers = _scan()
    return sites, problems, domain_callers, {s.type for s in sites}


def test_the_scan_sees_the_known_types() -> None:
    """The scan is live: it finds the types the issue lists (so an AST change cannot silently find nothing)."""
    assert {
        "fireplace",
        "hvac_output_stall",
        "override_self_resolved",
        "indoor_blind_fan",
        "invariant_violation",
        "grace_expired",
        "grace_repause",
        "door_window_pause",
        "occupancy_home",
        "entity_health",
    } <= _scanned()[3]
    assert len(_scanned()[0]) >= 15


def test_every_notification_type_is_readable_by_the_guard() -> None:
    assert not _scanned()[1], _scanned()[1]


def test_only_the_filtered_sender_and_the_briefing_call_the_notify_domain() -> None:
    """A notice sent straight to ``notify.*`` would skip every switch."""
    bad = [c for c in _scanned()[2] if c.rsplit(" in ", 1)[1] not in _NOTIFY_SENDERS]
    assert not bad, bad


def test_every_sent_type_has_a_switch_or_is_always_on() -> None:
    missing = sorted(t for t in _scanned()[3] if t not in NOTIFICATION_SWITCHES and t not in NOTIFICATION_ALWAYS_ON)
    assert not missing, (
        f"notification types sent with no Settings switch and not in NOTIFICATION_ALWAYS_ON: {missing}."
        " Add a push_/email_ switch (const.NOTIFICATION_SWITCHES, CONFIG_METADATA, config_flow notifications step,"
        " strings + translations, nd_settings.js notify group) or list the type as always on."
    )


def test_every_channel_used_has_its_switch() -> None:
    for site in _scanned()[0]:
        if site.type in NOTIFICATION_ALWAYS_ON:
            continue
        push_key, email_key = NOTIFICATION_SWITCHES[site.type]
        assert push_key is not None, site
        if site.emails:
            assert email_key is not None, f"{site.where} emails type {site.type!r}, which has no email switch"


def test_no_switch_without_a_sender_and_no_overlap() -> None:
    assert not (set(NOTIFICATION_SWITCHES) & NOTIFICATION_ALWAYS_ON)
    stale = set(NOTIFICATION_SWITCHES) - _scanned()[3] - _SENT_DIRECTLY
    assert not stale, f"switches for types nothing sends: {sorted(stale)}"
    # An email switch only where some call actually emails that type (no dead switch in Settings).
    for t, (_, email_key) in NOTIFICATION_SWITCHES.items():
        if email_key is not None and t not in _SENT_DIRECTLY:
            sends_email = any(s.emails for s in _scanned()[0] if s.type == t)
            assert sends_email, f"{email_key} switches an email that is never sent"


def _switch_keys() -> list[str]:
    return [k for pair in NOTIFICATION_SWITCHES.values() for k in pair if k is not None]


def test_switch_keys_follow_the_notify_naming_and_default_on() -> None:
    """``_notify`` reads ``push_<type>`` / ``email_<type>`` with a missing key = on; Settings shows the same default."""
    for t, (push_key, email_key) in NOTIFICATION_SWITCHES.items():
        assert push_key == f"push_{t}"
        assert email_key in (None, f"email_{t}")
    for key in _switch_keys():
        assert key in CONFIG_METADATA, key
        assert CONFIG_METADATA[key]["category"] == "notifications", key
        assert const._METADATA_DEFAULTS[key] is True, key


def test_always_on_types_have_no_switch_anywhere() -> None:
    for t in NOTIFICATION_ALWAYS_ON:
        assert f"push_{t}" not in CONFIG_METADATA
        assert f"email_{t}" not in CONFIG_METADATA


def _options_form_keys() -> set[str]:
    tree = ast.parse((PKG / "config_flow.py").read_text(encoding="utf-8"))
    step = next(
        n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_step_notifications"
    )
    keys: set[str] = set()
    for call in ast.walk(step):
        if isinstance(call, ast.Call) and getattr(call.func, "attr", None) == "Optional" and call.args:
            arg = call.args[0]
            keys.add(getattr(const, arg.id) if isinstance(arg, ast.Name) else _const_str(arg) or "")
    return keys


def test_every_switch_is_in_the_options_form_and_its_strings() -> None:
    form = _options_form_keys()
    strings = json.loads((PKG / "strings.json").read_text(encoding="utf-8"))["options"]["step"]["notifications"]
    for key in _switch_keys():
        assert key in form, f"{key} missing from the options flow notifications step"
        assert key in strings["data"] and key in strings["data_description"], key


def test_every_switch_is_shown_in_the_settings_tab_notify_group() -> None:
    js = (PKG / "frontend" / "nd_settings.js").read_text(encoding="utf-8")
    m = re.search(r"\['notify', \[([^\]]*)\]\]", js)
    assert m, "notify group not found in nd_settings.js"
    shown = set(re.findall(r"'([a-z_]+)'", m.group(1)))
    for key in _switch_keys():
        assert key in shown, f"{key} missing from the Settings tab notify group"


def test_settings_says_safety_notices_are_always_sent() -> None:
    js = (PKG / "frontend" / "nd_settings.js").read_text(encoding="utf-8")
    assert "group.notify.safety_always_on" in js
    for path in sorted((PKG / "frontend" / "i18n" / "settings").glob("*.json")):
        if path.name.startswith("_") or path.name == "index.json":
            continue
        cat = json.loads(path.read_text(encoding="utf-8"))
        assert cat.get("settings.group.notify.safety_always_on"), path.name


# ---------------------------------------------------------------------------
# Behaviour: _notify honours the new switches, and the always-on list overrides any stored key
# ---------------------------------------------------------------------------


def _engine(config: dict) -> AutomationEngine:
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.config.language = "en"
    return AutomationEngine(
        hass=hass,
        climate_entity="climate.thermostat",
        weather_entity="weather.home",
        door_window_sensors=[],
        notify_service="notify.mobile_app",
        config={"notify_service": "notify.mobile_app", **config},
    )


def _services(engine: AutomationEngine) -> list[str]:
    return [c.args[1] for c in engine.hass.services.async_call.call_args_list]


@pytest.mark.parametrize("ntype", sorted(t for t in NOTIFICATION_SWITCHES if t not in _SENT_DIRECTLY))
def test_missing_keys_send_both_channels(ntype: str) -> None:
    """An upgraded entry has none of the new keys: nothing changes (push and email both still sent)."""
    engine = _engine({})
    asyncio.run(engine._notify("m", "t", notification_type=ntype))
    assert _services(engine) == ["mobile_app", "send_email"]


@pytest.mark.parametrize("ntype", sorted(t for t in NOTIFICATION_SWITCHES if t not in _SENT_DIRECTLY))
def test_push_switch_off_stops_only_the_push(ntype: str) -> None:
    engine = _engine({f"push_{ntype}": False})
    asyncio.run(engine._notify("m", "t", notification_type=ntype))
    assert _services(engine) == ["send_email"]


@pytest.mark.parametrize(
    "ntype", sorted(t for t, (_, e) in NOTIFICATION_SWITCHES.items() if e is not None and t not in _SENT_DIRECTLY)
)
def test_email_switch_off_stops_only_the_email(ntype: str) -> None:
    engine = _engine({f"email_{ntype}": False})
    asyncio.run(engine._notify("m", "t", notification_type=ntype))
    assert _services(engine) == ["mobile_app"]


def test_fireplace_switches_off_send_nothing() -> None:
    """The occupant's case: both fireplace switches off, the fireplace notice is not sent at all."""
    engine = _engine({"push_fireplace": False, "email_fireplace": False})
    asyncio.run(engine._notify("It's 74°F in the fireplace room", "Climate Advisor", "fireplace"))
    assert _services(engine) == []


@pytest.mark.parametrize("ntype", sorted(NOTIFICATION_ALWAYS_ON))
def test_safety_notices_ignore_any_stored_switch(ntype: str) -> None:
    engine = _engine({f"push_{ntype}": False, f"email_{ntype}": False})
    asyncio.run(engine._notify("m", "t", ntype))
    assert _services(engine) == ["mobile_app", "send_email"]


def test_a_zone_parts_notices_are_scanned() -> None:
    """Issue #2113: a feature that moved out of the coordinator tells the user through ``host.notify``."""
    assert any(site.where.startswith("heat_sources_live.py:") for site in _scanned()[0])
