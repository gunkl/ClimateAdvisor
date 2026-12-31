"""Who may read the operation timeline, and what the code that builds it may touch (Issue #1230, structural guard).

Occupant view: since R3b the card that says "Open windows at 10:00 AM", the Next Automation card, the briefing's steps
and the Analysis tomorrow column all read ONE timeline; in R3a (shadow) none of them did. The guard changed with the
job. It is checked on the source (AST), like ``test_v4_shadow_structural``:

* the timeline is READ only by the pure modules ``operation_timeline.py`` (builder) and ``timeline_surfaces.py`` (the
  surfaces' rules), run by the zone part ``timeline_live.py`` (build, the shown plan, the payloads), and wired by
  ``coordinator.py`` (when it runs + the surface readers), ``briefing.py`` (a ``timeline``
  argument, through ``timeline_surfaces`` only) and ``api.py`` (the REST view, through
  ``coordinator.timeline.payload``);
  no other module mentions it, so no decision (automation, classifier, learning) can start depending on it;
* the pure modules import no engine, classifier, briefing, coordinator or Home Assistant code;
* the part's methods write only the part's own state and command nothing;
* the same-snapshot agreement of the surfaces is the invariant test (``tests/test_timeline_surface_invariants.py``).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"

_NAMES = re.compile(
    r"operation_timeline|DetailedTimeline|^Timeline$|TimelineLatch|TimelineSnapshot|TimelineStep|TIMELINE_TRIGGER"
    r"|^timeline_(to|detail)_dict$"
    r"|^build_timeline$|^TimelineLive$|^timeline_live$"
)

_WIRING = {
    "__init__": "construct",
    "_async_update_data_impl": "call",
    "_async_thermal_sample_tick": "call",
    "_emit_event": "call",
    # Issue #1436 audit: the briefing send re-classifies and re-applies the day, so it is a planning step
    "_async_plan_day_for_briefing": "call",
}

# night_strategy.py is the contract's pure advisory transformer (apply_night_strategy -> Timeline, R4); it imports no
# engine, coordinator, api or HA code (test_advisory_modules_command_nothing) and commands nothing.
_READERS = {
    "operation_timeline.py",
    "timeline_surfaces.py",
    "timeline_live.py",  # the zone part that runs it; its methods are checked below
    "coordinator.py",
    "chart_live.py",  # the chart part: only the display readers below
    "briefing.py",
    "briefing_live.py",  # the briefing part hands the plan to the text, as the coordinator did
    "api.py",
    "night_strategy.py",
    "ventilation_signal.py",  # Issue #1914: the pure outdoor-air ventilation answer, read like timeline_surfaces
}
_FORBIDDEN_IMPORTS = {
    "automation",
    "classifier",
    "briefing",
    "coordinator",
    "desired_state",
    "nat_vent_fsm",
    "fan_fsm",
    "api",
    "sensor",
    "learning",
}


def _is_timeline(name: str) -> bool:
    return _NAMES.search(name) is not None


def _is_part(node: ast.AST) -> bool:
    """``self.timeline`` / ``coordinator.timeline``: the zone part itself, not a local or a snapshot field."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "timeline"
        and ast.unparse(node.value) in {"self", "self._c", "self.host", "coordinator", "coord"}
    )


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"))


def _references(tree: ast.AST) -> list[tuple[ast.AST, str, list[str]]]:
    """Every timeline identifier (code only, not comments or prose) with its enclosing function/class names."""
    found: list[tuple[ast.AST, str, list[str]]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def _note(self, node: ast.AST, name: str) -> None:
            if _is_timeline(name):
                found.append((node, name, list(self.stack)))

        def _scope(self, node: ast.AST, name: str) -> None:
            self.stack.append(name)
            self._note(node, name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._scope(node, node.name)

        visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self._scope(node, node.name)

        def visit_Name(self, node: ast.Name) -> None:
            self._note(node, node.id)

        def visit_Attribute(self, node: ast.Attribute) -> None:
            self._note(node, node.attr)
            if _is_part(node):
                found.append((node, "timeline", list(self.stack)))
            self.generic_visit(node)

        def visit_alias(self, node: ast.alias) -> None:
            self._note(node, node.name)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            if node.module:
                self._note(node, node.module)
            self.generic_visit(node)

        def visit_keyword(self, node: ast.keyword) -> None:
            if node.arg:
                self._note(node, node.arg)
            self.generic_visit(node)

        def visit_Constant(self, node: ast.Constant) -> None:
            if isinstance(node.value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", node.value):
                self._note(node, node.value)

    Visitor().visit(tree)
    return found


def _coordinator_class() -> ast.ClassDef:
    return next(
        n
        for n in ast.walk(_tree(_PKG / "coordinator.py"))
        if isinstance(n, ast.ClassDef) and n.name == "ClimateAdvisorCoordinator"
    )


def _method(name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    return next(
        n for n in _coordinator_class().body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name
    )


# The v4 part asks the timeline to forget tonight's advice when its nightly replay brought new evidence; it reads
# nothing.
_NIGHT_PLAN_OWNER_CALLS = {("v4_live.py", ""), ("v4_live.py", "timeline"), ("v4_live.py", "_run_night_replay")}

# Parts that ask the timeline for one thing each: the Status part reads the plan for the two cards that show its next
# step; v4 reads only which classification each later day gets, never the plan (the plan reads v4's line).
_ONE_READ = {
    # Issue #1914: ventilation, planned from the snapshot the build hands it (and the module's import of its type)
    ("outdoor_air_live.py", "plan_ventilation"),
    ("outdoor_air_live.py", ""),
    ("status_live.py", "plan"),
    ("signals_live.py", "timeline"),  # Issue #1749: the Windows recommended sensor
    ("signals_live.py", ""),
    ("signals_live.py", "windows_recommendation"),
    ("day_record_live.py", "shown_plan"),  # the Analysis tab's Today row
    ("debug_live.py", "timeline"),  # its own debug view, and what one plan build costs; never the plan
    ("debug_live.py", ""),
    ("debug_live.py", "state"),
    ("debug_live.py", "performance"),  # the cost of one plan build (CPU milliseconds), never the plan
    ("occupancy_live.py", "replan_day"),  # a change of who is home builds the plan again
    ("v4_live.py", "later_day_plans"),
    (
        "v4_live.py",
        "tomorrow_plan",
    ),  # ``tomorrow_classified``: worked out from the day's classification, never the plan
}


def _debug_state() -> ast.FunctionDef:
    part = next(n for n in _tree(_PKG / "debug_live.py").body if isinstance(n, ast.ClassDef) and n.name == "DebugLive")
    return next(n for n in part.body if isinstance(n, ast.FunctionDef) and n.name == "state")


def _part_method(name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    part = next(
        n
        for n in ast.walk(_tree(_PKG / "timeline_live.py"))
        if isinstance(n, ast.ClassDef) and n.name == "TimelineLive"
    )
    return next(n for n in part.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name)


def test_no_other_module_mentions_the_timeline() -> None:
    offenders = []
    for path in sorted(_PKG.glob("*.py")):
        if path.name in _READERS:
            continue
        for node, name, where in _references(_tree(path)):
            if (path.name, where[-1] if where else "") in _NIGHT_PLAN_OWNER_CALLS | _ONE_READ:
                continue
            offenders.append(f"{path.name}:{getattr(node, 'lineno', '?')} {name} in {'.'.join(where) or '<module>'}")
    assert offenders == [], "a module outside the timeline's readers references the operation timeline:\n" + "\n".join(
        offenders
    )


def test_the_status_part_reads_the_plan_only_for_the_next_steps() -> None:
    part = next(
        n for n in ast.walk(_tree(_PKG / "status_live.py")) if isinstance(n, ast.ClassDef) and n.name == "StatusLive"
    )
    readers = {
        fn.name
        for fn in part.body
        if isinstance(fn, ast.FunctionDef)
        for n in ast.walk(fn)
        if isinstance(n, ast.Attribute) and ast.unparse(n) == "self.host.plan"
    }
    assert readers == {"next_action", "next_automation_action"}


def test_the_timeline_modules_import_only_pure_rule_modules() -> None:
    offenders = []
    for name in ("operation_timeline.py", "timeline_surfaces.py", "ventilation_signal.py"):
        for node in ast.walk(_tree(_PKG / name)):
            if isinstance(node, ast.ImportFrom):
                if node.level == 0 and (node.module or "").split(".")[0] == "homeassistant":
                    offenders.append(f"{name}: homeassistant import: {node.module}")
                if node.level == 1:
                    mods = {node.module} if node.module else {a.name for a in node.names}
                    offenders += [f"{name}: from .{m} import ..." for m in mods if m in _FORBIDDEN_IMPORTS]
            elif isinstance(node, ast.Import):
                offenders += [f"{name}: import {a.name}" for a in node.names if a.name.split(".")[0] == "homeassistant"]
    assert offenders == [], offenders


def test_briefing_and_api_reach_the_timeline_only_through_the_surface_module_or_the_coordinator() -> None:
    brief = _tree(_PKG / "briefing.py")
    imported = {
        (n.module or "")
        for n in ast.walk(brief)
        if isinstance(n, ast.ImportFrom) and n.level == 1 and "timeline" in (n.module or "")
    }
    assert imported == {"timeline_surfaces"}, imported
    api = _tree(_PKG / "api.py")
    assert not [n for n in ast.walk(api) if isinstance(n, ast.ImportFrom) and "timeline" in (n.module or "")]
    assert not [n for n in ast.walk(_tree(_PKG / "timeline_surfaces.py")) if isinstance(n, ast.AsyncFunctionDef)]


# The chart part (chart_live.py). Issue #1436: the chart's forward window/nat-vent flags (get_chart_data ->
# predicted_activity) and the chart log's ``windows_planned`` row field read the plan's spans; display only, like
# timeline_payload. ``surface_timeline`` is how the part asks the zone for the plan.
_CHART_READERS = {"_plan_spans", "_windows_planned", "surface_timeline"}


def test_the_predictions_ask_the_timeline_only_for_tomorrows_classification() -> None:
    tree = _tree(_PKG / "v4_live.py")
    host = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "ForecastHost")
    method = next(n for n in host.body if isinstance(n, ast.FunctionDef) and n.name == "tomorrow_plan")
    assert [ast.unparse(s) for s in method.body[1:]] == ["return self._c.timeline.tomorrow_classified()"]


def test_coordinator_mentions_the_timeline_only_in_its_build_wiring() -> None:
    stray = []
    for node, name, where in _references(_tree(_PKG / "coordinator.py")):
        if not where or where == ["ClimateAdvisorCoordinator"]:
            continue  # module-level import; the class's list of parts
        method = where[1] if where[0] == "ClimateAdvisorCoordinator" and len(where) > 1 else where[0]
        if method in _WIRING:
            continue
        stray.append(f"line {getattr(node, 'lineno', '?')} {name} in {'.'.join(where)}")
    assert stray == [], "coordinator code outside the timeline wiring references it:\n" + "\n".join(stray)


def test_the_chart_part_reads_the_timeline_only_for_display() -> None:
    stray = [
        f"line {getattr(node, 'lineno', '?')} {name} in {'.'.join(where)}"
        for node, name, where in _references(_tree(_PKG / "chart_live.py"))
        if where and where[-1] not in _CHART_READERS
    ]
    assert stray == [], "chart code outside its display readers references the timeline:\n" + "\n".join(stray)


def test_each_wiring_point_is_one_discarded_call_and_nothing_uses_the_result() -> None:
    for method_name, kind in _WIRING.items():
        method = _method(method_name)
        mentions = [
            n for n in ast.walk(method) if isinstance(n, ast.Attribute) and (_is_part(n) or _is_timeline(n.attr))
        ]
        used = {n.attr for n in ast.walk(method) if isinstance(n, ast.Attribute) and _is_part(n.value)}
        if kind == "construct":
            assert len(mentions) == 1 and used == {"enable"}  # the part holds its own state
            continue
        assert len(mentions) == 1, f"{method_name}: {len(mentions)} timeline references"
        body = method.body
        hooks = [s for s in body if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)]
        timeline_hooks = [
            s
            for s in hooks
            if isinstance(s.value.func, ast.Attribute) and _is_part(s.value.func.value)  # type: ignore[union-attr]
        ]
        assert len(timeline_hooks) == 1, f"{method_name}: the timeline call must be a bare statement of the method"


def test_the_debug_state_only_quotes_the_timelines_own_debug_view() -> None:
    method = _debug_state()
    parts = [n for n in ast.walk(method) if _is_part(n)]
    used = {n.attr for n in ast.walk(method) if isinstance(n, ast.Attribute) and _is_part(n.value)}
    assert len(parts) == 1 and used == {"debug"}
    # output-only: the call result is the VALUE of a dict entry under the "operation_timeline" key
    entry = [
        (k, v)
        for d in ast.walk(method)
        if isinstance(d, ast.Dict)
        for k, v in zip(d.keys, d.values, strict=False)
        if isinstance(k, ast.Constant) and k.value == "operation_timeline"
    ]
    assert len(entry) == 1 and isinstance(entry[0][1], ast.Call)


def test_a_change_of_who_is_home_builds_the_plan_with_one_discarded_call() -> None:
    tree = _tree(_PKG / "occupancy_live.py")
    host = next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == "OccupancyHost")
    method = next(n for n in host.body if isinstance(n, ast.FunctionDef) and n.name == "replan_day")
    assert [ast.unparse(s) for s in method.body[1:]] == ["self._c.timeline.run('occupancy')"]


def test_the_shadow_methods_write_only_timeline_state_and_never_command_anything() -> None:
    forbidden_calls = {
        "async_call",
        "_emit_event",
        "emit_event",
        "_emit_incident",
        "services",
        "set_hvac_mode",
        "set_temperature",
        "set_occupancy_mode",
        "apply_classification",
        "handle_occupancy_home",
        "handle_occupancy_away",
        "clear_manual_override",
        "_set_temperature",
        "_apply_comfort_band",
    }
    for name in (
        "note_event",
        "tick",
        "run",
        "_run",
        "_snapshot",
        "debug",
        "payload",
        "shown",
        "operations_lines",
        "_apply_night",  # R6: the night strategy cache is the part's `_night*` state; advice only
        "_plan_night",
        "night_payload",
        "forget_night",
    ):
        method = _part_method(name)
        for node in ast.walk(method):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                base = node.value
                if isinstance(base, ast.Name) and base.id == "self":
                    assert node.attr in {
                        "latch",
                        "last_run",
                        "_dirty",
                        "_failed_logged",
                        "_night",
                        "_night_failed_logged",
                    }, f"{name} writes self.{node.attr}"
                else:
                    raise AssertionError(f"{name} stores attribute {node.attr} on something other than self")
            if isinstance(node, ast.Attribute):
                assert node.attr not in forbidden_calls, f"{name} reaches {node.attr}"
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    # no writes through the engine: `ae.something = ...`
                    assert not (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id in {"ae", "engine"}
                    ), f"{name} writes into the engine"


def test_the_notified_events_only_mark_the_plan_stale() -> None:
    """``_emit_event`` -> ``timeline.note_event`` may set a flag; it must not schedule work or recompute inline."""
    method = _part_method("note_event")
    names = {n.attr for n in ast.walk(method) if isinstance(n, ast.Attribute)}
    assert "async_create_task" not in names and not names & {"run", "_run"}
