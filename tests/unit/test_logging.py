"""What a run leaves in the log. Logging is set up once a process, so each case is a fresh one."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path


def _run(tmp_path: Path, *program: str, **env: str) -> tuple[list[dict], str]:
    """Start the program away from any local .env; return its log lines and its stderr."""
    home = {"XDG_STATE_HOME": str(tmp_path / "state"), "ANTHROPIC_API_KEY": "", **env}
    done = subprocess.run(
        [sys.executable, *program],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**os.environ, **home},
        check=False,
    )
    log = tmp_path / "state" / "ariadne" / "log" / "ariadne.log"
    return [json.loads(line) for line in log.read_text().splitlines()], done.stderr


def test_a_command_logs_its_end_with_its_exit_code_and_time(tmp_path: Path) -> None:
    lines, err = _run(tmp_path, "-m", "ariadne", "workup", "Alpha")
    start, end, stop = lines
    assert (start["event"], stop["event"]) == ("process.start", "process.stop")
    assert end["event"] == "command.ended"
    assert (end["command"], end["exit_code"], end["outcome"]) == ("workup", 2, "success")
    assert end["duration_ms"] >= 0
    assert err.strip() == "ANTHROPIC_API_KEY is not set — export it to run the live agent loop."


def test_a_command_that_raises_logs_what_and_where(tmp_path: Path) -> None:
    lines, _ = _run(
        tmp_path,
        "-c",
        "import ariadne.cli as cli\n"
        "def lost(*_a, **_k): raise ConnectionError('no store at bolt://localhost:1')\n"
        "cli._run_index = lost\n"
        "cli.main(['index', '--dataset', 'synthetic'])\n",
    )
    _, end, failed = lines  # `index` leaves by os._exit, so there is no process.stop
    assert (end["command"], end["dataset"], end["outcome"]) == ("index", "synthetic", "failure")
    assert (failed["event"], failed["level"]) == ("index.failed", "ERROR")
    assert failed["exception.type"] == "ConnectionError"
    assert "in lost" in failed["exception.stacktrace"]


def test_a_password_in_the_graph_uri_never_reaches_the_log(tmp_path: Path) -> None:
    uri = "bolt://neo4j:hunter2@localhost:1"
    lines, err = _run(tmp_path, "-m", "ariadne", "index", "--dataset", "synthetic", NEO4J_URI=uri)
    assert "hunter2" not in json.dumps(lines) + err
    assert "Set NEO4J_USERNAME and NEO4J_PASSWORD" in err
    assert lines[1]["exit_code"] == 2


@pytest.mark.parametrize(("level", "shown"), [("", False), ("info", True), ("loud", False)])
def test_the_level_variable_also_sets_what_stderr_shows(
    tmp_path: Path, level: str, shown: bool
) -> None:
    lines, err = _run(tmp_path, "-m", "ariadne", "workup", "Alpha", ARIADNE_LOG_LEVEL=level)
    assert ("command.ended" in err) is shown
    assert ("log.bad_level" in [line["event"] for line in lines]) is (level == "loud")


def test_a_library_is_logged_only_when_it_warns(tmp_path: Path) -> None:
    lines, _ = _run(
        tmp_path,
        "-c",
        "import logging\n"
        "from ariadne.observability import setup_logging\n"
        "setup_logging()\n"
        "logging.getLogger('httpx').info('GET https://host/file?signature=abc')\n"
        "logging.getLogger('httpx').warning('retrying')\n"
        "logging.getLogger('ariadne.graph').info('loaded')\n",
    )
    assert [line["message"] for line in lines] == ["started", "retrying", "loaded", "stopped"]


def test_the_mcp_server_logs_to_the_file_and_leaves_stderr_to_fastmcp(tmp_path: Path) -> None:
    lines, err = _run(
        tmp_path,
        "-c",
        "import logging\n"
        "import ariadne.mcp_server as server\n"
        "server.mcp.run = lambda: logging.getLogger('ariadne').warning('a store is down')\n"
        "server.main()\n",
    )
    assert [line["message"] for line in lines] == ["started", "a store is down", "stopped"]
    assert err.count("a store is down") == 1
