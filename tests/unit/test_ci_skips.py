"""tests/ci_skips.py is a copy of techne's (github.com/ajbarea/techne), whose tests/test_ci_skips.py
tests it in full: edit it there, then copy it. Here: it is switched on."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest


def test_an_undeclared_skip_fails_a_run_in_ci(pytestconfig: pytest.Config) -> None:
    assert pytestconfig.pluginmanager.has_plugin("tests.ci_skips")
    assert pytestconfig.pluginmanager.has_plugin("ci-skips") is bool(os.environ.get("CI"))
