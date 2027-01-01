"""Automated net-effect ratification — produce the paired runs `compare` measures (ADR-0034).

`compare` ([ADR-0031]) nets a candidate artifact's repairs vs regressions on the same eval
instance, but a human must hand-produce the paired runs. `ratify` closes that gap: it stages two
arms (the candidate skill OFF vs ON), runs N trials of each over the same instance, scores each,
and feeds `compare`. Per SkillTester it also gates on an invocation check — if the candidate skill
never fired in the candidate arm, the measured delta is ambient model variance, not the skill, so
the verdict abstains rather than ratify.

The orchestration is hermetic: the live workup + scoring are *injected* seams (the CLI supplies the
real ones; tests supply fakes), so producing-and-measuring is testable without spending API.

# research(2026-06): counterfactual with-skill/without-skill paired runs, effect visible under
# saturation/cancellation (Counterfactual Trace Auditing, arXiv 2605.11946); matched baseline with
# the skill disabled + an invocation gate so ambient capability is not misattributed to the skill,
# ~14% help / ~78% no-effect / ~8% harm (SkillTester, arXiv 2603.28815). ADR-0034.
# research(2026-12): a skill name is at most 64 lowercase letters, digits and hyphens
# (agentskills.io/specification); capitals and `_` pass here because `distil` puts a dataset's name
# in the skill's. A rename within one filesystem is atomic (Python docs, os.rename).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from ariadne.learning.netcheck import compare, render_comparison_md
from ariadne.learning.runs import load_run, skills_invoked

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ariadne.learning.netcheck import NetEffect
    from ariadne.learning.runs import RunArtifacts


_PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


@dataclass(frozen=True)
class ArmSpec:
    """One staged arm: a plugin directory the workup loads its skills from (ADR-0034)."""

    label: str  # "baseline" | "candidate"
    plugin_path: Path  # the plugin root — the parent of skills/, what the SDK `plugins=` wants


@dataclass(frozen=True)
class InvocationCheck:
    """Did the candidate skill actually fire in the candidate arm (the SkillTester gate)?"""

    expected: str
    observed: bool  # the expected skill fired in >= 1 candidate run
    signal_present: bool  # >= 1 candidate run recorded a skills_invoked signal at all
    note: str


@dataclass(frozen=True)
class RatifyOutcome:
    """The measured ratification evidence a human (or `--apply`) acts on."""

    net: NetEffect
    invocation: InvocationCheck
    baseline_runs: tuple[str, ...]
    candidate_runs: tuple[str, ...]
    verdict: str  # compare's verdict, downgraded to "abstain" if the invocation is confounded
    expected_skill: str
    expected_digests: dict[Path, str]

    @property
    def digests(self) -> dict[Path, str]:
        """Backward-compatible short name for the staged skill digests."""
        return self.expected_digests


class ArmRunner(Protocol):
    """Run one workup for an arm and return its (existing) run dir."""

    def __call__(
        self, *, arm: ArmSpec, entity: str, dataset: str, env: dict[str, str], out_root: Path
    ) -> Path: ...


class ArmScorer(Protocol):
    """Score a run dir against the planted-needle fixture, persisting its eval.json."""

    def __call__(self, run_dir: Path, fixture: str) -> None: ...


def plain_name(name: str) -> str:
    """``name`` if it can be one folder's name, else ``ValueError``. Every writer joins it to a path."""
    if not _PLAIN_NAME.fullmatch(name):
        raise ValueError(
            f"the skill name {name!r} is not plain: use 1 to 64 letters, digits, hyphens and "
            "underscores, starting with a letter or digit"
        )
    return name


def skill_name_of(skill_dir: str | Path) -> str:
    """The ``name:`` from a skill dir's ``SKILL.md`` frontmatter.

    Raises ``FileNotFoundError`` if there is no ``SKILL.md`` and ``ValueError`` if it carries no
    ``name:`` or one that is not a plain skill name. The name is joined to the staging folder and
    to the skills folder, so a name that is a path would write outside both.
    """
    md = (Path(skill_dir) / "SKILL.md").read_text(encoding="utf-8")
    parts = md.split("---", 2)
    block = parts[1] if len(parts) >= 3 and parts[0].strip() == "" else md
    m = re.search(r"^name:(.*)$", block, re.MULTILINE)
    if not m:
        raise ValueError(f"{skill_dir}/SKILL.md has no `name:` frontmatter")
    try:
        return plain_name(m.group(1).strip())
    except ValueError as exc:
        raise ValueError(f"{skill_dir}/SKILL.md: {exc}") from None


def _stage_plugin(root: Path, label: str, skills: dict[str, Path]) -> ArmSpec:
    skills_dir = root / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    for name, src in skills.items():
        shutil.copytree(src, skills_dir / name, dirs_exist_ok=True)
    # A minimal manifest so `--plugin-dir` recognizes the dir as a plugin and the plugin name (the
    # staged skills' `plugin:skill` namespace) is pinned, not implicitly derived from a temp dir.
    manifest_dir = root / ".claude-plugin"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    (manifest_dir / "plugin.json").write_text(json.dumps({"name": label}), encoding="utf-8")
    return ArmSpec(label=label, plugin_path=root)


def stage_arms(
    candidate_skill: str | Path, base_skills: Sequence[str | Path], workdir: str | Path
) -> tuple[ArmSpec, ArmSpec]:
    """Stage the baseline (candidate OFF) and candidate (candidate ON) arms as plugin dirs.

    The candidate ON arm is the base skills with the proposal layered in — *replacing* a same-named
    base skill (a deepened ``entity-workup``) or *adding* a new one (a distilled aux skill). Both
    cases reduce to: drop any base skill the candidate shadows, then add the candidate.
    """
    candidate_skill = Path(candidate_skill)
    workdir = Path(workdir)
    cand_name = skill_name_of(candidate_skill)
    base_by_name = {skill_name_of(b): Path(b) for b in base_skills}

    baseline = _stage_plugin(workdir / "baseline", "baseline", base_by_name)
    cand_by_name = {n: p for n, p in base_by_name.items() if n != cand_name}
    cand_by_name[cand_name] = candidate_skill
    candidate = _stage_plugin(workdir / "candidate", "candidate", cand_by_name)
    return baseline, candidate


def check_invocation(candidate_runs: Sequence[RunArtifacts], expected: str) -> InvocationCheck:
    """Was ``expected`` actually invoked across the candidate arm (SkillTester confound control)?

    Three honest states: *observed* (proceed on compare's verdict); *signal present but never
    invoked* (the delta is ambient variance — the verdict must abstain); *no signal recorded* (a
    legacy run predating stream-recording — a caveat, never a false reject; current workups record
    the signal off the message stream, ADR-0034).
    """
    present = [s for r in candidate_runs if (s := skills_invoked(r)) is not None]
    if not present:
        return InvocationCheck(
            expected,
            observed=False,
            signal_present=False,
            note=(
                "invocation signal not recorded by these runs (legacy runs predating "
                "stream-recording) — proceeding on the net-effect verdict; a current workup "
                "records it off the message stream (ADR-0034)."
            ),
        )
    if any(expected in s for s in present):
        return InvocationCheck(
            expected,
            observed=True,
            signal_present=True,
            note=f"`{expected}` fired in the candidate arm.",
        )
    return InvocationCheck(
        expected,
        observed=False,
        signal_present=True,
        note=(
            f"`{expected}` never fired across {len(present)} candidate run(s) that recorded skills "
            "— the measured delta is ambient model variance, not the skill (SkillTester)."
        ),
    )


def resolve_verdict(net: NetEffect, invocation: InvocationCheck) -> str:
    """compare's verdict, downgraded to ``abstain`` when the invocation is a confirmed confound."""
    if invocation.signal_present and not invocation.observed:
        return "abstain"
    return net.verdict


def _run_arm(
    arm: ArmSpec,
    *,
    n: int,
    entity: str,
    dataset: str,
    fixture: str,
    env: dict[str, str],
    out_root: Path,
    runner: ArmRunner,
    scorer: ArmScorer,
) -> list[Path]:
    dirs: list[Path] = []
    for _ in range(n):
        run_dir = Path(runner(arm=arm, entity=entity, dataset=dataset, env=env, out_root=out_root))
        scorer(run_dir, fixture)  # the eval is the single scorer; compare only reads its output
        dirs.append(run_dir)
    return dirs


def run_ratify(
    *,
    candidate_skill: str | Path,
    entity: str,
    dataset: str,
    fixture: str,
    n: int,
    env: dict[str, str],
    out_root: str | Path,
    base_skills: Sequence[str | Path],
    runner: ArmRunner,
    scorer: ArmScorer,
    workdir: str | Path | None = None,
) -> RatifyOutcome:
    """Produce the paired runs, measure them through `compare`, and gate on the invocation check.

    Runs ``n`` trials of each arm over the same ``(dataset, entity, fixture)`` instance via the
    injected ``runner`` + ``scorer``, then nets the candidate's effect. The eval stays the single
    scorer (each run scored once); `compare` only reads the scores (ADR-0020 boundary).
    """
    candidate_skill = Path(candidate_skill)
    out_root = Path(out_root)
    expected = skill_name_of(candidate_skill)
    # The arms are copies of the skills, needed only while the trials run; what the trials write
    # goes to ``out_root``. A folder the caller names is the caller's to remove.
    staging = (
        tempfile.TemporaryDirectory(prefix="ariadne-ratify-", ignore_cleanup_errors=True)
        if workdir is None
        else contextlib.nullcontext(workdir)
    )
    common = {"n": n, "entity": entity, "dataset": dataset, "fixture": fixture, "env": env}
    with staging as folder:
        baseline_arm, candidate_arm = stage_arms(candidate_skill, base_skills, folder)
        staged_candidate = candidate_arm.plugin_path / "skills" / expected
        expected_digests = _digests(staged_candidate)
        baseline_dirs = _run_arm(
            baseline_arm, **common, out_root=out_root, runner=runner, scorer=scorer
        )
        candidate_dirs = _run_arm(
            candidate_arm, **common, out_root=out_root, runner=runner, scorer=scorer
        )

    candidate_runs = [load_run(d) for d in candidate_dirs]
    net = compare([load_run(d) for d in baseline_dirs], candidate_runs)
    invocation = check_invocation(candidate_runs, expected)
    return RatifyOutcome(
        net=net,
        invocation=invocation,
        baseline_runs=tuple(str(d) for d in baseline_dirs),
        candidate_runs=tuple(str(d) for d in candidate_dirs),
        verdict=resolve_verdict(net, invocation),
        expected_skill=expected,
        expected_digests=expected_digests,
    )


def _is_within(inner: Path, outer: Path) -> bool:
    """Is ``inner`` the folder ``outer`` or under it, whatever links or spelling led there?"""
    inner = inner.resolve()
    return outer.exists() and any(p.exists() and p.samefile(outer) for p in (inner, *inner.parents))


def freeze_target(candidate_skill: str | Path, skills_root: str | Path) -> Path:
    """The folder the freeze would replace, or ``ValueError`` if replacing it could lose a skill.

    Touches nothing, so a caller can ask before it pays for the runs. The answer is absolute, with
    links in ``skills_root`` followed: a relative root can mean another folder once the swap moves
    the folder the process stands in.
    """
    candidate_skill, skills_root = Path(candidate_skill).resolve(), Path(skills_root).resolve()
    dest = skills_root / skill_name_of(candidate_skill)
    old = next(iter(sorted(skills_root.glob(".ratify-*/old-*"))), None)
    if old is not None:
        raise ValueError(
            f"an earlier apply stopped halfway and the old skill is in {old}. If "
            f"{skills_root / old.name.removeprefix('old-')} is missing or wrong, move the old "
            f"skill there. Then delete {old.parent}"
        )
    left = next(iter(sorted(skills_root.glob(".ratify-*"))), None)
    if left is not None:
        raise ValueError(
            f"an earlier apply stopped and left {left}. It holds no installed skill: delete it, "
            f"then apply again"
        )
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        raise ValueError(f"{dest} is a link or a file, not a skill folder: move it away first")
    if _is_within(candidate_skill, dest):
        raise ValueError(f"{candidate_skill} is the installed skill {dest}, or is inside it")
    if _is_within(skills_root, candidate_skill):
        raise ValueError(f"{candidate_skill} contains the skills folder {skills_root}")
    return dest


def _digests(folder: Path) -> dict[Path, str]:
    """Each file under ``folder`` and the hash of what it holds; empty if the folder is gone."""
    found: dict[Path, str] = {}
    for path in folder.rglob("*"):
        if path.is_file():
            with path.open("rb") as fh:
                found[path.relative_to(folder)] = hashlib.file_digest(fh, "sha256").hexdigest()
    return found


def _remove_scratch(scratch: Path) -> None:
    """Delete our scratch folder, read-only folders in it included. Links are never followed."""
    for parent, folders, _ in os.walk(scratch):
        for folder in folders:
            path = Path(parent, folder)
            if not path.is_symlink():
                with contextlib.suppress(OSError):
                    path.chmod(0o700)
    shutil.rmtree(scratch, ignore_errors=True)


def apply_ratification(
    candidate_skill: str | Path,
    *,
    skills_root: str | Path = Path(".claude/skills"),
    expected_digests: dict[Path, str] | None = None,
    digests: dict[Path, str] | None = None,
) -> Path:
    """Freeze the candidate: copy it under ``skills_root/<name>``, replacing any same-named skill.

    The opt-in freeze of propose → ratify → freeze — performed only on a clean ratify with a
    confirmed (or unobserved) invocation (the gate is the caller's, ADR-0034).

    The copy is finished in a scratch folder beside the target, then swapped in by rename. The old
    skill is deleted last, once the new copy is seen in its place, so a copy or a swap that fails
    leaves the old one there.
    """
    if expected_digests is not None and digests is not None and expected_digests != digests:
        raise ValueError("conflicting expected digests")
    if digests is not None:
        expected_digests = digests
    candidate_skill = Path(candidate_skill).resolve()
    dest = freeze_target(candidate_skill, skills_root)
    if expected_digests is None:
        raise ValueError("No staged skill digests: refuse to install an unratified or edited copy")
    dest.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=".ratify-", dir=dest.parent))
    new, old = scratch / "new", scratch / f"old-{dest.name}"
    copied: dict[Path, str] = {}

    def in_place() -> bool:
        return bool(copied) and _digests(dest) == copied

    try:
        shutil.copytree(candidate_skill, new)
        copied = _digests(new)
        if copied != expected_digests:
            edited = sorted(
                p
                for p in copied.keys() & expected_digests.keys()
                if copied[p] != expected_digests[p]
            )
            added = sorted(copied.keys() - expected_digests.keys())
            removed = sorted(expected_digests.keys() - copied.keys())
            changed = [
                *(f"edited {p.as_posix()}" for p in edited),
                *(f"added {p.as_posix()}" for p in added),
                *(f"removed {p.as_posix()}" for p in removed),
            ]
            visible = changed[:5]
            remaining = len(changed) - len(visible)
            detail = ", ".join(visible)
            if remaining:
                detail += f", +{remaining} more"
            raise ValueError(f"Skill changed after ratify: {detail}")
        if dest.exists():
            dest.rename(old)
        new.rename(dest)
        if not in_place():
            raise OSError(f"the new copy is missing from {dest}")
    except BaseException:
        if old.exists() and not in_place():
            try:
                old.rename(dest)
            except OSError as exc:
                raise OSError(f"{dest} could not be put back; the old skill is in {old}") from exc
        _remove_scratch(scratch)
        raise
    _remove_scratch(scratch)
    return dest


def render_ratification_md(outcome: RatifyOutcome) -> str:
    """The human-facing ratification verdict: the gate decision over the net-effect detail."""
    head = [
        f"# Ratification — verdict: {outcome.verdict.upper()}",
        "",
        f"Candidate skill `{outcome.expected_skill}`. Invocation: {outcome.invocation.note}",
    ]
    if outcome.verdict == "abstain":
        head.append(
            "The net-effect below does not reject, but the invocation gate abstains — the skill "
            "did not fire, so the measured delta is not its effect (SkillTester)."
        )
    return "\n".join([*head, "", render_comparison_md(outcome.net)])
