"""No decision path reads prediction engine v4 (Issue #1230 R1, structural guard).

Occupant view: v4 runs in shadow beside today's prediction. If any setpoint, fan, window, briefing or Status code ever
read a v4 value, a bad v4 fit could change how the house is run. This is checked on the source (AST), not on behaviour,
so a future edit that wires v4 into a decision fails here before it can reach a home.

Allowed to mention v4 (anything named ``v4``/``predictor_v4``):

* the shadow modules: ``v4_shadow.py``, ``v4_archive.py``, ``prediction_accuracy.py`` (and ``predictor_v4.py``), plus
  the unregistered emitter model ``predictor_emitter.py`` (Issue #1775 phase 0; it builds on v4's solver);
* the ADVISORY module ``night_strategy.py`` (Issue #1230 R4): it reads v4 to rank bedroom options for the occupant
  to read, never to command anything; ``test_advisory_modules_command_nothing`` pins that it imports nothing that
  decides or calls a service;
* the generic worker runner ``process_offload.py`` (Issue #1722): it may name the v4 jobs only as string entries of
  its ``JOBS`` allowlist, never import or read v4 (``test_the_worker_runner_names_v4_only_in_its_job_allowlist``);
* ``const.py`` (``V4_*`` constants), ``api.py`` (the read-only endpoint, the Debug ``engines`` field and the Status
  cards' sensor names, ``live_readings_view``, Issue #1870);
* the zone part ``v4_live.py``, which runs the model (its files, nightly fit, forecasts and summaries);
* ``coordinator.py``, only in fixed wiring points that never feed v4 back: the part's place on the class, the
  constructor, ``async_restore_state`` (archive load), the unload's last write (``_flush_prediction_files``) and the
  HA-stop write task ``_persist_on_ha_stop`` (Issue #1423), the per-cycle call and the Debug payload.

Issue #1230 R6b: the PRIMARY engine now drives the prediction-dependent decisions, through the predictions' control
feed (``control_thermal_model``, ``control_predicted_indoor``, ``refresh_control_prediction``, and the
``V4Live.control_cycle`` orchestration). The guards that remain: no decision MODULE names v4, the registry or the
settings; every ``predicted_indoor=`` handed to a decision is ``control_predicted_indoor()``; the shadow engine is never
read by a decision path (``test_every_predicted_indoor_handed_to_control_comes_from_the_registry_primary_path``,
``test_the_shadow_is_never_read_by_a_decision_path``).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from tests.helpers.part_files import engine_files, part_files, zone_files

_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_SHADOW_MODULES = {
    "v4_shadow.py",
    "v4_archive.py",
    "prediction_accuracy.py",
    "predictor_v4.py",
    "night_replay.py",
    "predictor_emitter.py",  # Issue #1775: pure; builds on v4's types (registered as an engine in phase 3)
    # Issue #1775 phase 2: the radiator / underfloor model in shadow. Scores it against v4's archive and reuses v4's
    # fit / archive helpers; nothing in a decision path imports them (only the coordinator's shadow methods call them).
    "emitter_shadow.py",
    "emitter_scores.py",
    "emitter_archive.py",
}
# The DISPLAY registry (Issue #1230): the primary/shadow engines feed the chart, the Next 24 hours path, the tiles.
_DISPLAY_MODULES = {
    "prediction_engines.py",
    "heater_power_live.py",  # Issue #2184: what the Debug page shows of a heater's learned power
}
# Issue #1987: the Heating demand sensor (a published number; nothing decides from it, checked below).
_HEATING_DEMAND_MODULES = {"heating_demand.py", "heating_demand_live.py"}
_ADVISORY_MODULES = {"night_strategy.py"}  # advise only (DP-7): see test_advisory_modules_command_nothing
_DATA_MODULES = {"const.py", "api.py"}  # fields/constants/endpoint only; checked below
_RUNNER_MODULES = {"process_offload.py"}  # job names in JOBS only; checked below (Issue #1722)
# Issue #1546 (part 2): the second thermostat's own learned model (a v4 or radiator / underfloor fit on its own view of
# the chart rows) and its rates. Pure; the decisions read it only through the coordinator's control feed
# (control_thermal_model / control_house_stepper), as they read the primary's.
_SOURCE_LEARNING_MODULES = {"source_learning.py", "source_learning_store.py", "source_learning_live.py"}
# What a zone part may ask the coordinator for, one method of ``ZoneHost`` each (docs/zone-parts-spec.md).
_ZONE_HOST_V4 = {
    "fit_node_inputs",  # Issue #1546 (part 2): the second source's model is fitted like v4's (v4's inputs, fit lock)
    "fit_lock",
    "forecast_model",  # Issue #2134: "Your house" names the sun the forecast's model learned with (display only)
}
_ZONE_HOST_SELECTION = {
    "forecast_model",  # Issue #2134: as above; read by SunlightForecastLive.view() alone
    # Issue #1546 (part 2): the second source's rates on the primary's house model (control_state), so the decision
    # rates, the house stepper and the chart step one house.
    "primary_house",
    # Issue #1546 (part 2): which source each mode is planned from compares the primary's rates for the main source
    # with the second source's own; called only by the control feed, the chart model and the planning log.
    "primary_rates",
}


def _in_zone_host(path: Path, where: list[str], names: set[str]) -> bool:
    return path.name == "zone_part.py" and where[:1] == ["ZoneHost"] and len(where) > 1 and where[1] in names


_COORDINATOR_WIRING = {
    "__init__",
    "async_restore_state",
    # Issue #1423/#1438: the EVENT_HOMEASSISTANT_STOP write task flushes the v4 archive like async_shutdown does.
    "_persist_on_ha_stop",
    "_flush_prediction_files",  # the same write for both: v3's archive, then each model's files
    "_async_run_shadow_models",
}
# The chart part (chart_live.py).
_CHART_PART_METHODS = {
    # Issue #1230 R2: the Status chart DISPLAYS v4 (when v4 has data or the occupant selected it). Display only:
    # see test_get_chart_data_only_displays_v4 for how narrowly it may touch v4.
    "get_chart_data",
    # Issue #1459: the chart key's capabilities block says whether v4 runs, so a v4 chip is locked only when v4 is
    # switched off. Display only, called only by get_chart_data (pinned in tests/test_chart_capabilities_1459.py).
    "capabilities",
}
# The operation timeline's part (timeline_live.py): v4 only in these methods.
_TIMELINE_PART_METHODS = {
    # Issue #1230 R6: the night strategy ADVISES (DP-7: nothing commands a fan, window or setpoint). These two read the
    # v4 model/state to plan tonight's bedroom advice and publish it read-only; they never feed v4 back
    # (test_night_wiring_is_advisory_only pins what they may write and call).
    "_apply_night",
    "_plan_night",
    "night_payload",
    # Issue #1230: the DISPLAY reads which engine is primary/shadow (the Next 24 hours path source).
    "_snapshot",
}
# The predictions' part (predictions_live.py): v4 only through ``PredictionsHost`` and in these methods.
_PREDICTIONS_PART_METHODS = {
    # Issue #1230: the engine status block; control never reads it
    # (test_no_decision_path_reads_the_primary_or_shadow_engine_setting).
    "primary_engine_id",
    "shadow_engine_id",
    "engine_running",
    "prediction_engines_payload",
}
# The radiator / underfloor part (emitter_live.py): v4 only through ``EmitterHost`` (its one list of what it asks v4
# for) and in these methods, for the same reasons as the coordinator's above. Its checks that stop the heating ahead
# (``check_early_stop`` / ``check_overshoot_limit``) are decisions and are not listed.
_EMITTER_PART_METHODS = {
    # Issue #1775 phase 2: the radiator / underfloor shadow reuses v4's inputs, fit lock and archive. Shadow only: it
    # writes its own files and fields and nothing reads them to decide (tests/test_emitter_shadow_1775.py).
    "_restore_attempt_throttle",
    "start_fit",  # waits for v4's fit / replay flags (the fit order)
    "_run_fit",
    "_shadow_cycle_impl",
    "_refresh_scores",
    # Issue #1775 phase 3: the radiator / underfloor model as a selectable engine. The same inputs v4's cycles read
    # (``V4Live.prediction_inputs`` / ``V4Live.live_row``), its own filter state, its pre-decision cycle (the control
    # feed calls it through ``PredictionsHost.control_cycles`` exactly like v4's) and its chart block (display only).
    "_filter_state",
    "_sleep_window",  # v4's own rule for adding the bedroom loop (``V4Live.sleep_node``)
    "control_cycle",
    "chart_series",
}


def _is_v4(name: str) -> bool:
    # `v4` as its own token (v4_model, V4Archive, predictor_v4), not inside `ipv4`.
    low = name.lower()
    if low.startswith("prediction_model"):  # the setting's own constants (PREDICTION_MODEL_V4), checked separately
        return False
    return re.search(r"(?<![a-z0-9])v4", low) is not None


def _references(tree: ast.AST) -> list[tuple[ast.AST, str, list[str]]]:
    """Every ``v4`` identifier in the code (not comments/docstrings/log text), with its enclosing function names."""
    found: list[tuple[ast.AST, str, list[str]]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def _note(self, node: ast.AST, name: str) -> None:
            if _is_v4(name):
                found.append((node, name, list(self.stack)))

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            self._note(node, node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.stack.append(node.name)
            self._note(node, node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_Name(self, node: ast.Name) -> None:
            self._note(node, node.id)

        def visit_Attribute(self, node: ast.Attribute) -> None:
            self._note(node, node.attr)
            self.generic_visit(node)

        def visit_alias(self, node: ast.alias) -> None:
            self._note(node, node.name)
            if node.asname:
                self._note(node, node.asname)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            if node.module:
                self._note(node, node.module)
            self.generic_visit(node)

        def visit_keyword(self, node: ast.keyword) -> None:
            if node.arg:
                self._note(node, node.arg)
            self.generic_visit(node)

        def visit_arg(self, node: ast.arg) -> None:
            self._note(node, node.arg)

        def visit_Constant(self, node: ast.Constant) -> None:
            # An identifier-shaped string ("v4_model" as a dict key / getattr name), not prose or a log message.
            if isinstance(node.value, str) and _IDENT.match(node.value):
                self._note(node, node.value)

    Visitor().visit(tree)
    return found


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"))


def test_no_module_outside_the_shadow_wiring_mentions_v4() -> None:
    offenders = []
    for path in sorted(_PKG.glob("*.py")):
        if path.name in (
            _SHADOW_MODULES
            | _ADVISORY_MODULES
            | _DATA_MODULES
            | _DISPLAY_MODULES
            | _HEATING_DEMAND_MODULES
            | _RUNNER_MODULES
            | _SOURCE_LEARNING_MODULES
            | {"v4_live.py"}  # the part that runs the model; what it may touch is checked below
            | {
                "coordinator.py",
                "emitter_live.py",
                "timeline_live.py",
                "chart_live.py",
                "predictions_live.py",
                "debug_live.py",
            }  # each checked method by method below
        ):
            continue
        for node, name, where in _references(_tree(path)):
            if _in_zone_host(path, where, _ZONE_HOST_V4):
                continue
            offenders.append(f"{path.name}:{getattr(node, 'lineno', '?')} {name} in {'.'.join(where) or '<module>'}")
    assert offenders == [], "decision-path code references v4:\n" + "\n".join(offenders)


def test_nothing_decides_from_the_heating_demand() -> None:
    """Issue #1987: only the sensor, the assistant and the nightly fit (its check) read the Heating demand modules."""
    readers = {
        path.name
        for path in _PKG.glob("*.py")
        for node in ast.walk(_tree(path))
        if isinstance(node, ast.ImportFrom)
        and ((node.module or "").startswith("heating_demand") or any(a.name == "heating_demand" for a in node.names))
    }
    assert readers == {"sensor.py", "feature_states.py", "v4_shadow.py", "heating_demand_live.py"}


def test_the_worker_runner_names_v4_only_in_its_job_allowlist() -> None:
    """Issue #1722: the generic worker runner may name the v4 jobs, but only as string entries of ``JOBS``.

    It runs whatever allowlisted job it is handed and returns the job's own result; it never imports, reads or
    interprets v4, and imports no sibling module at all at load time (the job's module is imported in the worker).
    """
    tree = _tree(_PKG / "process_offload.py")
    jobs = next(
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == "JOBS"
    )
    inside = {id(n) for n in ast.walk(jobs)}
    stray = [f"line {getattr(n, 'lineno', '?')} {name}" for n, name, _w in _references(tree) if id(n) not in inside]
    assert stray == []
    relative = [n for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.level >= 1]
    assert [f"line {n.lineno}" for n in relative if n.col_offset == 0] == []


def test_shadow_modules_import_nothing_that_decides() -> None:
    """The shadow halves may not import the engine, classifier, briefing or anything that commands."""
    forbidden = {"automation", "classifier", "briefing", "desired_state", "swing", "nat_vent_fsm", "fan_fsm"}
    offenders = []
    for name in sorted((_SHADOW_MODULES | _DISPLAY_MODULES) - {"predictor_v4.py"}):
        path = _PKG / name
        for node in ast.walk(_tree(path)):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                mods = {node.module} if node.module else {a.name for a in node.names}
                offenders += [f"{name}: from .{m} import ..." for m in mods if m in forbidden]
    assert offenders == []


def test_advisory_modules_command_nothing() -> None:
    """R4 night strategy reads v4 but only advises: no engine/coordinator/api import, no service call, no hass."""
    forbidden = {"automation", "classifier", "briefing", "desired_state", "swing", "nat_vent_fsm", "fan_fsm"}
    forbidden |= {"coordinator", "api"}
    offenders = []
    for name in sorted(_ADVISORY_MODULES):
        tree = _tree(_PKG / name)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                mods = {node.module} if node.module else {a.name for a in node.names}
                offenders += [f"{name}: from .{m} import ..." for m in mods if m in forbidden]
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("homeassistant"):
                offenders.append(f"{name}: imports Home Assistant ({node.module})")
            if isinstance(node, ast.Attribute) and node.attr in {"async_call", "async_create_task", "services"}:
                offenders.append(f"{name}:{node.lineno} .{node.attr}")
    assert offenders == []


def test_learning_py_knows_nothing_about_v4() -> None:
    """The model lives in its own file: the learning file must stay readable by a release without v4 (rollback)."""
    assert [n for _n, n, _w in _references(_tree(_PKG / "learning.py"))] == []


def test_api_py_only_exposes_v4_read_only() -> None:
    # Issue #1870: live_readings_view names the Status cards' sensors with V4Live.sensors_meta, the call the Status
    # chart's payload already makes (display only: name, role and the sensor v4 calls primary; nothing decides on it).
    allowed_funcs = {"ClimateAdvisorPredictionAccuracyView", "ClimateAdvisorEnginesView", "live_readings_view"}
    stray = [
        f"line {getattr(n, 'lineno', '?')} {name} in {'.'.join(where) or '<module>'}"
        for n, name, where in _references(_tree(_PKG / "api.py"))
        if not (set(where) & allowed_funcs) and where  # module-level imports/constants are fine
    ]
    assert stray == []
    src = (_PKG / "api.py").read_text(encoding="utf-8")
    # the endpoint is GET only: no POST handler on the view
    view = next(
        n
        for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.ClassDef) and n.name == "ClimateAdvisorPredictionAccuracyView"
    )
    assert {f.name for f in view.body if isinstance(f, ast.AsyncFunctionDef)} == {"get"}


def _coordinator_refs() -> list[tuple[ast.AST, str, list[str]]]:
    return _references(_tree(_PKG / "coordinator.py"))


def test_coordinator_mentions_v4_only_in_the_shadow_methods_and_fixed_wiring_points() -> None:
    stray = []
    for node, name, where in _coordinator_refs():
        if not where:
            continue  # module-level import / constant
        if where == ["ClimateAdvisorCoordinator"]:
            continue  # the part's slot and its place in ``ZONE_PARTS``
        func = where[-1] if len(where) == 1 else where[1]  # where[0] is the class
        method = where[1] if where[0] == "ClimateAdvisorCoordinator" and len(where) > 1 else where[0]
        if method in _COORDINATOR_WIRING:
            continue
        stray.append(f"line {getattr(node, 'lineno', '?')} {name} in {'.'.join(where)} ({func})")
    assert stray == [], "coordinator code outside the v4 wiring references v4:\n" + "\n".join(stray)


def test_the_emitter_part_mentions_v4_only_in_its_host_and_the_shadow_methods() -> None:
    stray = [
        f"line {getattr(node, 'lineno', '?')} {name} in {'.'.join(where)}"
        for node, name, where in _references(_tree(_PKG / "emitter_live.py"))
        if where and where[0] != "EmitterHost" and not set(where) & _EMITTER_PART_METHODS
    ]
    assert stray == [], "radiator / underfloor code outside the shadow methods references v4:\n" + "\n".join(stray)


def test_the_predictions_part_mentions_v4_only_in_its_host_and_the_engine_block() -> None:
    stray = [
        f"line {getattr(node, 'lineno', '?')} {name} in {'.'.join(where)}"
        for node, name, where in _references(_tree(_PKG / "predictions_live.py"))
        if where and where[0] != "PredictionsHost" and where[-1] not in _PREDICTIONS_PART_METHODS
    ]
    assert stray == [], "predictions code outside the engine block references v4:\n" + "\n".join(stray)


def test_the_chart_part_mentions_v4_only_where_it_displays_it() -> None:
    stray = [
        f"line {getattr(node, 'lineno', '?')} {name} in {'.'.join(where)}"
        for node, name, where in _references(_tree(_PKG / "chart_live.py"))
        if where and where[0] != "ChartHost" and where[-1] not in _CHART_PART_METHODS
    ]
    assert stray == [], "chart code outside its display methods references v4:\n" + "\n".join(stray)


def test_the_debug_part_mentions_v4_only_in_the_debug_state() -> None:
    stray = [
        f"line {getattr(node, 'lineno', '?')} {name} in {'.'.join(where)}"
        for node, name, where in _references(_tree(_PKG / "debug_live.py"))
        if where and where[0] != "DebugHost" and where[-1] != "state"
    ]
    assert stray == [], "debug code outside the debug state references v4:\n" + "\n".join(stray)


def test_the_timeline_part_references_v4_only_in_its_display_and_advice_methods() -> None:
    stray = [
        f"line {getattr(node, 'lineno', '?')} {name} in {'.'.join(where)}"
        for node, name, where in _references(_tree(_PKG / "timeline_live.py"))
        if where and where[0] != "TimelineHost" and not set(where) & _TIMELINE_PART_METHODS
    ]
    assert stray == [], "timeline code outside its display and advice methods references v4:\n" + "\n".join(stray)


def _method(name: str, *, module: str = "coordinator.py", owner: str = "ClimateAdvisorCoordinator") -> ast.AST:
    cls = next(n for n in ast.walk(_tree(_PKG / module)) if isinstance(n, ast.ClassDef) and n.name == owner)
    return next(n for n in cls.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name)


def test_the_cycle_hook_is_a_discarded_await_and_the_debug_field_is_output_only() -> None:
    cycle = _method("_async_run_shadow_models")
    hooks = [
        s
        for s in ast.walk(cycle)
        if any(_is_v4(getattr(x, "attr", "")) for x in ast.walk(s) if isinstance(x, ast.Attribute))
        and isinstance(s, ast.stmt)
        and not isinstance(s, ast.AsyncFunctionDef | ast.FunctionDef)
    ]
    # exactly one statement mentions v4 in the cycle, and it is `await self.v4.shadow_cycle()` as a bare expression
    simple = [h for h in hooks if isinstance(h, ast.Expr)]
    assert len(simple) == 1 and isinstance(simple[0].value, ast.Await), ast.dump(simple[0]) if simple else hooks
    call = simple[0].value.value
    assert isinstance(call, ast.Call) and ast.unparse(call.func) == "self.v4.shadow_cycle" and not call.args
    # nothing else in the cycle (no `if`, assignment or return) carries a v4 value
    compound = [h for h in hooks if isinstance(h, ast.If | ast.Assign | ast.Return | ast.With | ast.Try | ast.For)]
    # compound statements legitimately contain the hook only if they also contain other code; the hook itself is at
    # method level, so no compound statement inside the cycle may mention v4 outside that one expression
    assert all(_only_contains_the_hook(c, simple[0]) for c in compound)

    debug = _method("state", module="debug_live.py", owner="DebugLive")
    uses = [n for n in ast.walk(debug) if isinstance(n, ast.Attribute) and _is_v4(ast.unparse(n.value))]
    assert [ast.unparse(u) for u in uses] == ["self.host.v4.model_summary"]


def _only_contains_the_hook(container: ast.AST, hook: ast.AST) -> bool:
    refs = [n for n in ast.walk(container) if isinstance(n, ast.Attribute) and _is_v4(n.attr)]
    hook_refs = [n for n in ast.walk(hook) if isinstance(n, ast.Attribute) and _is_v4(n.attr)]
    return all(r in hook_refs for r in refs)


@pytest.mark.parametrize(
    "name",
    [
        "_shadow_cycle_impl",
        "_run_fit",
        "start_fit",
        "flush",
        "model_summary",
        "accuracy_inputs",
    ],
)
def test_shadow_methods_write_only_v4_state_and_never_touch_the_engine(name: str) -> None:
    """A shadow method writes only the part's own state and its model store's fields; it never decides."""
    method = _method(name, module="v4_live.py", owner="V4Live")
    for node in ast.walk(method):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            # self: the part. state / self._files: its model store. Never the zone (``self.host``) or the engine.
            assert ast.unparse(node.value) in {"self", "state", "self._files"}, f"{name} writes {ast.unparse(node)}"
        if isinstance(node, ast.Attribute):
            assert node.attr not in {
                "automation_engine",
                "engine",
                "decide",
                "emit_event",
                "_emit_event",
                "_emit_incident",
                "services",
                "async_call",
            }, f"{name} reaches {node.attr}"


def test_get_chart_data_only_displays_v4() -> None:
    """Issue #1230 R2: the Status chart may show v4; get_chart_data touches it in two calls and one payload key.

    The result of ``v4.chart_series`` may only flow into the returned dict (never into a band, target, activity or any
    other series), so a v4 value can be drawn but can never steer what the chart says Climate Advisor will do.
    """
    method = _method("get_chart_data", module="chart_live.py", owner="ChartLive")
    names = {name for _node, name, where in _references(_tree(_PKG / "chart_live.py")) if "get_chart_data" in where}
    assert names <= {"_v4_block", "v4"}, names
    calls = {
        n.attr for n in ast.walk(method) if isinstance(n, ast.Attribute) and ast.unparse(n.value) == "self.host.v4"
    }
    assert calls == {"chart_series", "sensors_meta"}, calls
    block_uses = [n for n in ast.walk(method) if isinstance(n, ast.Name) and n.id == "_v4_block"]
    stores = [n for n in block_uses if isinstance(n.ctx, ast.Store)]
    loads = [n for n in block_uses if isinstance(n.ctx, ast.Load)]
    assert len(stores) == 1 and len(loads) == 1
    ret = next(n for n in ast.walk(method) if isinstance(n, ast.Return) and isinstance(n.value, ast.Dict))
    ret_dict = ret.value
    assert isinstance(ret_dict, ast.Dict)
    pairs = {k.value: v for k, v in zip(ret_dict.keys, ret_dict.values, strict=True) if isinstance(k, ast.Constant)}
    assert isinstance(pairs["v4"], ast.Name) and pairs["v4"].id == "_v4_block"


# ---------------------------------------------------------------------------------------------------------------
# Issue #1230: the primary/shadow engine SETTINGS. Display, v4 orchestration and (R6b) the CONTROL FEED read the
# primary through the registry; the shadow is never read by a decision path.
# ---------------------------------------------------------------------------------------------------------------

_SELECTION_NAMES = {
    "prediction_engines",
    "CONF_PRIMARY_ENGINE",
    "CONF_SHADOW_ENGINE",
    "primary_engine",
    "shadow_engine",
    "primary_engine_id",
    "shadow_engine_id",
    "engine_running",
    "prediction_engines_payload",
}
# Modules that may name the selection: the registry itself, the setting's definition and form, nothing else.
# assistant_helper.py (Issue #1943): the assistant's setup guides name the engine settings as text keys only; it
# decides nothing.
_SELECTION_MODULES = {
    "prediction_engines.py",
    "prediction_accuracy.py",
    "const.py",
    "config_flow.py",
    "coordinator.py",
    "assistant_helper.py",
    "guide_examples.py",  # Issue #2052: a guide's name as a text key, like assistant_helper.py
    "heating_demand_live.py",  # Issue #1987: a published sensor; nothing decides from it
    "heater_power_live.py",  # Issue #2184: the Debug page's group; nothing decides from it
}
# The coordinator's methods that may read it: none, its predictions do (below).
_SELECTION_COORDINATOR_METHODS: set[str] = set()
# A zone part's methods that may read it (a part is zone code, never a decision module by its file name alone): display
# (chart payloads, the accuracy tiles' input, the Next 24 hours path), orchestration of v4 itself (is v4 the primary or
# shadow? then fit/predict/archive it), and (Issue #1230 R6b) the CONTROL FEED methods that hand the PRIMARY's
# prediction and rates to the decisions as plain values.
_SELECTION_PART_METHODS = {
    # The predictions' part: which engine runs, the CONTROL FEED methods, the engine block and the Debug tab's rates.
    # Issue #1529: AI investigator only - the engine block's read-only "last refit unusable; decisions still use the
    # model from <date>" line. No decision reads it.
    ("predictions_live.py", "prediction_refit_note"),
    ("predictions_live.py", "effective_engines"),  # Issue #1775: the Settings view's "engine in force" (display only)
    ("predictions_live.py", "prediction_engines_payload"),
    # ``PredictionsHost``: the registry reads the zone's models, so the feed asks it there.
    ("predictions_live.py", "control_ready"),
    ("predictions_live.py", "control_model"),
    ("predictions_live.py", "control_stepper"),
    ("predictions_live.py", "engine_control_path"),
    ("predictions_live.py", "engine_state"),  # display only: the engine block
    ("predictions_live.py", "primary_engine_id"),
    ("predictions_live.py", "shadow_engine_id"),
    ("predictions_live.py", "engine_running"),
    ("predictions_live.py", "control_thermal_model"),
    ("predictions_live.py", "control_predicted_indoor"),
    ("predictions_live.py", "refresh_control_prediction"),
    ("predictions_live.py", "control_house_stepper"),  # Issue #1517: the house model for the lead times
    ("predictions_live.py", "_v3_curve_wanted"),
    # Issue #1468: Debug tab only (which engine each decision rate comes from), with the two host members it asks
    ("debug_live.py", "decision_rates"),
    ("debug_live.py", "primary_ready"),
    ("debug_live.py", "primary_scalars"),
    ("chart_live.py", "get_chart_data"),  # display only: the engine block of the chart's payload
    ("chart_live.py", "capabilities"),  # Issue #1459: display only (the chart key's v4_running flag)
    # Issue #1512 finding 8: learning bookkeeping, not a decision - whether the cycle model's fit is written into the
    # rates v3 reads (on a v4 zone v4's own rates drive the decisions and the fit is only shown), read the way
    # debug.decision_rates reads it instead of an identity probe of control_thermal_model.
    ("cycle_recording_live.py", "_primary_is_v3"),
    # What ``engine_running`` / ``primary_engine_id`` / ``shadow_engine_id`` /
    # ``prediction_engines_payload`` (the predictions) answer, for the two forecast parts (``ForecastHost`` /
    # ``V4Host``).
    ("v4_live.py", "engine_running"),
    ("v4_live.py", "primary_engine_id"),
    ("v4_live.py", "shadow_engine_id"),
    ("v4_live.py", "prediction_engines_payload"),
    # Orchestration of v4 itself: is it the primary or the comparison? Then fit, replay, predict and archive it.
    ("v4_live.py", "start_fit"),
    ("v4_live.py", "_start_night_replay"),
    ("v4_live.py", "shadow_cycle"),
    # Display only: the chart block, the accuracy page's input and the Debug summary.
    ("v4_live.py", "chart_series"),
    ("v4_live.py", "accuracy_inputs"),
    ("v4_live.py", "model_summary"),
    # Display and advice: which engine draws the Next 24 hours path; is v4 on, for tonight's bedroom advice.
    ("timeline_live.py", "_snapshot"),
    ("timeline_live.py", "_apply_night"),
    ("timeline_live.py", "primary_path"),  # the host member the snapshot draws that path from
    (
        "emitter_live.py",
        "active",
    ),  # Issue #1775: is the zone radiators / underfloor (prediction_engines.is_emitter_system)
    # Issue #1775 phase 3: display only - the emitter's forecast runs a week while it is shown (primary / comparison)
    # and its debug group drops "(shadow)" while it is the primary; no decision reads either.
    ("emitter_live.py", "_shadow_cycle_impl"),
    ("emitter_live.py", "model_summary"),
    ("emitter_live.py", "chart_series"),
    # Issue #1956: Radiant overshoot control reads the radiator / underfloor model itself, never the engine selection:
    # the coast if the heating stopped now (the limiter), its stepper (the early stop on a zone with another primary).
    ("emitter_live.py", "coast_now"),
    ("emitter_live.py", "stepper"),
}
# The control feed: the only methods of a zone (``predictions_live.py``) that decide which engine's numbers the
# decisions read.
# Issue #1517: control_house_stepper joins the feed. It hands the primary's house model (an engine-neutral HouseStepper)
# to the lead-time decisions exactly as control_thermal_model hands its rates; listing it keeps that read visible (the
# first #1517 commit hid it behind an import alias, which this rule would not have caught).
_CONTROL_FEED_METHODS = {
    "control_thermal_model",
    "control_predicted_indoor",
    "refresh_control_prediction",
    "control_house_stepper",
}
_SHADOW_NAMES = {"shadow_id", "shadow_engine_id", "shadow_engine", "CONF_SHADOW_ENGINE", "DEFAULT_SHADOW_ENGINE"}


def _selection_refs(tree: ast.AST) -> list[tuple[int, str, list[str]]]:
    out: list[tuple[int, str, list[str]]] = []

    class V(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def _f(self, node: ast.AST) -> None:
            self.stack.append(node.name)  # type: ignore[attr-defined]
            self.generic_visit(node)
            self.stack.pop()

        visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _f  # type: ignore[assignment]

        def _note(self, node: ast.AST, name: str) -> None:
            if name in _SELECTION_NAMES:
                out.append((getattr(node, "lineno", 0), name, list(self.stack)))

        def visit_Name(self, node: ast.Name) -> None:
            self._note(node, node.id)

        def visit_Attribute(self, node: ast.Attribute) -> None:
            self._note(node, node.attr)
            self.generic_visit(node)

        def visit_alias(self, node: ast.alias) -> None:
            self._note(node, node.name)

        def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
            if node.module:
                self._note(node, node.module)
            self.generic_visit(node)

        def visit_Constant(self, node: ast.Constant) -> None:
            if isinstance(node.value, str):
                self._note(node, node.value)

    V().visit(tree)
    return out


def test_no_decision_path_reads_the_primary_or_shadow_engine_setting_or_the_registry() -> None:
    """No decision MODULE names the engines or the registry: the coordinator hands them plain values (R6b)."""
    offenders = []
    for path in sorted(_PKG.glob("*.py")):
        if path.name in _SELECTION_MODULES:
            continue
        for line, name, where in _selection_refs(_tree(path)):
            if path.name in part_files() and (
                not where or any((path.name, scope) in _SELECTION_PART_METHODS for scope in where)
            ):
                continue  # the import, or a method listed with its reason
            if _in_zone_host(path, where, _ZONE_HOST_SELECTION) or (path.name == "zone_part.py" and not where):
                continue  # the module-level import, as for the coordinator
            offenders.append(f"{path.name}:{line} {name} in {'.'.join(where) or '<module>'}")
    assert offenders == [], "a decision-path module reads the display selection:\n" + "\n".join(offenders)


def test_the_coordinator_reads_the_engine_setting_only_in_display_and_v4_orchestration_methods() -> None:
    stray = []
    for line, name, where in _selection_refs(_tree(_PKG / "coordinator.py")):
        if not where:
            continue  # module-level import
        method = where[1] if where[0] == "ClimateAdvisorCoordinator" and len(where) > 1 else where[0]
        if method not in _SELECTION_COORDINATOR_METHODS:
            stray.append(f"line {line} {name} in {'.'.join(where)}")
    assert stray == [], "coordinator code outside the display methods reads the selection:\n" + "\n".join(stray)


def test_every_predicted_indoor_handed_to_control_comes_from_the_registry_primary_path() -> None:
    """Issue #1230 R6b: every ``predicted_indoor=`` handed to a decision is ``control_predicted_indoor()``.

    That method reads either v3's own curve (v3 primary) or the control path ``refresh_control_prediction`` built from
    the registry (``prediction_engines.control_path`` -> ``primary_path``), never a v4/shadow name directly.
    """
    seen = 0
    bad = []
    for node in (n for name in zone_files() for n in ast.walk(_tree(_PKG / name))):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if kw.arg != "predicted_indoor":
                continue
            src = ast.unparse(kw.value)
            seen += 1
            # ``_remaining_predicted_indoor`` is ``walk_forward_regime``'s own slice of the curve it was handed (the
            # chart's walk; get_chart_data gives it the control path when the primary is not v3).
            # A zone part asks its host, which hands on that same curve (checked below).
            if src not in (
                "self.predictions.control_predicted_indoor()",
                "self.host.predicted_indoor()",
                "_remaining_predicted_indoor",
            ):
                bad.append(f"line {node.lineno}: predicted_indoor={src}")
    assert seen >= 6, "the control call sites disappeared"
    assert bad == [], "a decision gets a curve that did not come through the control feed:\n" + "\n".join(bad)
    host = next(
        n
        for n in ast.walk(_tree(_PKG / "zone_part.py"))
        if isinstance(n, ast.FunctionDef) and n.name == "predicted_indoor"
    )
    assert ast.unparse(host.body[-1]) == "return self._c.predictions.control_predicted_indoor()"


def test_the_shadow_is_never_read_by_a_decision_path() -> None:
    """Issue #1230 R6b: the comparison (shadow) engine never feeds a decision.

    (1) No decision module names it (``test_no_decision_path_reads_...``). (2) In a zone the shadow's id is
    read only by the display/orchestration methods, never by a control-feed method; (3) the feed methods name no shadow
    identifier at all; (4) the registry's control functions never call ``shadow_id``.
    """
    in_feed = []
    feed = set()
    part = _tree(_PKG / "predictions_live.py")
    for cls in (n for n in ast.walk(part) if isinstance(n, ast.ClassDef) and n.name == "PredictionsLive"):
        for fn in cls.body:
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and fn.name in _CONTROL_FEED_METHODS:
                feed.add(fn.name)
                for n in ast.walk(fn):
                    names = []
                    if isinstance(n, ast.Name):
                        names.append(n.id)
                    if isinstance(n, ast.Attribute):
                        names.append(n.attr)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str):
                        names.append(n.value)
                    in_feed += [f"{fn.name}:{n.lineno} {x}" for x in names if x in _SHADOW_NAMES]
    assert feed == _CONTROL_FEED_METHODS, "a control feed method is gone"
    assert in_feed == [], "the control feed reads the shadow engine:\n" + "\n".join(in_feed)
    for line, name, where in _selection_refs(part):
        if name in _SHADOW_NAMES:
            assert where[-1] in {
                "shadow_engine_id",
                "effective_engines",
                "prediction_engines_payload",
            }, f"predictions_live.py:{line} {name} in {where}"
    for line, name, where in _selection_refs(_tree(_PKG / "coordinator.py")):
        assert name not in _SHADOW_NAMES, f"coordinator.py:{line} {name} in {where}"
    for line, name, where in _selection_refs(_tree(_PKG / "v4_live.py")):
        if name in _SHADOW_NAMES:
            assert where[-1] in {"shadow_engine_id", "accuracy_inputs"}, f"v4_live.py:{line} {name} in {where}"
    registry = ast.parse((_PKG / "prediction_engines.py").read_text(encoding="utf-8"))
    for fn in (n for n in ast.walk(registry) if isinstance(n, ast.FunctionDef)):
        if fn.name in {
            "control_model",
            "control_path",
            "control_ready",
            "control_capable",
            "control_stepper",  # Issue #1517: the house model the lead times step
            "_control_engine",
            "resample_path",
        }:
            called = {
                (n.func.id if isinstance(n.func, ast.Name) else getattr(n.func, "attr", ""))
                for n in ast.walk(fn)
                if isinstance(n, ast.Call)
            }
            assert not (called & {"shadow_id", "running_ids"}), f"{fn.name} reads the shadow ({called})"


def _registry_from_imports(tree: ast.AST) -> list[str]:
    """Every import of ``prediction_engines`` other than the plain module import, as ``line: ...``.

    Flags ``from .prediction_engines import X`` (alias or not), a module alias
    (``from . import prediction_engines as _pe``) and an absolute import of the module
    (``import custom_components.climate_advisor.prediction_engines``): each hides a registry
    read from ``_selection_refs``, which only sees the bare name ``prediction_engines``."""
    found: list[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            if n.module is not None and n.module.split(".")[-1] == "prediction_engines":
                names = ", ".join(a.name for a in n.names)
                found.append(f"line {n.lineno}: from {'.' * n.level}{n.module} import {names}")
            for a in n.names:
                if a.name == "prediction_engines" and a.asname not in (None, "prediction_engines"):
                    found.append(f"line {n.lineno}: import prediction_engines as {a.asname}")
        elif isinstance(n, ast.Import):
            for a in n.names:
                if a.name.split(".")[-1] == "prediction_engines":
                    found.append(f"line {n.lineno}: import {a.name}")
    return found


def test_the_coordinator_imports_the_registry_only_as_a_module() -> None:
    """Issue #1517: ``prediction_engines`` is reached as ``prediction_engines.<fn>``, never by a from-import.

    An alias (``from .prediction_engines import control_stepper as _cs``) hides a registry read from
    ``_selection_refs``, which only sees the module name; 73d1af9 removed exactly that pattern."""
    for name in zone_files():
        assert _registry_from_imports(_tree(_PKG / name)) == [], name
    # the check itself: a synthetic alias import in an unlisted method is caught
    synthetic = ast.parse("from .prediction_engines import control_stepper as _cs\n")
    assert _registry_from_imports(synthetic) == ["line 1: from .prediction_engines import control_stepper"]
    module_alias = ast.parse("from . import prediction_engines as _pe\n")
    assert _registry_from_imports(module_alias) == ["line 1: import prediction_engines as _pe"]
    absolute = ast.parse("import custom_components.climate_advisor.prediction_engines as _pe2\n")
    assert _registry_from_imports(absolute) == ["line 1: import custom_components.climate_advisor.prediction_engines"]


def test_the_registry_and_the_timeline_selection_are_display_inputs_only() -> None:
    """``TimelineSnapshot.selected_path`` is read only by ``_choose_path`` (the path the occupant sees)."""
    src = (_PKG / "operation_timeline.py").read_text(encoding="utf-8")
    assert len(re.findall(r"snap\.selected_path\b", src)) == 2 and "def _choose_path" in src
    for name in (*engine_files(), "desired_state.py", "ode_ceiling_guard.py", "nat_vent_plan.py", "swing.py"):
        text = (_PKG / name).read_text(encoding="utf-8")
        assert "prediction_engines" not in text and "primary_engine" not in text and "selected_path" not in text, name
