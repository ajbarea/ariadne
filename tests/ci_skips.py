"""In CI, a test that skips fails the run unless ci-skips.toml, beside this file, says that it may.
conftest.py loads this plugin.

A test that never runs guards nothing, and a green run hides it. Each skip CI may have is listed:

    [[skip]]
    test = "tests/test_player.py"        # a file, a folder, or one test's id
    reason = "needs Windows PowerShell"  # what the skip prints, all of it; * stands for any text
    why = "CI runs on Linux; a test run in WSL covers it"

- On when $CI is set and not empty. On a person's machine a tool may be missing.
- A test marked xfail(run=False) counts as a skip: it does not run either.
- Not seen: a test that -m, -k or --ignore leaves out, one that returns early or calls
  pytest.xfail(), and what runs outside pytest.
- pytest has no such setting; `strict` covers markers, config, parametrize ids and xfail:
  https://docs.pytest.org/en/stable/reference/reference.html#confval-strict
"""

from __future__ import annotations

import os
import pathlib
import re
import tomllib
from typing import Any, NamedTuple

import pytest

LIST = pathlib.Path(__file__).with_name("ci-skips.toml")
SENT = "ci_skips"  # what a pytest-xdist worker found, in what it hands to the main process
NOT_RUN = "[NOTRUN] "  # how pytest starts the reason of an xfail(run=False)
OVER = pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED  # the second: every file skipped


class Allowed(NamedTuple):
    test: str
    reason: re.Pattern[str]

    def covers(self, nodeid: str, reason: str) -> bool:
        at, rest = nodeid[: len(self.test)], nodeid[len(self.test) :]
        named = at == self.test and rest[:1] in ("", "/", ":", "[", "@")  # @: an xdist group
        return named and self.reason.fullmatch(reason) is not None


def read(path: pathlib.Path) -> list[Allowed]:
    """The entries of the list at PATH, none without one. A list that is not in order stops the run,
    outside CI too."""
    try:
        listed = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except ValueError as e:
        raise pytest.UsageError(f"{path.name}: {e}") from None
    entries = listed.pop("skip", [])
    if listed or not isinstance(entries, list):
        raise pytest.UsageError(f"{path.name}: it holds [[skip]] entries and nothing else")
    out = []
    for entry in entries:
        good = isinstance(entry, dict) and entry.keys() == {"test", "reason", "why"}
        if not good or not all(isinstance(v, str) and v.strip(" *") for v in entry.values()):
            raise pytest.UsageError(f"{path.name}: a [[skip]] has test, reason and why: {entry}")
        reason = ".*".join(re.escape(part) for part in entry["reason"].split("*"))
        out.append(Allowed(entry["test"].rstrip("/"), re.compile(reason, re.DOTALL)))
    return out


def skip_reason(report: pytest.CollectReport | pytest.TestReport) -> str | None:
    """Why REPORT's test did not run, as pytest prints it, or None when it ran."""
    if not report.skipped:
        return None
    expected: str | None = getattr(report, "wasxfail", None)
    if expected is not None:  # else it ran and failed, as its mark says
        return expected if expected.startswith(NOT_RUN) else None
    said: str = report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
    return said.removeprefix("Skipped").removeprefix(": ")


class Skips:
    """Keeps the skips that no entry covers, and fails the run for them."""

    def __init__(self, listed: list[Allowed]) -> None:
        self.listed = listed
        self.found: dict[tuple[str, str], None] = {}  # (test, reason), in order and once each

    def note(self, report: pytest.CollectReport | pytest.TestReport) -> None:
        reason = skip_reason(report)
        if reason is None or any(one.covers(report.nodeid, reason) for one in self.listed):
            return
        self.found[report.nodeid, reason] = None

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.note(report)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        self.note(report)  # a file that skips as a whole

    @pytest.hookimpl(optionalhook=True)  # pytest-xdist's: a worker process has ended
    def pytest_testnodedown(self, node: Any) -> None:
        # Its reports came here too, but of two files that skip on one line only the first did.
        for test, reason in getattr(node, "workeroutput", {}).get(SENT, []):
            self.found[test, reason] = None

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if hasattr(session.config, "workeroutput"):  # this is such a worker
            session.config.workeroutput[SENT] = list(self.found)
        if self.found and session.exitstatus in OVER:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(self, terminalreporter: pytest.TerminalReporter) -> None:
        if not self.found:
            return
        say = terminalreporter.write_line
        terminalreporter.section("skipped in CI, and not on the list", red=True)
        alike: dict[tuple[str, str], list[str]] = {}
        for test, reason in self.found:
            alike.setdefault((test.split("::")[0], reason), []).append(test)
        for (_, reason), tests in alike.items():
            more = f" and {len(tests) - 1} more" if len(tests) > 1 else ""
            say(f"{tests[0]}{more}: {reason}")
        say(f"These fail the run. Make them run here, or add a [[skip]] with why to {LIST.name}.")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            count = len(self.found)
            say(f"::error title=Skipped in CI::{count} not in {LIST.name}; this log names them")


def pytest_configure(config: pytest.Config) -> None:
    listed = read(LIST)
    if os.environ.get("CI"):
        config.pluginmanager.register(Skips(listed), "ci-skips")
