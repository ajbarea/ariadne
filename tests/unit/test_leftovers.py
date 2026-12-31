"""tests/leftovers.py is a copy of techne's (github.com/ajbarea/techne), whose tests/test_leftovers.py
tests it in full. Here: it is switched on, and a run of this suite leaves nothing."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest


def test_the_check_and_its_settings_are_on(pytestconfig: pytest.Config) -> None:
    assert pytestconfig.pluginmanager.has_plugin("tests.leftovers")
    assert pytestconfig.getini("tmp_path_retention_policy") == "failed"


def test_a_passed_run_of_this_suite_leaves_nothing(tmp_path: Path) -> None:
    """With a test that logs, since the log's last line is written when the program ends. Nor does
    it write to the user's own log folder."""
    temporary, home = tmp_path / "T", tmp_path / "home"
    temporary.mkdir()
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_", "XDG_"))}
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "tests/unit/test_cli_observability.py",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env={**env, "TMPDIR": str(temporary), "HOME": str(home)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout
    assert [p.name for p in temporary.rglob("*")] == []
    assert not (home / ".local").exists()
