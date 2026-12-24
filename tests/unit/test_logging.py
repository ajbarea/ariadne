"""What a run leaves in the log. Logging is set up once a process, so each case is a fresh one."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
from neo4j import GraphDatabase
from psycopg.conninfo import conninfo_to_dict

from ariadne.log_secrets import HIDDEN, UNCHECKED, HideSecrets, secrets_in

if TYPE_CHECKING:
    from pathlib import Path


def _run(tmp_path: Path, *program: str, code: int = 0, **env: str) -> tuple[list[dict], str]:
    """Start the program away from any local .env; check its exit code, and return its log lines
    and its stderr."""
    home = {"XDG_STATE_HOME": str(tmp_path / "state"), "ANTHROPIC_API_KEY": "", **env}
    done = subprocess.run(
        [sys.executable, *program],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**os.environ, **home},
        check=False,
    )
    assert done.returncode == code, done.stderr
    log = tmp_path / "state" / "ariadne" / "log" / "ariadne.log"
    return [json.loads(line) for line in log.read_text().splitlines()], done.stderr


def test_a_command_logs_its_end_with_its_exit_code_and_time(tmp_path: Path) -> None:
    lines, err = _run(tmp_path, "-m", "ariadne", "workup", "Alpha", code=2)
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
        code=1,
    )
    _, end, failed = lines  # `index` leaves by os._exit, so there is no process.stop
    assert (end["command"], end["dataset"], end["outcome"]) == ("index", "synthetic", "failure")
    assert (failed["event"], failed["level"]) == ("index.failed", "ERROR")
    assert failed["exception.type"] == "ConnectionError"
    assert "in lost" in failed["exception.stacktrace"]


_INDEX = ("index", "--dataset", "synthetic")
_MAP = ("map", "--name", "x", "--out", "x.yaml")


@pytest.mark.parametrize(
    ("command", "env"),
    [
        (_INDEX, {"NEO4J_URI": "bolt://tester:hunter2@localhost:1"}),
        (_INDEX, {"NEO4J_URI": "bolt://localhost:1?user=tester&password=hunter2"}),
        (_INDEX, {"NEO4J_URI": "bolt://tester:hunter2%40localhost:1"}),
        (_INDEX, {"NEO4J_URI": "bolt://tester:hunter2"}),
        (_MAP, {"ARIADNE_SOURCE_DSN": "tester:hunter2@localhost:1/db"}),
        (_MAP, {"ARIADNE_SOURCE_DSN": "postgresql+psycopg://tester:hunter2@localhost:1/db"}),
        (_MAP, {"ARIADNE_SOURCE_DSN": "postgresql://tester:hunter2%zz@localhost:1/db"}),
        ((*_MAP, "--dsn", "tester:hunter2@localhost:1/db"), {}),
        (_MAP, {"ARIADNE_SOURCE_DSN": "postgresql://tester:er2@hunter2@localhost:1/db"}),
        ((*_MAP, "--dsn", "tester:hunter2"), {}),
    ],
)
def test_a_password_in_an_address_is_not_logged(
    tmp_path: Path, command: tuple[str, ...], env: dict[str, str]
) -> None:
    lines, _ = _run(tmp_path, "-m", "ariadne", *command, code=1, **env)
    assert "hunter2" not in json.dumps(lines)
    assert HIDDEN in json.dumps(lines)
    failed = next(line for line in lines if "exception.stacktrace" in line)
    assert failed["exception.type"] and failed["exception.message"]


def test_index_leaves_with_the_code_the_command_chose(tmp_path: Path) -> None:
    code = "import ariadne.cli as cli\ncli._run_index = lambda *_a, **_k: 2\ncli.main(['index', '--dataset', 'synthetic'])\n"
    lines, _ = _run(tmp_path, "-c", code, code=2)
    assert lines[1]["exit_code"] == 2


def test_a_failed_index_says_so_when_errors_are_not_logged(tmp_path: Path) -> None:
    code = (
        "import ariadne.cli as cli\n"
        "def lost(*_a, **_k): raise ConnectionError('no store')\n"
        "cli._run_index = lost\n"
        "cli.main(['index', '--dataset', 'synthetic'])\n"
    )
    _, err = _run(tmp_path, "-c", code, code=1, ARIADNE_LOG_LEVEL="critical")
    assert "ConnectionError: no store" in err


@pytest.mark.parametrize(("level", "shown"), [("", False), ("info", True), ("loud", False)])
def test_the_level_variable_also_sets_what_stderr_shows(
    tmp_path: Path, level: str, shown: bool
) -> None:
    lines, err = _run(tmp_path, "-m", "ariadne", "workup", "Alpha", code=2, ARIADNE_LOG_LEVEL=level)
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


def test_a_failed_tool_call_is_logged_and_fastmcp_still_shows_its_lines(tmp_path: Path) -> None:
    lines, err = _run(
        tmp_path,
        "-c",
        "import asyncio, contextlib, logging\n"
        "import ariadne.mcp_server as server\n"
        "def run():\n"
        "    logging.getLogger('mcp.server').info('Processing request')\n"
        "    with contextlib.suppress(Exception):\n"
        "        asyncio.run(server.mcp.call_tool('hybrid_search', {'query': 'q'}))\n"
        "server.mcp.run = run\n"
        "server.main()\n",
        DATABASE_URI="tester:hunter2@localhost:1/db",
    )
    [failed] = [line for line in lines if line["event"] == "tool.failed"]
    assert failed["exception.type"] == "psycopg.ProgrammingError"
    assert "in hybrid_search" in failed["exception.stacktrace"]
    assert "hunter2" not in err
    [call] = [line for line in lines if line["event"] == "tool.ended"]
    assert (call["level"], call["tool"], call["outcome"]) == ("ERROR", "hybrid_search", "failure")
    assert HIDDEN in call["exception.message"] and "hunter2" not in json.dumps(lines)
    assert "Processing request" in err
    assert "Processing request" not in json.dumps(lines)


def test_an_address_where_a_variable_name_goes_is_not_repeated(tmp_path: Path) -> None:
    typed = "postgresql://tester:hunter2@localhost:1/db"
    lines, err = _run(tmp_path, "-m", "ariadne", *_MAP, "--dsn-env", typed, code=1)
    assert "must be the name of an environment variable" in json.dumps(lines)
    assert "hunter2" not in json.dumps(lines) + err


_SHAPES = [
    "postgresql://tester:{}@localhost:1/db",
    "postgresql+psycopg://tester:{}@localhost:1/db",
    "tester:{}@localhost:1/db",
    "tester/{}@localhost:1/db",
    "tester@{}@localhost:1/db",
    "{}@localhost:1/db",
    "postgresql://tester@{}@localhost:1/db",
    "tester:{}",
    "host=localhost port=1 user=tester password={}",
    "host=localhost port=1 user=tester password:{}",
    "neo4j://tester:{}@localhost:1",
    "bolt://localhost:1?user=tester&password={}",
    "bolt://localhost:1?user=tester&pass={}",
    "bolt://tester:{}",
    "bolt:/tester:{}@localhost:1",
]


@pytest.mark.parametrize("shape", _SHAPES)
def test_no_part_of_a_password_is_left_wherever_a_driver_cuts_the_address(shape: str) -> None:
    """Each address goes through both real parsers, with every character one may stop at."""
    for cut in ("", *"@:/?#%&=! ", "%40", "%zz"):
        first, last = "hunter2", "q7w8e9"
        password = f"{first}{cut}{last}" if cut else first
        address = shape.format(password)
        hide = HideSecrets(secrets_in({"DATABASE_URI": address}, []))
        for parse in (conninfo_to_dict, lambda a: GraphDatabase.driver(a, auth=("a", "b")).close()):
            try:
                parse(address)
            except Exception as error:
                record = logging.LogRecord("a", 40, "", 0, "x", None, (type(error), error, None))
                line = hide.filter(record)
                assert isinstance(line, logging.LogRecord)
                said = (
                    json.dumps(line.__dict__["fields"]) + str(line.exc_text)
                    if ("fields" in line.__dict__)
                    else str(error)
                )
                assert first not in said, (address, said)
                assert not cut or last not in said, (address, said)


def test_a_password_of_digits_is_not_taken_for_a_port() -> None:
    assert "12345678" in secrets_in({"NEO4J_URI": "bolt://tester:12345678"}, [])


@pytest.mark.parametrize(
    ("message", "args", "fields"),
    [("%(a)s", ({"b": 1},), {}), ("%d", ("x",), {}), ("x", None, {"loop": []})],
)
def test_a_line_that_cannot_be_read_is_kept_without_its_text(message, args, fields) -> None:
    if "loop" in fields:
        fields["loop"].append(fields["loop"])
    record = logging.LogRecord("a", 40, "", 0, message, args, None)
    record.fields = fields
    line = HideSecrets(["hunter2"]).filter(record)
    assert isinstance(line, logging.LogRecord)
    assert line.getMessage() == UNCHECKED


@pytest.mark.parametrize("name", ["NEO4J_PASSWORD", "PGPASSWD", "client_secret"])
@pytest.mark.parametrize("value", ["hunter2ab", "/hunter2x", " hunter2ab\r"])
def test_a_short_password_in_its_own_variable_is_hidden(name: str, value: str) -> None:
    record = logging.LogRecord("a", 40, "", 0, f"x {value.strip()} y", None, None)
    line = HideSecrets(secrets_in({name: value}, [])).filter(record)
    assert isinstance(line, logging.LogRecord) and line.getMessage() == "x [hidden] y"


@pytest.mark.parametrize("value", ["neo4j", "ariadne\r", "", " ", "ab", "password"])
def test_a_demo_password_leaves_ordinary_lines_alone(value: str) -> None:
    assert secrets_in({"NEO4J_PASSWORD": value, "SORT_KEY": "name"}, []) == []


def test_only_what_is_secret_is_hidden() -> None:
    env = {
        "NEO4J_URI": "bolt://@localhost:7687",
        "DATABASE_URI": "postgresql://ariadne:ariadne@db.example:5432/intel",
        "OTHER": "neo4j://localhost:7687",
        "PLAIN": "https://host.example/path?page=2",
        "NEO4J_PASSWORD": "password",
        "V6": "bolt://[::1]:7687",
        "SORT": "sort_key=name",
        "PATH": "/home/jo/opt/python@3.14/bin:/usr/bin",
        "MAIL": "jo@example.com",
        "PAGE_URL": "https://host.example/users/@jo/notes",
        "HF_TOKEN": "hf_" + "x" * 20 + "\r",
    }
    hidden = secrets_in(env, ["workup", "jo@example.com", "--sql"])
    assert "p@ssw0rd" in secrets_in({"DSN": "postgresql://me:p%40ssw0rd@h/db"}, [])
    assert set(hidden) >= {env["DATABASE_URI"], env["HF_TOKEN"], env["HF_TOKEN"].strip()}
    for text in (
        "ariadne",
        "localhost:7687",
        "password",
        env["OTHER"],
        env["PLAIN"],
        env["V6"],
        "name",
        "jo@example.com",
        "home",
        "python",
        "users",
        "notes",
    ):
        assert text not in hidden


def test_hiding_leaves_the_record_other_handlers_see(tmp_path: Path) -> None:
    record = logging.LogRecord("a", 40, "", 0, "no %s", ("me:hunter2@h",), None)
    record.fields = {"at": ["me:hunter2@h", 3]}
    line = HideSecrets(secrets_in({"DSN": "me:hunter2@h"}, [])).filter(record)
    assert isinstance(line, logging.LogRecord)
    assert line.getMessage() == "no [hidden]"
    assert line.__dict__["fields"] == {"at": ["[hidden]", 3]}
    assert record.getMessage() == "no me:hunter2@h"
