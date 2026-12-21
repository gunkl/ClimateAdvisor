"""Issue #1762: the hardcoded-°F guard in validate.py covers the dashboard files (it scanned only the old page)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import validate

pytestmark = pytest.mark.unit_sensitive
COMPONENT = str(Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor")


def _frontend(tmp_path: Path, files: dict[str, str]) -> str:
    fe = tmp_path / "frontend"
    fe.mkdir()
    for name, text in files.items():
        (fe / name).write_text(text, encoding="utf-8")
    return str(tmp_path)


def test_a_planted_fahrenheit_literal_is_flagged(tmp_path):
    root = _frontend(tmp_path, {"nd_x.js": "parts.push('steps ' + fmt(v) + '\\u00b0F');\n"})
    result = validate.check_hardcoded_units(root, files=["nd_x.js"])
    assert [e for e in result.errors if "nd_x.js:1" in e], result.errors


def test_unit_variables_comments_and_the_listed_helpers_pass(tmp_path):
    js = (
        '// "Heating to 68°F" in a comment\n'
        "return unit === 'celsius' ? '°C' : '°F';\n"
        "function sym() { return celsius ? '°C' : '°F'; }\n"
    )
    root = _frontend(tmp_path, {"nd_night_card.js": js})
    assert not validate.check_hardcoded_units(root, files=["nd_night_card.js"]).errors


def test_the_same_helper_line_in_another_file_is_flagged(tmp_path):
    root = _frontend(tmp_path, {"nd_other.js": "function sym() { return celsius ? '°C' : '°F'; }\n"})
    assert validate.check_hardcoded_units(root, files=["nd_other.js"]).errors


def test_the_real_dashboard_files_are_clean():
    assert not validate.check_hardcoded_units(COMPONENT).errors
