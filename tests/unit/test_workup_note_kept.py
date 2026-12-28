"""`run_workup` with a stand-in for the SDK: what reaches note.md when a step answers nothing (#109)."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import pytest
from claude_agent_sdk import AssistantMessage, ProcessError, ResultMessage, TextBlock

from ariadne import cli
from ariadne.cli import _run_governance
from ariadne.learning.netcheck import IncomparableRuns, compare
from ariadne.learning.ratify import ArmSpec
from ariadne.learning.runs import load_run
from ariadne.mcp_server import run_workup_tool

if TYPE_CHECKING:
    from pathlib import Path

_DRAFT = "## ACH\nH1 is favored."


def _result(text: str | None, *, is_error: bool = False) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=is_error,
        num_turns=1,
        session_id="s",
        result=text,
    )


def _stand_in(*turns: list[Any]):
    """A `query` that plays one list per call; an exception in the list is raised there."""
    left = list(turns)

    async def query(*, prompt: str, options: Any):
        for item in left.pop(0):
            if isinstance(item, Exception):
                raise item
            yield item

    return query


async def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *turns: list[Any]):
    monkeypatch.setattr(cli, "query", _stand_in(*turns))
    monkeypatch.setattr("ariadne.graph.subgraph.write_subgraph", lambda *_: None)
    code = await cli.run_workup("Halberd", str(tmp_path), {})
    run = tmp_path / "synthetic" / "halberd" / "latest"
    citations = json.loads((run / "citations.json").read_text(encoding="utf-8"))
    return code, (run / "note.md").read_text(encoding="utf-8"), citations


@pytest.mark.parametrize(
    "repair",
    [
        [_result("")],
        [_result("API Error: 529 overloaded", is_error=True)],
        [_result("API Error: 529 overloaded", is_error=True), ProcessError("exit", exit_code=1)],
        [AssistantMessage(content=[TextBlock(text="## AC")], model="m"), ProcessError("cut off")],
        [Exception("Control request timeout: initialize")],
        [_result("Here is the corrected note:")],
    ],
    ids=["empty", "error-result", "error-then-raise", "cut-off", "plain-exception", "not-the-note"],
)
async def test_a_failed_repair_keeps_the_draft(tmp_path, monkeypatch, repair) -> None:
    code, note, citations = await _run(tmp_path, monkeypatch, [_result(_DRAFT)], repair, repair)
    assert note == _DRAFT
    assert code == 1
    assert citations["uncited"] == ["H1 is favored."]


async def test_an_agent_that_writes_nothing_fails_the_check(tmp_path, monkeypatch, capsys) -> None:
    code, note, citations = await _run(tmp_path, monkeypatch, [_result("")])
    assert note == ""
    assert code == 1
    assert citations["ok"] is False and citations["empty"] is True
    assert "the note is empty" in capsys.readouterr().err
    governance = tmp_path / "synthetic" / "halberd" / "latest" / "governance.json"
    axes = json.loads(governance.read_text(encoding="utf-8"))["verdict"]["axes"]
    assert [a["detail"] for a in axes if a["key"] == "citations"] == ["the note is empty"]
    page = (tmp_path / "synthetic" / "halberd" / "latest" / "report.html").read_text("utf-8")
    assert '"empty": true' in page or '"empty":true' in page
    manifest = tmp_path / "synthetic" / "halberd" / "latest" / "manifest.json"
    assert json.loads(manifest.read_text(encoding="utf-8"))["scores"]["citations"]["empty"] is True


async def test_the_mcp_tool_returns_the_kept_draft_under_a_warning(monkeypatch) -> None:
    turns = [_result(_DRAFT)], [_result("")], [_result("")]
    monkeypatch.setattr(cli, "query", _stand_in(*turns))
    monkeypatch.setattr("ariadne.graph.subgraph.write_subgraph", lambda *_: None)
    out = await run_workup_tool("Halberd", env={})
    assert out == (
        "> **Warning: this note did not pass its checks:** 1 uncited claim(s).\n\n" + _DRAFT
    )


async def test_a_good_repair_is_used_when_the_exit_fails_after_it(tmp_path, monkeypatch) -> None:
    fixed = "## ACH\nH1 is favored [cite:g1]."
    repair = [_result(fixed), ProcessError("exit", exit_code=1)]
    _, note, citations = await _run(tmp_path, monkeypatch, [_result(_DRAFT)], repair, repair)
    assert note == fixed
    assert citations["uncited"] == []


@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit, asyncio.CancelledError])
async def test_an_interrupt_during_the_repair_leaves_the_draft_on_disk(
    tmp_path, monkeypatch, capsys, stop
) -> None:
    async def interrupted(*_: Any, **__: Any) -> None:
        raise stop

    monkeypatch.setattr(cli, "query", _stand_in([_result(_DRAFT)]))
    monkeypatch.setattr(cli, "repair_citations_loop", interrupted)
    with pytest.raises(stop):
        await cli.run_workup("Halberd", str(tmp_path), {})
    (note,) = tmp_path.rglob("note.md")
    assert note.read_text(encoding="utf-8") == _DRAFT
    assert (note.parent / "provenance.jsonl").is_file()
    assert str(note.parent) in capsys.readouterr().err


def _said(text: str, **kwargs: Any) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="m", **kwargs)


_PART = "## Summary\nHalberd leads Signals-Cell [cite:g1]."


@pytest.mark.parametrize(
    "end",
    [
        [ProcessError("exit", exit_code=1)],
        [Exception("stream closed")],
        [_result("API Error: 529 overloaded", is_error=True)],
        [
            _said("API Error: 529 overloaded", error="server_error"),
            _result("API Error: 529 overloaded", is_error=True),
            ProcessError("exit", exit_code=1),
        ],
    ],
    ids=["process-error", "plain-exception", "error-result", "error-message-then-raise"],
)
async def test_a_run_that_stops_early_saves_its_text_as_incomplete(
    tmp_path, monkeypatch, capsys, end
) -> None:
    # One turn only: an unfinished note is not sent to the repair step.
    code, note, citations = await _run(tmp_path, monkeypatch, [_said(_PART), *end])
    assert note == _PART
    assert code == 1
    assert citations["ok"] is False and citations["incomplete"] is True
    assert "stopped before the note was finished" in capsys.readouterr().err
    run = tmp_path / "synthetic" / "halberd" / "latest"
    assert _run_governance(str(run)) == 1  # the offline gate agrees
    assert '"incomplete": true' in (run / "report.html").read_text(encoding="utf-8")
    with pytest.raises(IncomparableRuns, match="stopped"):
        (run / "eval.json").write_text('{"fixture": "halberd", "grounded": true}', encoding="utf-8")
        compare([load_run(run)], [load_run(run)])


async def test_a_run_that_fails_with_no_text_still_raises(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "query", _stand_in([ProcessError("not signed in")]))
    with pytest.raises(ProcessError, match="not signed in"):
        await cli.run_workup("Halberd", str(tmp_path), {})
    assert not list(tmp_path.rglob("note.md"))


async def test_the_mcp_tool_names_an_unfinished_note(monkeypatch) -> None:
    monkeypatch.setattr(cli, "query", _stand_in([_said(_PART), ProcessError("exit")]))
    monkeypatch.setattr("ariadne.graph.subgraph.write_subgraph", lambda *_: None)
    out = await run_workup_tool("Halberd", env={})
    warning, _, note = out.partition("\n\n")
    assert "stopped before the note was finished" in warning
    assert note == _PART


def test_ratify_stops_at_a_trial_that_did_not_finish(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "query", _stand_in([_said(_PART), ProcessError("exit")]))
    monkeypatch.setattr("ariadne.graph.subgraph.write_subgraph", lambda *_: None)
    runner = cli._make_ratify_runner(with_sql=False, with_semantic=False)
    arm = ArmSpec(label="baseline", plugin_path=tmp_path)
    with pytest.raises(IncomparableRuns, match="stopped"):
        runner(arm=arm, entity="Halberd", dataset="synthetic", env={}, out_root=tmp_path)


async def test_the_reason_a_repair_failed_is_printed(tmp_path, monkeypatch, capsys) -> None:
    repair = [_result("API Error: 529 overloaded", is_error=True)]
    await _run(tmp_path, monkeypatch, [_result(_DRAFT)], repair, repair)
    assert "the call failed: API Error: 529 overloaded" in capsys.readouterr().err
