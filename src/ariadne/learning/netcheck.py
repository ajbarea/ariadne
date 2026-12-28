"""Net-effect ratification comparator — measure a learned artifact's effect (ADR-0031).

The measured ratify step of propose -> ratify -> freeze: you cannot tell a good skill from
its prose (negative transfer hits ~25% of skills), so `compare` nets a candidate's **repairs**
against its **regressions** versus a baseline, on the SAME eval instance. It only reads the
existing `eval.json`; it never recomputes a score (the eval stays the single scorer, ADR-0020).

# research(2026-06): SkillGen verifier-gate on net gain (arXiv 2605.10999); you cannot identify
# bad skills by reading them, negative transfer ~25% (SkillLens/SkillOpt arXiv 2605.23904);
# net-effect = repairs - regressions, not repair-rate (arXiv 2511.11012); paired same-instance
# comparison reduces variance in stochastic agentic eval (arXiv 2512.06710); disclose the harness
# (arXiv 2605.23950). ADR-0031.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from ariadne.learning.runs import fmt_score

if TYPE_CHECKING:
    from ariadne.learning.runs import RunArtifacts

# Gold-anchored dimensions whose ideal (1.0) is known; grounded is taken as 1.0/0.0.
_GOLD = ("grounded", "recall", "trajectory", "supporting_fact_f1", "citation_coverage")
# Hard-gated dimensions: any drop here, or a score the candidate lost, is a regression and
# rejects, whatever the net count says.
_GATED = ("grounded", "citation_coverage")
_MIN_TRIALS = 3  # below this per side, the verdict is directional only (stochastic eval)


class IncomparableRuns(Exception):
    """The two sides cannot be compared — empty, unscored, or different instances."""


@dataclass(frozen=True)
class DimDelta:
    """One dimension's baseline->candidate move and its classification."""

    dimension: str
    baseline: float
    candidate: float | None  # None: a hard-gated score no candidate run carries
    delta: float | None
    verdict: str  # "repair" | "regression" | "improvement" | "decline" | "neutral"


@dataclass(frozen=True)
class NetEffect:
    """The measured net effect — the ratification evidence a human acts on."""

    deltas: tuple[DimDelta, ...]
    repairs: int
    regressions: int
    net: int
    verdict: str  # "ratify" | "reject" | "neutral"
    caveats: list[str]
    n_baseline: int
    n_candidate: int


def _fixture(run: RunArtifacts) -> str:
    return run.eval_scores.get("fixture", "")


def _harness(run: RunArtifacts) -> tuple[Any, Any, str]:
    m = run.manifest or {}
    return (m.get("model"), m.get("profile"), json.dumps(m.get("params"), sort_keys=True))


def _scores(runs: list[RunArtifacts], dim: str) -> list[Fraction]:
    """The score of each run that carries ``dim``, as the exact ratio it was (grounded as 1/0).

    Every measure is a ratio of small counts that ``eval.json`` stores as a float.
    ``limit_denominator`` recovers that ratio (Python docs, ``fractions``), so equal means compare
    equal and rounding never reads as a drop. It is not a tolerance: two different ratios of counts
    under a thousand stay different.
    """
    out: list[Fraction] = []
    for r in runs:
        v = r.eval_scores.get(dim)
        if isinstance(v, (bool, int, float)) and math.isfinite(v):
            out.append(Fraction(v).limit_denominator())
    return out


def _mean(scores: list[Fraction]) -> Fraction:
    return sum(scores, Fraction(0)) / len(scores)


def _classify(baseline: Fraction, candidate: Fraction, *, gated: bool, ideal: int = 1) -> str:
    if baseline < ideal <= candidate:
        return "repair"
    if candidate < baseline and (gated or baseline >= ideal):
        return "regression"
    if candidate > baseline:
        return "improvement"
    if candidate < baseline:
        return "decline"
    return "neutral"


def _caveats(baselines: list[RunArtifacts], candidates: list[RunArtifacts]) -> list[str]:
    out: list[str] = []
    if len(baselines) < _MIN_TRIALS or len(candidates) < _MIN_TRIALS:
        out.append(
            f"small sample (< {_MIN_TRIALS} runs per side): agentic eval is stochastic — treat "
            "the verdict as directional; paired same-instance trials tighten it."
        )
    if len({_harness(r) for r in [*baselines, *candidates]}) > 1:
        out.append(
            "the harness differs across the runs (model / profile / params) — the measured "
            "effect is confounded with the harness change; hold the harness constant."
        )
    return out


def compare(baselines: list[RunArtifacts], candidates: list[RunArtifacts]) -> NetEffect:
    """Net a candidate's repairs against its regressions vs a baseline, on the same instance.

    Raises :class:`IncomparableRuns` if a side is empty, a run is unscored, or the runs span
    more than one eval fixture (paired same-instance comparison is what makes the delta a signal).
    """
    if not baselines or not candidates:
        raise IncomparableRuns("need at least one baseline and one candidate run")
    for r in [*baselines, *candidates]:
        if not r.eval_scores:
            raise IncomparableRuns(f"run {r.run_dir} has no eval.json — score it first")
    fixtures = {_fixture(r) for r in [*baselines, *candidates]}
    if len(fixtures) > 1:
        raise IncomparableRuns(
            f"runs span multiple fixtures {sorted(fixtures)} — compare on the same instance"
        )

    deltas: list[DimDelta] = []
    caveats = _caveats(baselines, candidates)
    for dim in _GOLD:
        gated = dim in _GATED
        base, cand = _scores(baselines, dim), _scores(candidates, dim)
        if gated and not base:
            caveats.append(
                f"`{dim}` is not scored on the baseline: this hard limit was not checked."
            )
        if not base:
            continue
        before = _mean(base)
        after = _mean(cand) if cand else None
        lost = len(candidates) - len(cand)
        if gated and lost:
            verdict = "regression"
            caveats.append(
                f"`{dim}` is not scored in {lost} of {len(candidates)} candidate run(s), and the "
                "baseline has it: a hard limit that cannot be checked counts as lost."
            )
        elif after is None:
            continue
        else:
            verdict = _classify(before, after, gated=gated)
        deltas.append(
            DimDelta(
                dim,
                float(before),
                None if after is None else float(after),
                None if after is None else float(after - before),
                verdict,
            )
        )

    repairs = sum(d.verdict == "repair" for d in deltas)
    regressions = sum(d.verdict == "regression" for d in deltas)
    net = repairs - regressions
    hard_regression = any(d.verdict == "regression" and d.dimension in _GATED for d in deltas)
    verdict = "reject" if (hard_regression or net < 0) else ("ratify" if net > 0 else "neutral")
    return NetEffect(
        deltas=tuple(deltas),
        repairs=repairs,
        regressions=regressions,
        net=net,
        verdict=verdict,
        caveats=caveats,
        n_baseline=len(baselines),
        n_candidate=len(candidates),
    )


def render_comparison_md(net: NetEffect) -> str:
    lines = [
        f"# Net-effect comparison — verdict: {net.verdict.upper()}",
        "",
        f"{net.n_baseline} baseline vs {net.n_candidate} candidate run(s) on the same instance. "
        f"Repairs {net.repairs}, regressions {net.regressions}, net {net.net:+d}.",
        "",
        "## Per-dimension",
        "",
    ]
    lines.extend(
        f"- **{d.dimension}**: {fmt_score(d.baseline)} -> "
        + (
            "not scored"
            if d.candidate is None or d.delta is None
            else f"{fmt_score(d.candidate)} ({d.delta:+.3f})"
        )
        + f" · {d.verdict}"
        for d in net.deltas
    )
    if net.caveats:
        lines += ["", "## Caveats", "", *[f"- {c}" for c in net.caveats]]
    return "\n".join(lines) + "\n"


def comparison_dict(net: NetEffect) -> dict[str, Any]:
    return {
        "verdict": net.verdict,
        "repairs": net.repairs,
        "regressions": net.regressions,
        "net": net.net,
        "n_baseline": net.n_baseline,
        "n_candidate": net.n_candidate,
        "deltas": [asdict(d) for d in net.deltas],
        "caveats": net.caveats,
    }
