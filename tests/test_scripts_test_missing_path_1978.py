"""``scripts/test.py`` names a test path that does not exist (Issue #1978).

With workers on, pytest-xdist drops pytest's "file or directory not found" error and reports only "no tests
ran", so the runner checks every named path first, prints each missing one and exits 4 (pytest's usage-error
code) before starting pytest, for every tier and with or without workers.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_runner():
    spec = importlib.util.spec_from_file_location("ca_scripts_test_runner_1978", REPO / "scripts" / "test.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runner(monkeypatch):
    module = _load_runner()
    started: list[list[str]] = []

    def fake_run_local(group, venv, pytest_args):
        started.append(list(pytest_args))
        return 0

    monkeypatch.setattr(module, "_run_local", fake_run_local)
    monkeypatch.setattr(module, "_run_ha_in_wsl", lambda args: started.append(list(args)) or 0)
    for var in ("CA_HA_SHARD", "CA_HA_SHARDS", "CA_HA_WORKERS", "CA_UNIT_SHARD", "CA_UNIT_SHARDS", "CA_UNIT_WORKERS"):
        monkeypatch.delenv(var, raising=False)
    module.started = started
    return module


@pytest.mark.parametrize("tier", ["unit", "ha", "all"])
@pytest.mark.parametrize("workers", ["0", "2"])
def test_a_missing_path_is_named_and_nothing_starts(runner, monkeypatch, capsys, tier, workers):
    monkeypatch.setenv("CA_UNIT_WORKERS", workers)
    monkeypatch.setenv("CA_HA_WORKERS", workers)
    code = runner.main([tier, "tests/test_version_sync.py", "tests/test_no_such_file_1978.py::test_x"])
    assert code == 4
    assert runner.started == []
    err = capsys.readouterr().err
    assert "Test path not found: tests/test_no_such_file_1978.py::test_x" in err
    assert "test_version_sync.py" not in err


def test_every_missing_path_is_listed(runner, capsys):
    assert runner.main(["unit", "tests/nope_a_1978.py", "tests_ha/nope_b_1978.py", "nope_c_1978.py"]) == 4
    err = capsys.readouterr().err
    for name in ("tests/nope_a_1978.py", "tests_ha/nope_b_1978.py", "nope_c_1978.py"):
        assert f"Test path not found: {name}" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["unit"],
        ["unit", "tests/test_version_sync.py", "tests/"],
        ["unit", "tests/test_version_sync.py::test_versions_strictly_descending"],
        ["unit", "-k", "version and not slow", "-m", "tz_sensitive", "-W", "error::RuntimeWarning"],
        ["unit", "--ca-shard", "1/4", "-p", "no:cacheprovider"],
    ],
)
def test_existing_paths_and_option_values_start_normally(runner, argv):
    assert runner.main(argv) == 0
    assert len(runner.started) == 1
