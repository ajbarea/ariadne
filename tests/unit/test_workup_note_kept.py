"""`run_workup` with a stand-in for the SDK: what reaches note.md when a step answers nothing (#109)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from claude_agent_sdk import AssistantMessage, ProcessError, ResultMessage, TextBlock

from ariadne import cli
from ariadne.cli import _run_governance
from ariadne.evaluation.needle import FIXTURES, score_workup_dir
from ariadne.evaluation.reconcile import RECON_FIXTURES, score_reconciliation_dir
from ariadne.evaluation.rubric import score_note_dir
from ariadne.learning.runs import load_run
from ariadne.mcp_server import run_workup_tool
from ariadne.runs import IncompleteRun

if TYPE_CHECKING:
    from ariadne.evaluation.rubric import AnalyticJudge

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


def _incomplete_run(folder: Path) -> Path:
    """A run that stopped early and was scored as grounded all the same."""
    folder.mkdir(parents=True)
    (folder / "note.md").write_text(_PART, encoding="utf-8")
    (folder / "provenance.jsonl").write_text("", encoding="utf-8")
    (folder / "eval.json").write_text('{"fixture": "halberd", "grounded": true}', encoding="utf-8")
    (folder / "citations.json").write_text('{"ok": false, "incomplete": true}', encoding="utf-8")
    return folder


@pytest.mark.parametrize(
    "command",
    [
        ["eval", "RUN"],
        ["eval", "RUN", "--reconcile", "synthetic"],
        ["rubric", "RUN"],
        ["distil", "RUN", "--out", "OUT"],
        ["reflect", "RUN", "--out", "OUT"],
        ["compare", "--baseline", "RUN", "--candidate", "RUN"],
    ],
    ids=lambda c: " ".join(c),
)
def test_no_command_scores_or_learns_from_an_incomplete_run(
    tmp_path, monkeypatch, capsys, command
) -> None:
    run = _incomplete_run(tmp_path / "run")
    before = {f.name: f.read_bytes() for f in run.iterdir()}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "stand-in")
    monkeypatch.setattr("ariadne.evaluation.judge.ClaudeAnalyticJudge", lambda: None)
    paths = {"RUN": str(run), "OUT": str(tmp_path / "out")}
    assert cli.main([paths.get(a, a) for a in command]) == 2
    assert "stopped before its note was finished" in capsys.readouterr().err
    assert {f.name: f.read_bytes() for f in run.iterdir()} == before
    assert not (tmp_path / "out").exists()


def test_each_loader_that_reads_a_run_refuses_an_incomplete_one(tmp_path) -> None:
    run = _incomplete_run(tmp_path / "run")
    for load in (
        load_run,
        lambda d: score_workup_dir(d, FIXTURES["halberd"]),
        lambda d: score_reconciliation_dir(d, RECON_FIXTURES["synthetic"]),
        lambda d: score_note_dir(d, cast("AnalyticJudge", None)),
    ):
        with pytest.raises(IncompleteRun):
            load(run)


def test_a_profile_does_not_pass_on_an_unfinished_note(monkeypatch, capsys) -> None:
    async def runner(entity: str, out_root: str, env: Any, *, dataset: str, profile: str) -> int:
        _incomplete_run(Path(out_root) / dataset / "halberd" / "latest")
        return 1

    code = cli._validate_profile("default", env={}, dataset="synthetic", attempts=2, runner=runner)
    assert code == 1
    assert "stopped before its note was finished" in capsys.readouterr().err


def test_ratify_stops_at_a_trial_that_did_not_finish(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "query", _stand_in([_said(_PART), ProcessError("exit")]))
    monkeypatch.setattr("ariadne.graph.subgraph.write_subgraph", lambda *_: None)
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\n", encoding="utf-8")
    env = {"ANTHROPIC_API_KEY": "stand-in"}
    with pytest.raises(IncompleteRun, match="stopped"):
        cli._run_ratify(
            str(skill),
            entity="Halberd",
            out=str(tmp_path / "out"),
            base_skills=[str(skill)],
            env=env,
        )
    assert len(list((tmp_path / "out").rglob("citations.json"))) == 1  # no second trial is paid for


# ── No paid text is lost: a used repair, an interrupt, the MCP tool's own folder ──

_OTHER = "## ACH\nThe weather was fine [cite:g1]."


async def test_a_used_repair_leaves_the_draft_beside_the_note(
    tmp_path, monkeypatch, capsys
) -> None:
    _, note, _ = await _run(tmp_path, monkeypatch, [_result(_DRAFT)], [_result(_OTHER)])
    assert note == _OTHER
    draft = tmp_path / "synthetic" / "halberd" / "latest" / "draft.md"
    assert draft.read_text(encoding="utf-8") == _DRAFT
    (kept,) = [p for p in tmp_path.rglob("draft.md") if "latest" not in p.parts]
    assert str(kept) in capsys.readouterr().out


async def test_an_unchanged_note_has_no_second_copy(tmp_path, monkeypatch) -> None:
    await _run(tmp_path, monkeypatch, [_result(_DRAFT)], [_result("")], [_result("")])
    assert not list(tmp_path.rglob("draft.md"))


def _interrupted(stop: type[BaseException], *messages: Any) -> Any:
    async def query(**_: Any) -> Any:
        for message in messages:
            yield message
        raise stop

    return query


@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit, asyncio.CancelledError])
async def test_an_interrupt_during_the_first_run_keeps_the_text(
    tmp_path, monkeypatch, capsys, stop
) -> None:
    monkeypatch.setattr(cli, "query", _interrupted(stop, _said(_PART)))
    with pytest.raises(stop):
        await cli.run_workup("Halberd", str(tmp_path), {})
    (note,) = tmp_path.rglob("note.md")
    assert note.read_text(encoding="utf-8") == _PART
    recorded = json.loads((note.parent / "citations.json").read_text(encoding="utf-8"))
    assert recorded["ok"] is False and recorded["incomplete"] is True
    assert str(note.parent) in capsys.readouterr().err


async def test_an_interrupt_after_the_note_was_finished_keeps_it_unmarked(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(cli, "query", _interrupted(KeyboardInterrupt, _result(_DRAFT)))
    with pytest.raises(KeyboardInterrupt):
        await cli.run_workup("Halberd", str(tmp_path), {})
    (note,) = tmp_path.rglob("note.md")
    assert note.read_text(encoding="utf-8") == _DRAFT
    recorded = json.loads((note.parent / "citations.json").read_text(encoding="utf-8"))
    assert recorded["ok"] is False
    assert recorded["incomplete"] is False
    assert recorded["unchecked"] is True
    assert _run_governance(str(note.parent)) == 1
    with pytest.raises(IncompleteRun):
        from ariadne.runs import require_finished

        require_finished(note.parent)


async def test_an_unchecked_run_says_not_checked_and_is_replaced_on_final_write(
    tmp_path, monkeypatch
) -> None:
    from ariadne.report.html import extract_report_data, render_report

    monkeypatch.setattr(cli, "query", _interrupted(KeyboardInterrupt, _result(_PART)))
    with pytest.raises(KeyboardInterrupt):
        await cli.run_workup("Halberd", str(tmp_path), {})
    (note,) = tmp_path.rglob("note.md")
    run_dir = note.parent
    data = extract_report_data(run_dir)
    assert data["citations"]["unchecked"] is True
    html = render_report(run_dir)
    assert '"unchecked": true' in html
    assert '"not checked"' in html
    assert cli.main(["eval", str(run_dir)]) == 2

    # When a run finishes normally, the final write replaces the unchecked citations.json.
    code, _, citations = await _run(tmp_path / "full", monkeypatch, [_result(_PART)])
    assert code == 1
    assert citations["dangling"] == ["g1"]
    assert citations["unchecked"] is False


async def test_an_interrupt_before_any_text_leaves_no_folder(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "query", _interrupted(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        await cli.run_workup("Halberd", str(tmp_path), {})
    assert not list(tmp_path.iterdir())


@pytest.fixture
def mcp_tmp(tmp_path, monkeypatch) -> Path:
    """The folder the MCP tool makes its own temporary folders in."""
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr("ariadne.graph.subgraph.write_subgraph", lambda *_: None)
    return tmp_path


async def test_the_mcp_tool_keeps_and_names_the_draft_a_repair_replaced(
    mcp_tmp, monkeypatch
) -> None:
    monkeypatch.setattr(cli, "query", _stand_in([_result(_DRAFT)], [_result(_OTHER)]))
    out = await run_workup_tool("Halberd", env={})
    (kept,) = [p for p in mcp_tmp.rglob("draft.md") if "latest" not in p.parts]
    assert kept.read_text(encoding="utf-8") == _DRAFT
    assert _OTHER in out and str(kept) in out


async def test_the_mcp_tool_keeps_and_names_the_results_it_did_not_return(
    mcp_tmp, monkeypatch
) -> None:
    turn = [_result(_OTHER), _result("Background task done.")]
    monkeypatch.setattr(cli, "query", _stand_in(turn))
    out = await run_workup_tool("Halberd", env={})
    (kept,) = [p for p in mcp_tmp.rglob("results.md") if "latest" not in p.parts]
    assert "Background task done." in kept.read_text(encoding="utf-8")
    assert _OTHER in out and str(kept) in out and "draft" not in out


async def test_the_mcp_tool_deletes_its_folder_when_all_text_is_returned(
    mcp_tmp, monkeypatch
) -> None:
    monkeypatch.setattr(cli, "query", _stand_in([_result(_OTHER)]))
    out = await run_workup_tool("Halberd", env={})
    assert _OTHER in out and "draft" not in out
    assert not list(mcp_tmp.iterdir())


@pytest.mark.parametrize("during", ["first run", "repair"])
async def test_a_cancelled_mcp_call_keeps_the_folder_it_names(
    mcp_tmp, monkeypatch, capsys, during
) -> None:
    if during == "repair":

        async def interrupted(*_: Any, **__: Any) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(cli, "query", _stand_in([_result(_DRAFT)]))
        monkeypatch.setattr(cli, "repair_citations_loop", interrupted)
    else:
        monkeypatch.setattr(cli, "query", _interrupted(asyncio.CancelledError, _said(_PART)))
    with pytest.raises(asyncio.CancelledError):
        await run_workup_tool("Halberd", env={})
    (note,) = mcp_tmp.rglob("note.md")
    assert str(note.parent) in capsys.readouterr().err


async def test_a_cancelled_mcp_call_with_no_text_leaves_nothing(mcp_tmp, monkeypatch) -> None:
    monkeypatch.setattr(cli, "query", _interrupted(asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await run_workup_tool("Halberd", env={})
    assert not list(mcp_tmp.iterdir())


async def test_the_reason_a_repair_failed_is_printed(tmp_path, monkeypatch, capsys) -> None:
    repair = [_result("API Error: 529 overloaded", is_error=True)]
    await _run(tmp_path, monkeypatch, [_result(_DRAFT)], repair, repair)
    assert "the call failed: API Error: 529 overloaded" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("turns", "repair", "expect_incomplete"),
    [
        ([_result(_PART)], False, False),
        ([_said(_PART), ProcessError("exit", exit_code=1)], True, True),
    ],
    ids=["no-repair", "stopped-run"],
)
@pytest.mark.parametrize("exc", [RuntimeError("entails failed"), KeyboardInterrupt()])
async def test_entailment_failure_keeps_the_note_on_disk(
    tmp_path, monkeypatch, capsys, turns, repair, expect_incomplete, exc
) -> None:
    class BrokenVerifier:
        def entails(self, claim: str, evidence: str) -> bool:
            raise exc

    monkeypatch.setattr(cli, "query", _stand_in(turns))
    monkeypatch.setattr("ariadne.provenance.entailment.HHEMVerifier", BrokenVerifier)
    with pytest.raises(type(exc)):
        await cli.run_workup("Halberd", str(tmp_path), {}, repair=repair, with_entail=True)
    (note,) = tmp_path.rglob("note.md")
    assert note.read_text(encoding="utf-8") == _PART
    assert (note.parent / "provenance.jsonl").is_file()
    assert str(note.parent) in capsys.readouterr().err
    citations = note.parent / "citations.json"
    recorded = json.loads(citations.read_text(encoding="utf-8"))
    assert recorded["ok"] is False
    if expect_incomplete:
        assert recorded["incomplete"] is True
    else:
        assert recorded["incomplete"] is False
        assert recorded["unchecked"] is True
        assert _run_governance(str(note.parent)) == 1
        with pytest.raises(IncompleteRun):
            from ariadne.runs import require_finished

            require_finished(note.parent)


async def test_a_late_error_result_keeps_the_finished_note(tmp_path, monkeypatch) -> None:
    turns = [_result(_PART), _result("API Error: 529 overloaded", is_error=True)]
    code, note, citations = await _run(tmp_path, monkeypatch, turns)
    assert code == 1
    assert note == _PART
    assert citations["uncited"] == []
    assert citations["empty"] is False
    assert citations["incomplete"] is False


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ([_PART, "Background task done."], _PART),
        ([_PART, ""], _PART),
        ([_PART, "## Summary\nUpdated [cite:g2]."], "## Summary\nUpdated [cite:g2]."),
        (["First plain note.", ""], "First plain note."),
        (["First plain note.", "Second plain note."], "Second plain note."),
    ],
    ids=[
        "cited-then-bg",
        "cited-then-empty",
        "cited-then-cited",
        "plain-then-empty",
        "plain-then-plain",
    ],
)
async def test_a_second_finished_result_does_not_overwrite_the_note(
    tmp_path, monkeypatch, results, expected
) -> None:
    turns = [_result(r) for r in results]
    _, note, _ = await _run(tmp_path, monkeypatch, turns, [_result(expected)], [_result(expected)])
    assert note == expected


async def test_a_late_result_without_cost_or_usage_keeps_the_recorded_ones(
    tmp_path, monkeypatch
) -> None:
    first = ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="s",
        result=_PART,
        total_cost_usd=0.42,
        usage={"input_tokens": 100},
        model_usage={
            "claude-sonnet-4-6": {
                "inputTokens": 100,
                "outputTokens": 0,
                "cacheReadInputTokens": 0,
                "cacheCreationInputTokens": 0,
                "webSearchRequests": 0,
                "costUSD": 0.42,
                "contextWindow": 200000,
                "maxOutputTokens": 4096,
            }
        },
    )
    late_error = _result("API Error: 529 overloaded", is_error=True)
    await _run(tmp_path, monkeypatch, [first, late_error])
    manifest = json.loads(
        (tmp_path / "synthetic" / "halberd" / "latest" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["cost_usd"] == 0.42
    assert manifest["usage"] == {"input_tokens": 100}
    assert manifest["model"] == "claude-sonnet-4-6"


async def test_first_save_failure_prints_the_run_folder(tmp_path, monkeypatch, capsys) -> None:
    import errno

    real_open = Path.open

    def failing_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "provenance.jsonl" in self.name and any(m in mode for m in ("w", "x")):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(cli, "query", _stand_in([_result(_PART)]))
    monkeypatch.setattr(Path, "open", failing_open)
    with pytest.raises(OSError, match="No space left on device"):
        await cli.run_workup("Halberd", str(tmp_path), {})
    (cit,) = tmp_path.rglob("citations.json")
    assert str(cit.parent) in capsys.readouterr().err
    with pytest.raises(IncompleteRun):
        from ariadne.runs import require_finished

        require_finished(cit.parent)
    assert _run_governance(str(cit.parent)) != 0


async def test_draft_md_write_failure_prints_the_run_folder(tmp_path, monkeypatch, capsys) -> None:
    import errno

    real_write_text = Path.write_text

    def failing_write_text(self: Path, *args: Any, **kwargs: Any) -> int:
        if self.name == "draft.md":
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(cli, "query", _stand_in([_result(_DRAFT)], [_result(_OTHER)]))
    monkeypatch.setattr(Path, "write_text", failing_write_text)
    with pytest.raises(OSError, match="No space left on device"):
        await cli.run_workup("Halberd", str(tmp_path), {})
    (note,) = tmp_path.rglob("note.md")
    assert str(note.parent) in capsys.readouterr().err
    with pytest.raises(IncompleteRun):
        from ariadne.runs import require_finished

        require_finished(note.parent)
    assert _run_governance(str(note.parent)) == 1


async def test_multiple_finished_nonempty_results_are_saved_to_results_md(
    tmp_path, monkeypatch, capsys
) -> None:
    results = [_PART, "", "Background task done.", "Third result."]
    turns = [_result(r) for r in results]
    _, note, _ = await _run(tmp_path, monkeypatch, turns)
    assert note == _PART  # choice of the note stays as it is
    run = (tmp_path / "synthetic" / "halberd" / "latest").resolve()
    saved = (run / "results.md").read_text(encoding="utf-8")
    assert saved.index(_PART) < saved.index("Background task done.") < saved.index("Third result.")
    captured = capsys.readouterr()
    assert str(run / "results.md") in captured.out + captured.err


async def test_an_interrupt_keeps_every_finished_result(tmp_path, monkeypatch, capsys) -> None:
    turns = [_result(_PART), _result("Second result.")]
    monkeypatch.setattr(cli, "query", _interrupted(KeyboardInterrupt, *turns))
    with pytest.raises(KeyboardInterrupt):
        await cli.run_workup("Halberd", str(tmp_path), {})
    (saved,) = [p for p in tmp_path.rglob("results.md") if "latest" not in p.parts]
    assert "Second result." in saved.read_text(encoding="utf-8")
    capsys.readouterr()

    monkeypatch.setattr("ariadne.provenance.ledger.write_atomic", _full_disk)
    monkeypatch.setattr(cli, "query", _stand_in(turns))
    with pytest.raises(OSError, match="No space left"):
        await cli.run_workup("Halberd", str(tmp_path / "full"), {})
    assert f"the run is in {tmp_path / 'full'}" in capsys.readouterr().err


def _full_disk(*_args) -> None:
    raise OSError(28, "No space left on device")


async def test_single_nonempty_result_does_not_write_results_md(tmp_path, monkeypatch) -> None:
    turns = [_result(_PART), _result("")]
    await _run(tmp_path, monkeypatch, turns)
    run = (tmp_path / "synthetic" / "halberd" / "latest").resolve()
    assert not (run / "results.md").exists()


async def test_governance_and_assurance_name_an_unchecked_run(
    tmp_path, monkeypatch, capsys
) -> None:
    from ariadne.provenance.assurance import build_verdict
    from ariadne.provenance.citations import CitationReport
    from ariadne.provenance.governance import audit_read_only
    from ariadne.provenance.tradecraft import lint_estimative_language

    verdict = build_verdict(
        governance=audit_read_only([]),
        citations=CitationReport(ok=False, cited=[], dangling=[], unused=[], unchecked=True),
        coverage=None,
        tradecraft=lint_estimative_language(""),
        egress="inherit",
    )
    cit_axis = next(a for a in verdict.axes if a.key == "citations")
    assert cit_axis.detail == "the citations were not checked"

    monkeypatch.setattr(cli, "query", _interrupted(KeyboardInterrupt, _result(_DRAFT)))
    with pytest.raises(KeyboardInterrupt):
        await cli.run_workup("Halberd", str(tmp_path), {})
    (note,) = tmp_path.rglob("note.md")
    capsys.readouterr()
    assert _run_governance(str(note.parent)) == 1
    assert "the citations were not checked" in capsys.readouterr().out


async def test_writing_outputs_failure_prints_the_run_folder(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "query", _stand_in([_result(_DRAFT)]))
    monkeypatch.setattr("ariadne.graph.subgraph.write_subgraph", lambda *_: None)

    def broken_report(_out_dir: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("ariadne.report.html.write_report", broken_report)
    with pytest.raises(OSError, match="disk full"):
        await cli.run_workup("Halberd", str(tmp_path), {}, repair=False)
    (note,) = tmp_path.rglob("note.md")
    err = capsys.readouterr().err
    assert "Writing outputs" in err
    assert str(note.parent) in err
