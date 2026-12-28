"""`run_workup` with a stand-in for the SDK: what reaches note.md when a step answers nothing (#109)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from claude_agent_sdk import AssistantMessage, ProcessError, ResultMessage, TextBlock

from ariadne import cli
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
    ],
    ids=["empty", "error-result", "error-then-raise", "cut-off"],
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
