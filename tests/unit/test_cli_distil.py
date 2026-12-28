"""`ariadne distil <run>` proposes a skill from an eval-certified run (ADR-0029)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from ariadne.cli import _run_distil, parse_args

if TYPE_CHECKING:
    from pathlib import Path

_TRAJECTORY = [
    {"id": "g1", "tool": "mcp__postgres__list_schemas", "tool_input": {}, "response_excerpt": "[]"},
    {
        "id": "g2",
        "tool": "mcp__neo4j__read_neo4j_cypher",
        "tool_input": {"query": "MATCH (p:Person {name:'Halberd'})-[:MEMBER_OF]->(u) RETURN u"},
        "response_excerpt": "[]",
    },
]


def _write_run(tmp_path: Path, *, grounded: bool = True) -> Path:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with (run_dir / "provenance.jsonl").open("w", encoding="utf-8") as fh:
        for entry in _TRAJECTORY:
            fh.write(json.dumps(entry) + "\n")
    (run_dir / "eval.json").write_text(
        json.dumps(
            {"entity": "Halberd", "grounded": grounded, "recall": 1.0, "fixture": "halberd"}
        ),
        encoding="utf-8",
    )
    (run_dir / "manifest.json").write_text(
        json.dumps({"run_id": "R1", "dataset": "synthetic", "entity": "Halberd", "git_sha": "abc"}),
        encoding="utf-8",
    )
    (run_dir / "note.md").write_text("# Note\nbody [cite:g2].", encoding="utf-8")
    return run_dir


def test_distil_flags_parse_with_defaults() -> None:
    a = parse_args(["distil", "runs/x"])
    assert a.run_dir == "runs/x"
    assert a.llm is False
    assert a.name is None
    assert a.out == "skills-proposed"
    b = parse_args(["distil", "runs/x", "--llm", "--name", "foo", "--out", "drafts"])
    assert b.llm is True
    assert b.name == "foo"
    assert b.out == "drafts"


def test_run_distil_llm_requires_an_api_key(monkeypatch, capsys, tmp_path) -> None:
    # Key-guard fires before load_run or any anthropic import: hermetic, nothing written.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    out = tmp_path / "out"
    rc = _run_distil(str(tmp_path / "nope"), out=str(out), llm=True)
    assert rc == 2
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err
    assert not out.exists()


def test_run_distil_deterministic_writes_a_ratifiable_draft(tmp_path, capsys) -> None:
    run_dir = _write_run(tmp_path)
    out = tmp_path / "drafts"
    rc = _run_distil(str(run_dir), out=str(out))
    assert rc == 0
    skill_dir = out / "entity-workup-synthetic"
    assert (skill_dir / "SKILL.md").is_file()
    assert (skill_dir / "skill-card.toml").is_file()
    # the operator is told how to ratify (propose -> ratify -> freeze)
    assert ".claude/skills" in capsys.readouterr().out


def test_run_distil_refuses_an_uncertified_run(tmp_path, capsys) -> None:
    run_dir = _write_run(tmp_path, grounded=False)
    out = tmp_path / "drafts"
    rc = _run_distil(str(run_dir), out=str(out))
    assert rc == 1
    assert "grounded" in capsys.readouterr().err.lower()
    assert not out.exists()


@pytest.mark.parametrize("name", ["../escaped", "/abs/olute", "..", "a/b", ""])
def test_run_distil_refuses_a_name_that_is_not_plain(tmp_path, capsys, name) -> None:
    run_dir = _write_run(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    rc = _run_distil(str(run_dir), out=str(tmp_path / "drafts"), name=name)
    assert rc == 2
    assert "name" in capsys.readouterr().err
    assert sorted(tmp_path.rglob("*")) == before


def test_run_distil_never_overwrites_an_existing_folder(tmp_path, capsys) -> None:
    run_dir = _write_run(tmp_path)
    skills = tmp_path / ".claude" / "skills"
    installed = skills / "entity-workup"
    installed.mkdir(parents=True)
    (installed / "SKILL.md").write_text("MINE", encoding="utf-8")
    rc = _run_distil(str(run_dir), out=str(skills), name="entity-workup")
    assert rc == 2
    assert str(installed) in capsys.readouterr().err
    assert (installed / "SKILL.md").read_text(encoding="utf-8") == "MINE"
    assert [p.name for p in installed.iterdir()] == ["SKILL.md"]


class _Distiller:
    model = "stand-in"
    calls = 0

    def call_llm(self, prompt: str) -> dict[str, str]:
        type(self).calls += 1
        return {"name": "../proposed", "description": "d", "body": "PAID BODY"}


def test_run_distil_llm_checks_a_given_name_before_it_pays(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    monkeypatch.setattr("ariadne.learning.distil.ClaudeSkillDistiller", _Distiller)
    monkeypatch.setattr(_Distiller, "calls", 0)
    (tmp_path / "drafts" / "taken").mkdir(parents=True)
    run_dir = str(_write_run(tmp_path))
    assert _run_distil(run_dir, out=str(tmp_path / "drafts"), llm=True, name="taken") == 2
    assert _Distiller.calls == 0


def test_run_distil_llm_prints_a_paid_draft_it_cannot_write(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    monkeypatch.setattr("ariadne.learning.distil.ClaudeSkillDistiller", _Distiller)
    rc = _run_distil(str(_write_run(tmp_path)), out=str(tmp_path / "drafts"), llm=True)
    captured = capsys.readouterr()
    assert rc == 2
    assert "../proposed" in captured.err
    assert "PAID BODY" in captured.out
    assert not (tmp_path / "proposed").exists()
