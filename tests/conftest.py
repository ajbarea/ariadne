"""The CLI logs to the user's log folder; the suite's lines, and those of the programs it starts, go
to a folder of their own, gone when the suite ends."""

from __future__ import annotations

import os
import tempfile

_STATE = tempfile.TemporaryDirectory(prefix="ariadne-state-", ignore_cleanup_errors=True)
os.environ["XDG_STATE_HOME"] = _STATE.name
