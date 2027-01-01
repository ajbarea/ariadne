"""Automated net-effect ratification — `ariadne ratify` (ADR-0034).

The orchestration that produces the paired with/without-skill runs `compare` measures: stage the
candidate skill OFF (baseline) vs ON (candidate), run N trials of each over the same instance,
score each, feed `compare`, and gate on the SkillTester invocation check. Hermetic throughout —
the live workup/score seams are injected.
"""

from __future__ import annotations

import contextlib
import json
import shutil
from pathlib import Path

import pytest

from ariadne.learning.netcheck import NetEffect
from ariadne.learning.ratify import (
    ArmSpec,
    _digests,
    apply_ratification,
    check_invocation,
    resolve_verdict,
    run_ratify,
    skill_name_of,
    stage_arms,
)
from ariadne.learning.runs import RunArtifacts, load_run, skills_invoked

_CLEAN = {
    "fixture": "halberd",
    "grounded": True,
    "recall": 1.0,
    "trajectory": 1.0,
    "supporting_fact_f1": 1.0,
    "citation_coverage": 1.0,
}
_DEGRADED = {**_CLEAN, "grounded": False, "citation_coverage": 0.8}


def _make_skill(parent: Path, name: str, body: str = "Do the thing.") -> Path:
    d = parent / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} skill.\n---\n\n# {name}\n\n{body}\n",
        encoding="utf-8",
    )
    return d


# --- skill_name_of -------------------------------------------------------------------


def test_skill_name_of_reads_frontmatter(tmp_path: Path) -> None:
    skill = _make_skill(tmp_path, "closing-citation-audit")
    assert skill_name_of(skill) == "closing-citation-audit"


def test_skill_name_of_raises_without_skill_md(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    with pytest.raises(FileNotFoundError):
        skill_name_of(tmp_path / "empty")


# A name is joined to a folder that `--apply` replaces, so only a plain one is accepted.
_BAD_NAMES = [
    "..",
    ".",
    "../outside",
    "a/b",
    "/abs/olute",
    "a\\b",
    "~",
    "",
    '""',
    "two words",
    "-lead",
    "a.b",
    "caf\u00e9",
    "x" * 65,
]


def _named(parent: Path, name: str, folder: str = "odd") -> Path:
    d = parent / folder
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d.\n---\n\nbody\n", "utf-8")
    return d


@pytest.mark.parametrize("name", _BAD_NAMES)
def test_skill_name_of_refuses_a_name_that_is_not_plain(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="name"):
        skill_name_of(_named(tmp_path, name))


@pytest.mark.parametrize("name", ["a", "7", "entity-workup", "entity-workup-My_store", "x" * 64])
def test_skill_name_of_accepts_a_plain_name(tmp_path: Path, name: str) -> None:
    assert skill_name_of(_named(tmp_path, name)) == name


def test_stage_arms_refuses_a_path_as_a_name(tmp_path: Path) -> None:
    # Staging joins the name to a folder too, on every run, `--apply` or not.
    base = _make_skill(tmp_path / "base", "entity-workup")
    cand = _named(tmp_path, str(tmp_path / "escaped"))
    with pytest.raises(ValueError, match="name"):
        stage_arms(cand, [base], tmp_path / "work")
    assert not (tmp_path / "escaped").exists()


# --- stage_arms ----------------------------------------------------------------------


def _skill_names(plugin_root: Path) -> set[str]:
    return {p.name for p in (plugin_root / "skills").iterdir() if p.is_dir()}


def test_stage_arms_new_skill_layers_on_top(tmp_path: Path) -> None:
    base = _make_skill(tmp_path / "base", "entity-workup")
    cand = _make_skill(tmp_path / "proposed", "closing-citation-audit")
    baseline, candidate = stage_arms(cand, [base], tmp_path / "work")

    assert isinstance(baseline, ArmSpec) and isinstance(candidate, ArmSpec)
    # baseline has only the base skill; candidate has base + the new skill layered on.
    assert _skill_names(baseline.plugin_path) == {"entity-workup"}
    assert _skill_names(candidate.plugin_path) == {"entity-workup", "closing-citation-audit"}


def test_stage_arms_deepened_skill_replaces_same_name(tmp_path: Path) -> None:
    base = _make_skill(tmp_path / "base", "entity-workup", body="ORIGINAL")
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="DEEPENED")
    baseline, candidate = stage_arms(cand, [base], tmp_path / "work")

    # Same-named candidate replaces the base in the candidate arm; baseline keeps the original.
    assert _skill_names(baseline.plugin_path) == {"entity-workup"}
    assert _skill_names(candidate.plugin_path) == {"entity-workup"}
    assert "ORIGINAL" in (baseline.plugin_path / "skills/entity-workup/SKILL.md").read_text()
    assert "DEEPENED" in (candidate.plugin_path / "skills/entity-workup/SKILL.md").read_text()


def test_stage_arms_plugin_root_is_parent_of_skills(tmp_path: Path) -> None:
    base = _make_skill(tmp_path / "base", "entity-workup")
    cand = _make_skill(tmp_path / "proposed", "x")
    baseline, candidate = stage_arms(cand, [base], tmp_path / "work")
    # The SDK plugins= path must be the plugin root (the parent of skills/), not skills/ itself.
    for arm in (baseline, candidate):
        assert (arm.plugin_path / "skills").is_dir()
        assert arm.plugin_path.name != "skills"


def test_stage_arms_writes_a_plugin_manifest(tmp_path: Path) -> None:
    # `--plugin-dir` must recognize each staged arm as a Claude Code plugin. The manifest is
    # technically optional (the CLI can auto-discover skills/ and derive a name from the dir), but
    # writing a minimal `.claude-plugin/plugin.json` removes that dependency on implicit behavior
    # and pins the plugin name — hence its skills' `plugin:skill` namespace — explicitly.
    base = _make_skill(tmp_path / "base", "entity-workup")
    cand = _make_skill(tmp_path / "proposed", "closing-citation-audit")
    baseline, candidate = stage_arms(cand, [base], tmp_path / "work")
    for arm in (baseline, candidate):
        manifest = arm.plugin_path / ".claude-plugin" / "plugin.json"
        assert manifest.is_file()
        assert json.loads(manifest.read_text())["name"] == arm.plugin_path.name


# --- check_invocation (the SkillTester gate, three states) ---------------------------


def _run_with_invoked(tmp_path: Path, name: str, invoked: list[str] | None) -> RunArtifacts:
    d = tmp_path / name
    d.mkdir()
    (d / "eval.json").write_text(json.dumps(_CLEAN), encoding="utf-8")
    manifest: dict = {"model": "m", "profile": "default", "params": {}}
    if invoked is not None:
        manifest["skills_invoked"] = invoked
    (d / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return load_run(d)


def test_skills_invoked_reader_distinguishes_absent_from_empty(tmp_path: Path) -> None:
    assert skills_invoked(_run_with_invoked(tmp_path, "a", None)) is None  # instrument absent
    assert skills_invoked(_run_with_invoked(tmp_path, "b", [])) == set()  # recorded, none fired
    assert skills_invoked(_run_with_invoked(tmp_path, "c", ["x"])) == {"x"}


def test_check_invocation_observed(tmp_path: Path) -> None:
    runs = [_run_with_invoked(tmp_path, f"r{i}", ["entity-workup", "new-skill"]) for i in range(3)]
    inv = check_invocation(runs, "new-skill")
    assert inv.observed is True and inv.signal_present is True


def test_check_invocation_signal_present_but_not_invoked(tmp_path: Path) -> None:
    runs = [_run_with_invoked(tmp_path, f"r{i}", ["entity-workup"]) for i in range(3)]
    inv = check_invocation(runs, "new-skill")
    assert inv.observed is False and inv.signal_present is True
    assert "ambient" in inv.note.lower()


def test_check_invocation_no_signal_recorded(tmp_path: Path) -> None:
    runs = [_run_with_invoked(tmp_path, f"r{i}", None) for i in range(3)]
    inv = check_invocation(runs, "new-skill")
    assert inv.observed is False and inv.signal_present is False


# --- resolve_verdict -----------------------------------------------------------------


def _net(verdict: str) -> NetEffect:  # a NetEffect carrying just the verdict resolve_verdict reads
    return NetEffect(
        deltas=(),
        repairs=0,
        regressions=0,
        net=0,
        verdict=verdict,
        caveats=[],
        n_baseline=0,
        n_candidate=0,
    )


def test_resolve_verdict_abstains_when_confounded() -> None:
    from ariadne.learning.ratify import InvocationCheck

    confounded = InvocationCheck("s", observed=False, signal_present=True, note="")
    assert resolve_verdict(_net("ratify"), confounded) == "abstain"


def test_resolve_verdict_passes_through_when_observed_or_unobserved() -> None:
    from ariadne.learning.ratify import InvocationCheck

    observed = InvocationCheck("s", observed=True, signal_present=True, note="")
    unobserved = InvocationCheck("s", observed=False, signal_present=False, note="")
    assert resolve_verdict(_net("ratify"), observed) == "ratify"
    assert resolve_verdict(_net("ratify"), unobserved) == "ratify"  # caveat, not a false reject
    assert resolve_verdict(_net("reject"), unobserved) == "reject"


# --- run_ratify (the full orchestration, hermetic via injected seams) ----------------


def _fake_seams(out_root: Path, scores: dict[str, dict], invoked: dict[str, list[str] | None]):
    """A runner + scorer that fabricate a scored run dir per trial, keyed by arm label."""
    counter = {"n": 0}

    def runner(*, arm: ArmSpec, entity: str, dataset: str, env: dict, out_root: Path) -> Path:
        counter["n"] += 1
        d = out_root / f"{arm.label}-{counter['n']}"
        d.mkdir(parents=True)
        manifest: dict = {"model": "m", "profile": "default", "params": {}}
        inv = invoked.get(arm.label)
        if inv is not None:
            manifest["skills_invoked"] = inv
        (d / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (d / "provenance.jsonl").write_text("", encoding="utf-8")
        (d / "note.md").write_text("note", encoding="utf-8")
        return d

    def scorer(run_dir: Path, fixture: str) -> None:
        label = "candidate" if "candidate" in Path(run_dir).name else "baseline"
        (Path(run_dir) / "eval.json").write_text(json.dumps(scores[label]), encoding="utf-8")

    return runner, scorer


def test_run_ratify_ratifies_when_candidate_repairs(tmp_path: Path) -> None:
    base = _make_skill(tmp_path / "base", "entity-workup")
    cand = _make_skill(tmp_path / "proposed", "new-skill")
    runner, scorer = _fake_seams(
        tmp_path / "out",
        scores={"baseline": _DEGRADED, "candidate": _CLEAN},
        invoked={"baseline": ["entity-workup"], "candidate": ["entity-workup", "new-skill"]},
    )
    outcome = run_ratify(
        candidate_skill=cand,
        entity="Halberd",
        dataset="synthetic",
        fixture="halberd",
        n=3,
        env={},
        out_root=tmp_path / "out",
        base_skills=[base],
        runner=runner,
        scorer=scorer,
        workdir=tmp_path / "work",
    )
    assert len(outcome.baseline_runs) == 3 and len(outcome.candidate_runs) == 3
    assert outcome.net.repairs >= 1
    assert outcome.invocation.observed is True
    assert outcome.verdict == "ratify"


def test_run_ratify_digests_the_staged_candidate_not_later_original(tmp_path: Path) -> None:
    base = _make_skill(tmp_path / "base", "entity-workup")
    cand = _make_skill(tmp_path / "proposed", "new-skill", body="STAGED")
    runner, scorer = _fake_seams(
        tmp_path / "out",
        scores={"baseline": _DEGRADED, "candidate": _CLEAN},
        invoked={"baseline": ["entity-workup"], "candidate": ["entity-workup", "new-skill"]},
    )
    real_runner = runner
    staged: dict[Path, str] = {}

    def editing_runner(*, arm, **kwargs):
        staged_folder = arm.plugin_path / "skills" / "new-skill"
        staged.update(_digests(staged_folder))
        result = real_runner(arm=arm, **kwargs)
        (cand / "SKILL.md").write_text(
            "---\nname: new-skill\ndescription: edited.\n---\n\nEDITED\n",
            encoding="utf-8",
        )
        return result

    outcome = run_ratify(
        candidate_skill=cand,
        entity="Halberd",
        dataset="synthetic",
        fixture="halberd",
        n=1,
        env={},
        out_root=tmp_path / "out",
        base_skills=[base],
        runner=editing_runner,
        scorer=scorer,
    )
    assert outcome.expected_digests == staged


def test_run_ratify_digests_staged_copy_when_original_changes_at_digest_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _make_skill(tmp_path / "base", "entity-workup")
    cand = _make_skill(tmp_path / "proposed", "new-skill", body="STAGED")
    runner, scorer = _fake_seams(
        tmp_path / "out",
        scores={"baseline": _DEGRADED, "candidate": _CLEAN},
        invoked={"baseline": ["entity-workup"], "candidate": ["entity-workup", "new-skill"]},
    )
    staged: dict[Path, str] = {}
    real_runner = runner
    real_digests = _digests
    edited = False

    def editing_digests(folder: Path) -> dict[Path, str]:
        nonlocal edited
        if not edited:
            (cand / "SKILL.md").write_text(
                "---\nname: new-skill\ndescription: edited.\n---\n\nEDITED\n",
                encoding="utf-8",
            )
            edited = True
        return real_digests(folder)

    def staged_runner(*, arm, **kwargs):
        staged_folder = arm.plugin_path / "skills" / "new-skill"
        if arm.label == "candidate":
            staged.update(real_digests(staged_folder))
        return real_runner(arm=arm, **kwargs)

    monkeypatch.setattr("ariadne.learning.ratify._digests", editing_digests)
    outcome = run_ratify(
        candidate_skill=cand,
        entity="Halberd",
        dataset="synthetic",
        fixture="halberd",
        n=1,
        env={},
        out_root=tmp_path / "out",
        base_skills=[base],
        runner=staged_runner,
        scorer=scorer,
    )
    assert edited
    assert outcome.expected_digests == staged


def test_run_ratify_digests_before_trials_not_after_them(tmp_path: Path) -> None:
    base = _make_skill(tmp_path / "base", "entity-workup")
    cand = _make_skill(tmp_path / "proposed", "new-skill", body="BEFORE")
    runner, scorer = _fake_seams(
        tmp_path / "out",
        scores={"baseline": _DEGRADED, "candidate": _CLEAN},
        invoked={"baseline": ["entity-workup"], "candidate": ["entity-workup", "new-skill"]},
    )
    real_runner = runner
    before: dict[Path, str] = {}

    def editing_staged_runner(*, arm, **kwargs):
        staged = arm.plugin_path / "skills" / "new-skill"
        if arm.label != "candidate":
            return real_runner(arm=arm, **kwargs)
        before.update(_digests(staged))
        result = real_runner(arm=arm, **kwargs)
        (staged / "SKILL.md").write_text(
            "---\nname: new-skill\ndescription: edited during trial.\n---\n\nAFTER\n",
            encoding="utf-8",
        )
        return result

    outcome = run_ratify(
        candidate_skill=cand,
        entity="Halberd",
        dataset="synthetic",
        fixture="halberd",
        n=1,
        env={},
        out_root=tmp_path / "out",
        base_skills=[base],
        runner=editing_staged_runner,
        scorer=scorer,
    )
    assert outcome.expected_digests == before


def test_run_ratify_abstains_when_skill_never_fires(tmp_path: Path) -> None:
    base = _make_skill(tmp_path / "base", "entity-workup")
    cand = _make_skill(tmp_path / "proposed", "new-skill")
    # Candidate scores better, but the new skill never fired — the delta is ambient variance.
    runner, scorer = _fake_seams(
        tmp_path / "out",
        scores={"baseline": _DEGRADED, "candidate": _CLEAN},
        invoked={"baseline": ["entity-workup"], "candidate": ["entity-workup"]},
    )
    outcome = run_ratify(
        candidate_skill=cand,
        entity="Halberd",
        dataset="synthetic",
        fixture="halberd",
        n=3,
        env={},
        out_root=tmp_path / "out",
        base_skills=[base],
        runner=runner,
        scorer=scorer,
        workdir=tmp_path / "work",
    )
    assert outcome.net.verdict == "ratify"  # the raw measurement
    assert outcome.verdict == "abstain"  # ...but gated by the invocation confound


@pytest.mark.parametrize("ending", [None, RuntimeError("no store"), KeyboardInterrupt("Ctrl-C")])
def test_the_staged_copies_go_when_the_trials_end(tmp_path: Path, monkeypatch, ending) -> None:
    """The temporary folder is ours: gone when the trials end, fail or are interrupted, read-only skills included."""
    temporary = tmp_path / "T"
    temporary.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temporary))
    cand = _make_skill(tmp_path / "proposed", "new-skill")
    cand.chmod(0o500)
    fabricate, scorer = _fake_seams(
        tmp_path / "out", scores={"baseline": _CLEAN, "candidate": _CLEAN}, invoked={}
    )
    staged: list[Path] = []

    def runner(*, arm: ArmSpec, **kwargs) -> Path:
        assert (arm.plugin_path / "skills").is_dir()
        staged.append(arm.plugin_path)
        if arm.label == "candidate" and ending:
            raise ending
        return fabricate(arm=arm, **kwargs)

    with pytest.raises(type(ending)) if ending else contextlib.nullcontext() as raised:
        run_ratify(
            candidate_skill=cand,
            entity="Halberd",
            dataset="synthetic",
            fixture="halberd",
            n=1,
            env={},
            out_root=tmp_path / "out",
            base_skills=[cand],
            runner=runner,
            scorer=scorer,
        )
    cand.chmod(0o700)
    assert raised is None or raised.value is ending
    assert len(staged) == 2 and all(temporary in path.parents for path in staged)
    assert list(temporary.iterdir()) == []
    assert (cand / "SKILL.md").is_file() and list((tmp_path / "out").iterdir())


def test_a_staging_folder_the_caller_named_is_kept(tmp_path: Path) -> None:
    cand = _make_skill(tmp_path / "proposed", "new-skill")
    runner, scorer = _fake_seams(
        tmp_path / "out", scores={"baseline": _CLEAN, "candidate": _CLEAN}, invoked={}
    )
    run_ratify(
        candidate_skill=cand,
        entity="Halberd",
        dataset="synthetic",
        fixture="halberd",
        n=1,
        env={},
        out_root=tmp_path / "out",
        base_skills=[cand],
        runner=runner,
        scorer=scorer,
        workdir=tmp_path / "work",
    )
    assert {p.name for p in (tmp_path / "work").iterdir()} == {"baseline", "candidate"}


# --- apply_ratification (the opt-in freeze) ------------------------------------------


def test_apply_ratification_copies_into_skills_root(tmp_path: Path) -> None:
    cand = _make_skill(tmp_path / "proposed", "new-skill", body="FRESH")
    skills_root = tmp_path / ".claude" / "skills"
    dest = apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
    assert dest == skills_root / "new-skill"
    assert "FRESH" in (dest / "SKILL.md").read_text()


def test_apply_copies_then_ignores_an_edit_to_the_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cand = _make_skill(tmp_path / "proposed", "new-skill", body="STAGED")
    skills_root = tmp_path / ".claude" / "skills"
    expected = _digests(cand)
    real_copytree = shutil.copytree

    def copy_then_edit(src: Path, dst: Path, *args, **kwargs):
        copied = real_copytree(src, dst, *args, **kwargs)
        (cand / "SKILL.md").write_text(
            "---\nname: new-skill\ndescription: edited.\n---\n\nEDITED AFTER COPY\n",
            encoding="utf-8",
        )
        return copied

    monkeypatch.setattr(shutil, "copytree", copy_then_edit)
    dest = apply_ratification(cand, skills_root=skills_root, expected_digests=expected)
    assert "STAGED" in (dest / "SKILL.md").read_text()
    assert "EDITED AFTER COPY" not in (dest / "SKILL.md").read_text()


def test_apply_refuses_when_original_changes_just_before_copy(
    tmp_path: Path, skills_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cand = _make_skill(tmp_path / "proposed", "new-skill", body="STAGED")
    expected = _digests(cand)
    old_bytes = (skills_root / "entity-workup" / "SKILL.md").read_bytes()
    real_copytree = shutil.copytree

    def edit_then_copy(src: Path, dst: Path, *args, **kwargs):
        (cand / "SKILL.md").write_text(
            "---\nname: new-skill\ndescription: edited.\n---\n\nEDITED BEFORE COPY\n",
            encoding="utf-8",
        )
        return real_copytree(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copytree", edit_then_copy)
    with pytest.raises(ValueError, match=r"edited SKILL\.md"):
        apply_ratification(cand, skills_root=skills_root, expected_digests=expected)
    assert (skills_root / "entity-workup" / "SKILL.md").read_bytes() == old_bytes
    assert not list(skills_root.rglob(".ratify-*"))


def test_apply_ratification_replaces_existing(tmp_path: Path) -> None:
    skills_root = tmp_path / ".claude" / "skills"
    _make_skill(skills_root, "entity-workup", body="OLD")
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    dest = apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
    assert "NEW" in (dest / "SKILL.md").read_text()
    assert "OLD" not in (dest / "SKILL.md").read_text()


@pytest.mark.parametrize(
    ("change", "label"),
    [
        ("edit", "edited SKILL.md"),
        ("add", "added later.md"),
        ("remove", "removed extra.md"),
        ("subfolder", "edited references/detail.md"),
    ],
)
def test_apply_refuses_a_changed_staged_copy(
    tmp_path: Path, skills_root: Path, change: str, label: str
) -> None:
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="TESTED")
    (cand / "extra.md").write_text("extra", encoding="utf-8")
    (cand / "references").mkdir()
    (cand / "references" / "detail.md").write_text("original", encoding="utf-8")
    expected = _digests(cand)
    old_bytes = (skills_root / "entity-workup" / "SKILL.md").read_bytes()

    if change == "edit":
        (cand / "SKILL.md").write_text(
            "---\nname: entity-workup\ndescription: edited.\n---\n\nEDITED\n",
            encoding="utf-8",
        )
    elif change == "add":
        (cand / "later.md").write_text("later", encoding="utf-8")
    elif change == "remove":
        (cand / "extra.md").unlink()
    else:
        (cand / "references" / "detail.md").write_text("edited", encoding="utf-8")

    with pytest.raises(ValueError, match=label):
        apply_ratification(
            cand,
            skills_root=skills_root,
            expected_digests=expected,
        )
    assert (skills_root / "entity-workup" / "SKILL.md").read_bytes() == old_bytes
    assert not list(skills_root.rglob(".ratify-*"))


def test_apply_refuses_missing_expected_digests(tmp_path: Path, skills_root: Path) -> None:
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="TESTED")
    old_bytes = (skills_root / "entity-workup" / "SKILL.md").read_bytes()
    with pytest.raises(ValueError, match="staged skill digests"):
        apply_ratification(cand, skills_root=skills_root, expected_digests={})
    assert (skills_root / "entity-workup" / "SKILL.md").read_bytes() == old_bytes


def test_apply_digest_mismatch_lists_at_most_five_changes(
    tmp_path: Path, skills_root: Path
) -> None:
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="TESTED")
    expected = _digests(cand)
    for index in range(6):
        (cand / f"changed-{index}.md").write_text("new", encoding="utf-8")
    with pytest.raises(ValueError) as refusal:
        apply_ratification(
            cand,
            skills_root=skills_root,
            expected_digests=expected,
        )
    message = str(refusal.value)
    assert message.count("added ") == 5
    assert "+1 more" in message
    assert "Skill changed since it was staged for the trials" in message
    assert "Run a new ratify run before applying" in message


def _tree(root: Path) -> dict[str, str]:
    """Every file under ``root`` with its text, so a test can say nothing changed."""
    return {str(p.relative_to(root)): p.read_text() for p in root.rglob("*") if p.is_file()}


def _refused(cand: Path, skills_root: Path, whole: Path, *, reason: str) -> None:
    before = _tree(whole)
    with pytest.raises(ValueError, match=reason):
        apply_ratification(
            cand,
            skills_root=skills_root,
            expected_digests=_digests(cand) if cand.exists() else {},
        )
    assert _tree(whole) == before
    assert not list(whole.rglob(".ratify-*"))


@pytest.fixture
def skills_root(tmp_path: Path) -> Path:
    root = tmp_path / ".claude" / "skills"
    _make_skill(root, "entity-workup", body="OLD")
    return root


def test_apply_refuses_the_installed_skill_itself(tmp_path: Path, skills_root: Path) -> None:
    _refused(
        skills_root / "entity-workup",
        skills_root,
        tmp_path,
        reason="installed skill",
    )


def test_apply_refuses_the_installed_skill_by_another_spelling(
    tmp_path: Path, skills_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _refused(
        Path(".claude/skills/../skills/entity-workup"),
        skills_root,
        tmp_path,
        reason="installed skill",
    )


def test_apply_refuses_a_link_to_the_installed_skill(tmp_path: Path, skills_root: Path) -> None:
    link = tmp_path / "proposed"
    link.symlink_to(skills_root / "entity-workup", target_is_directory=True)
    _refused(link, skills_root, tmp_path, reason="installed skill")


def test_apply_refuses_a_candidate_inside_the_installed_skill(
    tmp_path: Path, skills_root: Path
) -> None:
    cand = _named(skills_root / "entity-workup", "entity-workup", "draft")
    link = tmp_path / "proposed"
    link.symlink_to(cand, target_is_directory=True)
    _refused(cand, skills_root, tmp_path, reason="installed skill")
    _refused(link, skills_root, tmp_path, reason="installed skill")


@pytest.mark.parametrize("name", ["entity-workup", "new-skill"])
def test_apply_refuses_a_candidate_that_contains_the_skills_folder(
    tmp_path: Path, skills_root: Path, name: str
) -> None:
    (tmp_path / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")
    _refused(tmp_path, skills_root, tmp_path, reason="contains the skills folder")


@pytest.mark.parametrize("name", _BAD_NAMES)
def test_apply_refuses_a_name_that_is_not_plain(
    tmp_path: Path, skills_root: Path, name: str
) -> None:
    _refused(
        _named(tmp_path / "proposed", name),
        skills_root,
        tmp_path,
        reason="is not plain",
    )


def test_apply_refuses_an_installed_skill_that_is_a_link(tmp_path: Path) -> None:
    real = _make_skill(tmp_path / "dotfiles", "entity-workup", body="OLD")
    root = tmp_path / ".claude" / "skills"
    root.mkdir(parents=True)
    (root / "entity-workup").symlink_to(real, target_is_directory=True)
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    _refused(cand, root, tmp_path, reason="link or a file")
    assert (root / "entity-workup").is_symlink()


def test_apply_refuses_a_file_or_a_dangling_link_at_the_target(tmp_path: Path) -> None:
    root = tmp_path / ".claude" / "skills"
    root.mkdir(parents=True)
    (root / "a-file").write_text("mine", encoding="utf-8")
    (root / "dangling").symlink_to(tmp_path / "gone")
    for name in ("a-file", "dangling"):
        _refused(
            _make_skill(tmp_path / "proposed", name),
            root,
            tmp_path,
            reason="link or a file",
        )
    assert (root / "dangling").is_symlink()


def test_apply_through_a_linked_skills_folder(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "skills"
    installed = _make_skill(real, "entity-workup", body="OLD")
    root = tmp_path / "skills"
    root.symlink_to(real, target_is_directory=True)
    # The same skill reached by its real path is still the same skill.
    _refused(installed, root, tmp_path, reason="installed skill")
    # A different folder is copied through the link, which stays a link.
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    dest = apply_ratification(cand, skills_root=root, expected_digests=_digests(cand))
    assert dest == installed
    assert "NEW" in (installed / "SKILL.md").read_text()
    assert root.is_symlink()


def test_apply_from_a_sibling_in_the_skills_folder(skills_root: Path) -> None:
    cand = _named(skills_root, "entity-workup", "entity-workup-draft")
    dest = apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
    assert "body" in (dest / "SKILL.md").read_text()
    assert sorted(p.name for p in skills_root.iterdir()) == ["entity-workup", "entity-workup-draft"]


def test_apply_replaces_the_whole_folder_and_leaves_no_scratch(
    tmp_path: Path, skills_root: Path
) -> None:
    (skills_root / "entity-workup" / "stale.md").write_text("old", encoding="utf-8")
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    dest = apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
    assert _tree(dest) == _tree(cand)
    assert [p.name for p in skills_root.iterdir()] == ["entity-workup"]


def test_apply_keeps_the_old_skill_when_the_copy_fails_halfway(
    tmp_path: Path, skills_root: Path
) -> None:
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    (cand / "missing.md").symlink_to(tmp_path / "gone")  # copytree copies the rest, then raises
    before = _tree(skills_root)
    with pytest.raises(shutil.Error):
        apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
    assert _tree(skills_root) == before
    assert [p.name for p in skills_root.iterdir()] == ["entity-workup"]


def _fail_rename(monkeypatch: pytest.MonkeyPatch, sources: set[str]) -> None:
    """Make ``Path.rename`` fail for a source of one of these names (`old`: the set-aside skill)."""
    real = Path.rename

    def rename(self: Path, target: Path) -> Path:
        if self.name.split("-")[0] in sources or self.name in sources:
            raise PermissionError(f"in use: {self}")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", rename)


@pytest.mark.parametrize("step", ["entity-workup", "new"])
def test_apply_restores_the_old_skill_when_the_swap_fails(
    tmp_path: Path, skills_root: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    before = _tree(skills_root)
    _fail_rename(monkeypatch, {step})
    with pytest.raises(PermissionError):
        apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
    assert _tree(skills_root) == before
    assert [p.name for p in skills_root.iterdir()] == ["entity-workup"]


def test_apply_never_deletes_an_old_skill_it_could_not_put_back(
    tmp_path: Path, skills_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    _fail_rename(monkeypatch, {"new", "old"})
    with pytest.raises(OSError, match="old skill is in"):
        apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
    (kept,) = skills_root.glob(".ratify-*/old-entity-workup/SKILL.md")
    assert "OLD" in kept.read_text()
    # The next apply says where it is and how to restore it, and changes nothing.
    monkeypatch.undo()
    with pytest.raises(ValueError, match="earlier apply stopped") as refusal:
        apply_ratification(cand, skills_root=skills_root, expected_digests={})
    assert str(kept.parent) in str(refusal.value)
    assert str(skills_root / "entity-workup") in str(refusal.value)
    assert "OLD" in kept.read_text()


def test_apply_from_inside_the_installed_skill_with_a_relative_root(
    tmp_path: Path, skills_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `..` names another folder once the swap moves the folder we stand in.
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    monkeypatch.chdir(skills_root / "entity-workup")
    dest = apply_ratification(
        "../../../proposed/entity-workup",
        skills_root="..",
        expected_digests=_digests(cand),
    )
    assert dest == skills_root / "entity-workup"
    assert _tree(dest) == _tree(cand)
    assert [p.name for p in skills_root.iterdir()] == ["entity-workup"]


@pytest.mark.parametrize("when", ["before", "after"])
def test_apply_keeps_the_old_skill_when_the_new_copy_vanishes(
    tmp_path: Path, skills_root: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    before = _tree(skills_root)
    real = Path.rename

    def rename(self: Path, target: Path) -> Path:
        if self.name != "new":
            return real(self, target)
        if when == "before":
            shutil.rmtree(self)
            return real(self, target)
        moved = real(self, target)
        shutil.rmtree(target)
        return moved

    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(OSError):
        apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
    assert _tree(skills_root) == before
    assert [p.name for p in skills_root.iterdir()] == ["entity-workup"]


def test_apply_keeps_the_old_skill_when_another_folder_takes_its_place(
    tmp_path: Path, skills_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    real = Path.rename

    def rename(self: Path, target: Path) -> Path:
        if self.name == "new":
            shutil.rmtree(self)
            _make_skill(skills_root, "entity-workup", body="SOMEONE ELSE")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(OSError, match="old skill is in"):
        apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
    (kept,) = skills_root.glob(".ratify-*/old-*/SKILL.md")
    assert "OLD" in kept.read_text()


@pytest.mark.parametrize("side", ["installed", "candidate"])
def test_apply_leaves_no_scratch_behind_a_read_only_folder(
    tmp_path: Path, skills_root: Path, side: str
) -> None:
    cand = _make_skill(tmp_path / "proposed", "entity-workup", body="NEW")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o555)
    owner = skills_root / "entity-workup" if side == "installed" else cand
    sub = owner / "references"
    sub.mkdir()
    (sub / "a.md").write_text("a", encoding="utf-8")
    if side == "installed":
        (owner / "link").symlink_to(elsewhere, target_is_directory=True)
    else:
        (owner / "missing.md").symlink_to(tmp_path / "gone")  # stops the copy after `references`
    sub.chmod(0o555)
    try:
        if side == "installed":
            apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
        else:
            with pytest.raises(shutil.Error):
                apply_ratification(cand, skills_root=skills_root, expected_digests=_digests(cand))
        assert [p.name for p in skills_root.iterdir()] == ["entity-workup"]
        assert elsewhere.stat().st_mode & 0o777 == 0o555  # a link is removed, never followed
    finally:
        if sub.exists():
            sub.chmod(0o755)


@pytest.mark.parametrize("left", ["new", None], ids=["during-the-copy", "before-the-copy"])
def test_a_folder_left_by_a_killed_copy_is_named(tmp_path: Path, left: str | None) -> None:
    skills_root = tmp_path / "skills"
    installed = _make_skill(skills_root, "entity-workup")
    scratch = skills_root / ".ratify-abc"
    (scratch / left if left else scratch).mkdir(parents=True)
    cand = _make_skill(tmp_path / "proposed", "entity-workup")
    with pytest.raises(ValueError, match="earlier apply stopped") as refusal:
        apply_ratification(cand, skills_root=skills_root, expected_digests={})
    assert str(scratch) in str(refusal.value)
    assert "delete" in str(refusal.value)
    assert scratch.is_dir() and (installed / "SKILL.md").is_file()
