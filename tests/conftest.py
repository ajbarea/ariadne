"""Test-suite setup: no run writes to the user's log folder, and a passed one leaves nothing behind."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

# leftovers: a passed run leaves nothing in the temporary folder. ci_skips: in CI, a skip that
# ci-skips.toml does not name fails the run.
pytest_plugins = ["tests.leftovers", "tests.ci_skips"]


def pytest_sessionstart(session: pytest.Session) -> None:
    """The CLI logs to the user's log folder; the suite's lines, and those of the programs it
    starts, go to the run's own folder. It is named before the test modules load."""
    from tests.leftovers import factory_of  # pytest loads the plugin first, to rewrite its asserts

    os.environ["XDG_STATE_HOME"] = str(factory_of(session.config).mktemp("state"))
