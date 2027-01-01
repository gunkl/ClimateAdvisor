"""An engine part's state has one writer, the part, and a part reaches the engine only through its host.

``test_engine_state_ownership_static.py`` guards the private state of the engine and its parts against writes from
outside. This one adds what it cannot see: a part's public state (``engine.fan_owner.active``), reads of a part's
private names, and a part that goes past its host. docs/zone-parts-spec.md, Engine parts.
"""

from __future__ import annotations

import ast

import pytest

from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.zone_part import PartSlot
from tests.helpers.part_files import PACKAGE

PARTS = {
    name: f"{slot._cls.__module__.rsplit('.', 1)[1]}.py"
    for name, slot in vars(AutomationEngine).items()
    if isinstance(slot, PartSlot)
}


def _foreign_uses(tree: ast.AST, part: str) -> list[int]:
    """Lines that write ``<anything>.<part>.<name>`` or use a private name of it."""
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == part
        and (node.attr.startswith("_") or not isinstance(node.ctx, ast.Load))
    )


def test_the_engine_has_its_parts():
    assert {
        "fan_limits",
        "fan_owner",
        "heat_or_cool",
        "natural_vent",
        "radiator",
        "steering",
        "whf_safety",
        "window_cooling",
    } <= set(PARTS)


@pytest.mark.parametrize("part", PARTS)
def test_nobody_else_writes_a_parts_state_or_uses_its_private_names(part):
    bad = [
        f"{path.name}:{line}"
        for path in sorted(PACKAGE.rglob("*.py"))
        if path.name != PARTS[part]
        for line in _foreign_uses(ast.parse(path.read_text(encoding="utf-8")), part)
    ]
    assert bad == []


@pytest.mark.parametrize("file", sorted(PARTS.values()))
def test_a_part_has_no_back_door_into_the_engine(file):
    """Outside its host class a part uses no private name but its own, and names the engine only to build itself."""
    tree = ast.parse((PACKAGE / file).read_text(encoding="utf-8"))
    hosts = [c for c in tree.body if isinstance(c, ast.ClassDef) and "EngineHost" in map(ast.unparse, c.bases)]
    assert len(hosts) == 1, "one host, beside its part"
    tree.body.remove(hosts[0])
    private = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute)
        and n.attr.startswith("_")
        and not n.attr.startswith("__")
        and not (isinstance(n.value, ast.Name) and n.value.id == "self")
    ]
    assert private == []
    names = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "AutomationEngine"]
    assert len(names) == 1, names  # the constructor's annotation


def test_the_guard_sees_a_foreign_write_and_a_private_read():
    source = """self.engine.fan_owner.active = True
x = engine.fan_owner._timer
engine.fan_owner.count += 1
y = engine.fan_owner.active
"""
    assert _foreign_uses(ast.parse(source), "fan_owner") == [1, 2, 3]
