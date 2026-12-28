"""Net-effect ratification comparator — measure a learned artifact's effect (ADR-0031).

`compare` consumes two sides of eval'd runs (baseline vs candidate, on the SAME instance) and
nets repairs against regressions — the measured ratify step (you cannot tell a good skill by
reading it). It reads eval.json; it never recomputes a score.
"""

from __future__ import annotations

import json

import pytest

from ariadne.learning.netcheck import (
    IncomparableRuns,
    compare,
    comparison_dict,
    render_comparison_md,
)
from ariadne.learning.runs import RunArtifacts


def _run(scores: dict, *, model: str = "claude-opus-4-8", profile: str = "default") -> RunArtifacts:
    return RunArtifacts(
        run_dir="runs/synthetic/halberd/R",
        provenance=[],
        eval_scores={"fixture": "halberd", **scores},
        manifest={"model": model, "profile": profile, "params": {"sql": True}},
        note="",
    )


_CLEAN = {
    "grounded": True,
    "recall": 1.0,
    "trajectory": 1.0,
    "supporting_fact_f1": 1.0,
    "citation_coverage": 1.0,
}


# --- the same-instance gate ---------------------------------------------------------


def test_compare_needs_both_sides() -> None:
    with pytest.raises(IncomparableRuns):
        compare([_run(_CLEAN)], [])


def test_compare_rejects_mixed_fixtures() -> None:
    base = _run(_CLEAN)
    cand = RunArtifacts(
        run_dir="r",
        provenance=[],
        eval_scores={"fixture": "wren-tie", **_CLEAN},
        manifest={},
        note="",
    )
    with pytest.raises(IncomparableRuns):
        compare([base], [cand])


# --- repair / regression / neutral verdicts -----------------------------------------


def test_regression_on_a_gated_dim_yields_reject() -> None:
    base = _run(_CLEAN)
    cand = _run({**_CLEAN, "grounded": False, "citation_coverage": 0.8})
    net = compare([base], [cand])
    assert net.regressions >= 1
    assert net.verdict == "reject"


def test_repair_yields_ratify() -> None:
    base = _run({**_CLEAN, "grounded": False, "citation_coverage": 0.8})
    cand = _run(_CLEAN)
    net = compare([base], [cand])
    assert net.repairs >= 1
    assert net.net > 0
    assert net.verdict == "ratify"


def test_identical_runs_are_neutral() -> None:
    net = compare([_run(_CLEAN)], [_run(_CLEAN)])
    assert net.repairs == 0 and net.regressions == 0
    assert net.net == 0
    assert net.verdict == "neutral"


def test_repairs_and_regressions_are_reported_separately() -> None:
    # candidate repairs recall but regresses citation_coverage (a gated dim): net 0, but the
    # gated regression forces reject — repair-rate alone would have hidden the break.
    base = _run({**_CLEAN, "recall": 0.5, "citation_coverage": 1.0})
    cand = _run({**_CLEAN, "recall": 1.0, "citation_coverage": 0.8})
    net = compare([base], [cand])
    assert net.repairs == 1
    assert net.regressions == 1
    assert net.net == 0
    assert net.verdict == "reject"  # hard-gated regression overrides a net-zero
    dims = {d.dimension: d.verdict for d in net.deltas}
    assert dims["recall"] == "repair"
    assert dims["citation_coverage"] == "regression"


# --- a hard limit rejects any drop, from any baseline ---------------------------------


def _trials(dim: str, values: list, **rest: object) -> list[RunArtifacts]:
    return [_run({**_CLEAN, **rest, dim: v}) for v in values]


def test_a_drop_from_an_imperfect_baseline_rejects() -> None:
    # One bad baseline trial must not hide a collapse of both hard limits behind a recall repair.
    base = [
        _run({**_CLEAN, "grounded": g, "citation_coverage": 0.95, "recall": 0.5})
        for g in (True, True, False)
    ]
    cand = [_run({**_CLEAN, "grounded": False, "citation_coverage": 0.1})] * 3
    net = compare(base, cand)
    dims = {d.dimension: d.verdict for d in net.deltas}
    assert dims["grounded"] == dims["citation_coverage"] == "regression"
    assert dims["recall"] == "repair"
    assert net.regressions == 2
    assert net.verdict == "reject"


@pytest.mark.parametrize(
    ("dim", "before", "after"),
    [
        ("grounded", [True, True, False], [True, False, False]),  # one trial of three
        ("citation_coverage", [0.9, 0.9, 0.9], [0.9, 0.9, 0.89]),  # inside any noise band
    ],
)
def test_a_small_drop_in_a_hard_limit_still_rejects(dim: str, before: list, after: list) -> None:
    net = compare(_trials(dim, before, recall=0.5), _trials(dim, after))
    assert net.repairs == 1  # recall, which would otherwise carry the verdict
    assert net.verdict == "reject"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ([0.1, 0.2, 0.3], [0.3, 0.2, 0.1]),
        ([0.2] * 3, [0.2] * 2),
        ([0.4] * 3, [0.4] * 5),
        ([0.0, 1 / 4, 1.0], [1 / 4, 1 / 3, 2 / 3]),
        ([1 / 4, 1 / 3, 2 / 3], [0.0, 1 / 4, 1.0]),
    ],
)
def test_equal_means_are_not_a_drop_by_rounding(before: list, after: list) -> None:
    net = compare(_trials("citation_coverage", before), _trials("citation_coverage", after))
    assert net.verdict == "neutral"


def test_a_rise_in_a_hard_limit_does_not_reject() -> None:
    net = compare(
        _trials("citation_coverage", [0.8] * 3, recall=0.5), _trials("citation_coverage", [0.9] * 3)
    )
    assert net.verdict == "ratify"


def test_a_drop_below_ideal_in_a_soft_dimension_is_a_decline() -> None:
    net = compare(_trials("trajectory", [0.9] * 3, recall=0.5), _trials("trajectory", [0.8] * 3))
    assert {d.dimension: d.verdict for d in net.deltas}["trajectory"] == "decline"
    assert net.verdict == "ratify"


def test_means_that_are_equal_as_fractions_are_equal() -> None:
    # Coverage is a count over a count, so every mean of a few trials has one exact value.
    from fractions import Fraction
    from itertools import combinations_with_replacement, product

    ratios = sorted({Fraction(n, d) for d in range(1, 6) for n in range(d + 1)})
    by_sum: dict[Fraction, list[tuple[Fraction, ...]]] = {}
    for trio in combinations_with_replacement(ratios, 3):
        by_sum.setdefault(sum(trio, Fraction(0)), []).append(trio)
    for same in by_sum.values():
        for a, b in product(same[:4], repeat=2):
            net = compare(
                _trials("citation_coverage", [float(x) for x in a]),
                _trials("citation_coverage", [float(x) for x in b]),
            )
            assert net.verdict == "neutral", (a, b)


@pytest.mark.parametrize("dim", ["grounded", "citation_coverage"])
@pytest.mark.parametrize("lost", [None, float("nan")])
@pytest.mark.parametrize("missing", [1, 3])
def test_a_hard_limit_the_candidate_lost_rejects(dim: str, lost: object, missing: int) -> None:
    kept = _trials(dim, [1.0] * (3 - missing))
    net = compare(_trials(dim, [1.0] * 3, recall=0.5), kept + _trials(dim, [lost] * missing))
    assert net.repairs == 1  # recall, which would otherwise carry the verdict
    assert {d.dimension: d.verdict for d in net.deltas}[dim] == "regression"
    assert net.verdict == "reject"
    assert any(dim in c and f"{missing} of 3" in c for c in net.caveats)
    assert dim in render_comparison_md(net)
    json.dumps(comparison_dict(net), allow_nan=False)


def test_a_hard_limit_the_baseline_never_had_is_caveated_not_rejected() -> None:
    net = compare(
        _trials("citation_coverage", [None] * 3, recall=0.5),
        _trials("citation_coverage", [1.0] * 3),
    )
    assert net.verdict == "ratify"
    assert any("citation_coverage" in c for c in net.caveats)


# --- means over multiple trials -----------------------------------------------------


def test_means_are_taken_over_multiple_runs_per_side() -> None:
    base = [_run({**_CLEAN, "recall": 0.4}), _run({**_CLEAN, "recall": 0.6})]  # mean 0.5
    cand = [_run(_CLEAN), _run(_CLEAN)]  # mean 1.0
    net = compare(base, cand)
    recall = next(d for d in net.deltas if d.dimension == "recall")
    assert recall.baseline == 0.5
    assert recall.candidate == 1.0
    assert recall.verdict == "repair"
    assert net.n_baseline == 2 and net.n_candidate == 2


# --- caveats: stochasticity + harness disclosure ------------------------------------


def test_small_sample_caveat() -> None:
    net = compare([_run(_CLEAN)], [_run(_CLEAN)])
    assert any("stochastic" in c.lower() or "sample" in c.lower() for c in net.caveats)


def test_harness_mismatch_is_caveated() -> None:
    base = _run(_CLEAN, model="claude-opus-4-8")
    cand = _run(_CLEAN, model="claude-sonnet-4-6")
    net = compare([base], [cand])
    assert any("harness" in c.lower() or "model" in c.lower() for c in net.caveats)


# --- rendering ----------------------------------------------------------------------


def test_render_md_and_dict_carry_the_verdict() -> None:
    base = _run({**_CLEAN, "grounded": False, "citation_coverage": 0.8})
    net = compare([base], [_run(_CLEAN)])
    md = render_comparison_md(net)
    assert md.startswith("# ")
    assert "ratify" in md.lower()
    assert "repair" in md.lower()
    d = comparison_dict(net)
    assert d["verdict"] == "ratify"
    assert d["net"] == net.net
    assert isinstance(d["deltas"], list) and d["deltas"][0]["dimension"]


def test_compare_refuses_a_run_without_eval() -> None:
    base = RunArtifacts(run_dir="r", provenance=[], eval_scores={}, manifest={}, note="")
    with pytest.raises(IncomparableRuns):
        compare([base], [_run(_CLEAN)])
