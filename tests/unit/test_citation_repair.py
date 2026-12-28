from __future__ import annotations

from pathlib import Path

import pytest

from ariadne.provenance.citations import find_uncited_claims, is_revision_of
from ariadne.provenance.ledger import ProvenanceLedger
from ariadne.provenance.repair import (
    build_repair_prompt,
    repair_citations,
    repair_citations_loop,
)


def _ledger() -> ProvenanceLedger:
    led = ProvenanceLedger()
    led.record(
        "mcp__neo4j__read_neo4j_cypher",
        {"query": "MATCH (h:Person {alias:'H1'}) RETURN h"},
        "Halberd leads Signals-Cell",
    )
    led.record(
        "mcp__postgres__execute_sql",
        {"sql": "SELECT cover_employer FROM personnel WHERE alias='H1'"},
        "cover_employer=Meridian Freight Ltd",
    )
    return led


def test_build_repair_prompt_includes_note_ledger_and_flagged_claims() -> None:
    led = _ledger()
    note = "## Summary\nHalberd leads Signals-Cell [cite:g1].\n\n## ACH\nH1 is favored.\n"
    uncited = ["H1 is favored."]
    prompt = build_repair_prompt(note, led.entries, uncited)

    # The draft is included verbatim so the model sees where g1 was already cited.
    assert "Halberd leads Signals-Cell [cite:g1]" in prompt
    # Every ledger id and a slice of its evidence is available to ground a cite.
    assert "g1" in prompt
    assert "g2" in prompt
    assert "Halberd leads Signals-Cell" in prompt  # g1 excerpt
    assert "Meridian Freight Ltd" in prompt  # g2 excerpt
    # The flagged claim is called out for repair.
    assert "H1 is favored." in prompt
    # The cite format is shown so the model attaches the existing-id form.
    assert "[cite:g" in prompt


async def test_repair_citations_builds_prompt_and_returns_llm_revision() -> None:
    led = _ledger()
    note = "## ACH\nH1 is favored.\n"
    seen: dict[str, str] = {}

    async def fake_llm(prompt: str) -> str:
        seen["prompt"] = prompt
        return "## ACH\nH1 is favored [cite:g1].\n"

    out = await repair_citations(note, led, ["H1 is favored."], call_llm=fake_llm)

    assert "H1 is favored." in seen["prompt"]  # prompt was built from the inputs
    assert out == "## ACH\nH1 is favored [cite:g1].\n"  # returns the model's revision


async def test_repair_loop_grounds_uncited_claims_within_bound() -> None:
    led = _ledger()
    note = "## Summary\nHalberd leads Signals-Cell [cite:g1].\n\n## ACH\nH1 is favored.\n"

    async def fixing_llm(prompt: str) -> str:
        return note.replace("H1 is favored.", "H1 is favored [cite:g1].")

    outcome = await repair_citations_loop(note, led, call_llm=fixing_llm)

    assert outcome.report.ok is True
    assert outcome.report.uncited == []
    assert "H1 is favored [cite:g1]." in outcome.note


async def test_repair_loop_is_bounded_when_the_model_cannot_fix() -> None:
    led = _ledger()
    note = "## ACH\nH1 is favored.\n"
    calls = {"n": 0}

    async def stubborn_llm(prompt: str) -> str:
        calls["n"] += 1
        return note  # never grounds the claim

    outcome = await repair_citations_loop(note, led, call_llm=stubborn_llm, max_passes=2)

    assert outcome.report.ok is False
    assert outcome.report.uncited  # still flagged, no infinite loop
    assert calls["n"] == 2  # bounded to exactly max_passes attempts


async def test_repair_loop_threads_the_entailment_verifier_and_skips_unsupported() -> None:
    # Repair targets recall (uncited), not precision (unsupported). With a fully-cited
    # note and a reject-all verifier, the loop must surface the entailment failure in
    # the final report yet NOT call the model (nothing uncited to repair).
    led = _ledger()
    note = "## Summary\nHalberd leads Signals-Cell [cite:g1].\n"
    calls = {"n": 0}

    class RejectAll:
        def entails(self, claim: str, evidence: str) -> bool:
            return False

    async def llm(prompt: str) -> str:
        calls["n"] += 1
        return note

    outcome = await repair_citations_loop(note, led, call_llm=llm, verifier=RejectAll())

    assert outcome.report.unsupported  # verifier was applied in the final validation
    assert calls["n"] == 0  # nothing uncited -> no repair pass fired


# ── Coverage gain: the repair loop reports a measured number, not an exit code (ADR-0023) ──


async def test_repair_loop_reports_coverage_before_and_after() -> None:
    # The loop surfaces the raw G-Cite coverage (the unrepaired baseline) and the
    # post-repair coverage, so the gain is a measured Δ — not just exit 0 vs 1.
    led = _ledger()
    note = "## Summary\nHalberd leads Signals-Cell [cite:g1].\n\n## ACH\nH1 is favored.\n"

    async def fixing_llm(prompt: str) -> str:
        return note.replace("H1 is favored.", "H1 is favored [cite:g1].")

    outcome = await repair_citations_loop(note, led, call_llm=fixing_llm)

    assert outcome.report.ok is True
    assert "H1 is favored [cite:g1]." in outcome.note
    # before: 1 of 2 claims cited (the ACH verdict was bare); after: 2 of 2.
    assert outcome.coverage_before.fraction == 0.5
    assert outcome.coverage_after.fraction == 1.0
    assert outcome.passes_run == 1


async def test_repair_loop_reports_no_gain_when_the_model_cannot_fix() -> None:
    # A bounded failure: coverage_before == coverage_after (no Δ), passes_run hits
    # the bound, and the gate still fails — repair did not paper over the gap.
    led = _ledger()
    note = "## ACH\nH1 is favored.\n"

    async def stubborn_llm(prompt: str) -> str:
        return note  # never grounds the claim

    outcome = await repair_citations_loop(note, led, call_llm=stubborn_llm, max_passes=2)

    assert outcome.report.ok is False
    assert outcome.coverage_before.fraction == 0.0
    assert outcome.coverage_after.fraction == 0.0
    assert outcome.passes_run == 2


# ── A repair that answers with nothing must not cost the paid draft (#109) ──


@pytest.mark.parametrize("answer", ["", " \n", "# Workup\n\n## ACH\n"])
async def test_repair_loop_keeps_the_draft_when_the_answer_is_empty(answer: str) -> None:
    note = "## Summary\nHalberd leads Signals-Cell [cite:g1].\n\n## ACH\nH1 is favored.\n"
    calls = {"n": 0}

    async def silent_llm(prompt: str) -> str:
        calls["n"] += 1
        return answer

    outcome = await repair_citations_loop(note, _ledger(), call_llm=silent_llm, max_passes=2)

    assert outcome.note == note
    assert outcome.report.ok is False
    assert outcome.report.uncited == ["H1 is favored."]
    assert outcome.coverage_after == outcome.coverage_before
    assert calls["n"] == outcome.passes_run == 2


async def test_repair_loop_tries_again_after_an_empty_answer() -> None:
    note = "## ACH\nH1 is favored.\n"
    answers = iter(["", "## ACH\nH1 is favored [cite:g1].\n"])

    async def llm(prompt: str) -> str:
        return next(answers)

    outcome = await repair_citations_loop(note, _ledger(), call_llm=llm)

    assert outcome.report.ok is True
    assert "[cite:g1]" in outcome.note


async def test_repair_loop_fails_an_empty_draft_without_a_call() -> None:
    async def llm(prompt: str) -> str:
        raise AssertionError("nothing to repair")

    outcome = await repair_citations_loop("", _ledger(), call_llm=llm)

    assert outcome.report.ok is False
    assert outcome.report.empty is True


# ── A repair is used only while it is still the same note (#109) ──

_NOTE = """# Workup: Halberd

## Summary
Halberd leads Signals-Cell [cite:g1]. He uses a cover employer [cite:g2]. H1 is favored.

## Findings
The main ties are:
- Halberd works from Compound-Alpha.
- **Cover:** Meridian Freight Ltd [cite:g2].

| Tie | Source |
| --- | --- |
| Meridian | [cite:g2] |

## Gaps & caveats
The stores hold no dates.
"""
_FLAGGED = ["H1 is favored.", "Halberd works from Compound-Alpha."]
_FIXED = _NOTE.replace("H1 is favored.", "H1 is favored [cite:g1].").replace(
    "Compound-Alpha.", "Compound-Alpha [cite:g1]."
)


def test_the_sample_note_has_the_two_flagged_claims() -> None:
    assert find_uncited_claims(_NOTE) == _FLAGGED
    assert find_uncited_claims(_FIXED) == []


@pytest.mark.parametrize(
    "revised",
    [
        _NOTE,
        _FIXED,
        _FIXED.replace("favored [cite:g1].", "favored. [cite:g1]"),
        _FIXED.replace("[cite:g2]. H1", "[cite:g1][cite:g2]. H1"),  # another cite on a kept claim
        _FIXED.replace("H1 is favored [cite:g1]", "H1 is likely [cite:g1]"),  # softened
        _NOTE.replace(" H1 is favored.", "").replace("- Halberd works from Compound-Alpha.\n", ""),
        _FIXED.replace("\n\n", "\n").replace("\n- ", "\n* ").replace("**", ""),  # layout only
    ],
    ids=["same", "cited", "cite-after", "more-cites", "softened", "deleted", "layout"],
)
def test_a_revision_may_change_citations_and_flagged_claims(revised: str) -> None:
    assert is_revision_of(_NOTE, revised) is True


@pytest.mark.parametrize(
    "revised",
    [
        "",
        "[cite:g1]",
        "# Workup: Halberd",
        "Here is the corrected note:",
        "The evidence is insufficient to correct this note.",
        "Here is the corrected note:\n\n" + _FIXED,
        "```markdown\n" + _FIXED + "```\n",
        _FIXED[: _FIXED.index("## Gaps")],  # cut off
        _FIXED.replace("Halberd leads Signals-Cell [cite:g1]. ", ""),  # a cited claim is gone
        _FIXED.replace("Freight Ltd [cite:g2].", "Freight Ltd."),
        _FIXED.replace("Halberd leads Signals-Cell", "Halberd left Signals-Cell"),
        _FIXED.replace("| Meridian | [cite:g2] |\n", ""),
        _FIXED.replace("The stores hold no dates.\n", ""),
        _FIXED.replace("## Findings", "## Provenance"),
        _FIXED + "\nWren is involved [cite:g1].\n",
        _FIXED.replace("- Halberd works from Compound-Alpha [cite:g1].", "```\nHalberd\n```"),
        _FIXED.replace("- Halberd works from Compound-Alpha [cite:g1].", "| Halberd | Alpha |"),
        _FIXED.replace("- Halberd works from Compound-Alpha [cite:g1].", "## Provenance"),
    ],
)
async def test_an_answer_that_is_not_the_note_never_replaces_it(revised: str) -> None:
    assert is_revision_of(_NOTE, revised) is False

    async def llm(prompt: str) -> str:
        return revised

    outcome = await repair_citations_loop(_NOTE, _ledger(), call_llm=llm)
    assert outcome.note == _NOTE
    assert outcome.report.uncited == _FLAGGED
    assert outcome.report.ok is False


@pytest.mark.parametrize(
    "answer", ["[cite:g1]", "Here is the corrected note:", "The graph alone cannot say.", "Gone:"]
)
def test_a_draft_whose_every_claim_was_flagged_still_needs_a_claim(answer: str) -> None:
    assert is_revision_of("H1 is favored.", answer) is False
    assert is_revision_of("H1 is favored.", "H1 is favored [cite:g1].") is True


def test_every_note_is_a_revision_of_itself() -> None:
    skill = Path(".claude/skills/entity-workup/note-template.md").read_text(encoding="utf-8")
    code = "```sql\nSELECT 1;\n```\n1. One [cite:g1]. Two. 3 -4 five [cite:g1], i.e. six. Seven.\n"
    twice = "Wren met Ina. Allen left [cite:g1].\nWren met Ina.\n"  # cited here, uncited there
    for note in (skill, code, skill + code, _NOTE, twice):
        assert is_revision_of(note, note) is True


async def test_repair_loop_survives_any_error_of_the_call() -> None:
    async def llm(prompt: str) -> str:
        raise Exception("Control request timeout: initialize")

    outcome = await repair_citations_loop(_NOTE, _ledger(), call_llm=llm)
    assert outcome.note == _NOTE
    assert outcome.passes_run == 2
    assert len(outcome.unused) == 2
    assert "Control request timeout" in outcome.unused[0]


async def test_repair_loop_says_when_an_answer_was_not_the_note() -> None:
    answers = iter(["Sorry, I cannot.", _FIXED])

    async def llm(prompt: str) -> str:
        return next(answers)

    outcome = await repair_citations_loop(_NOTE, _ledger(), call_llm=llm)
    assert outcome.note == _FIXED
    assert outcome.report.ok is True
    assert outcome.unused == ("the answer was not the same note",)


def test_a_cited_claim_between_two_flagged_ones_must_stay() -> None:
    draft = "Wren met Ina.\nAllen left [cite:g1].\nIna runs the desk.\n"
    gone = "Wren met Ina [cite:g1].\nIna runs the desk [cite:g1].\n"
    assert is_revision_of(draft, gone) is False
    assert is_revision_of(draft, gone.replace("\n", "\nAllen left [cite:g1].\n", 1)) is True


@pytest.mark.parametrize(
    "flagged",
    [
        "**X is the hub.**",
        "*X is the hub.*",
        "Decisive finding under test: *X is the hub.*",
    ],
)
def test_a_flagged_line_ending_in_emphasis_may_be_deleted(flagged: str) -> None:
    draft = f"## Findings\n{flagged}\nY is cited [cite:g1].\n"
    deleted = "## Findings\nY is cited [cite:g1].\n"
    assert is_revision_of(draft, deleted) is True


def test_a_repeated_cited_line_cannot_be_dropped() -> None:
    draft = "Allen left [cite:g1].\nWren met Ina.\nAllen left [cite:g1].\n"
    assert is_revision_of(draft, "Allen left [cite:g1].\n") is False


# ── Inline code is not a code fence (CommonMark 0.31.2, 4.5 "Fenced code blocks") ──


@pytest.mark.parametrize(
    "claim",
    [
        "- `MEMBER_OF` links Halberd to Signals-Cell.",
        "`MEMBER_OF` links Halberd to Signals-Cell.",
        "1. ``MEMBER_OF`` links Halberd to Signals-Cell.",
        "```MEMBER_OF``` links Halberd to Signals-Cell.",
        "- #1 on the list is Halberd.",
        "- |x| is the size of the cell.",
    ],
)
@pytest.mark.parametrize("rest", ["", "\n\n## Findings\nHe leads it [cite:g1].\n"])
def test_a_flagged_claim_may_start_with_code_or_a_mark(claim: str, rest: str) -> None:
    draft = f"## Summary\nHe is active [cite:g1].\n{claim}{rest}"
    fixed = draft.replace(claim, claim[:-1] + " [cite:g1].")
    assert len(find_uncited_claims(draft)) == 1
    assert find_uncited_claims(fixed) == []
    assert is_revision_of(draft, fixed) is True
    assert is_revision_of(draft, draft.replace(claim, "## " + claim)) is False


@pytest.mark.parametrize(
    ("note", "uncited"),
    [
        ("```sql\nSELECT 1\n```\nHalberd left.", ["Halberd left."]),
        ("```x``` is a tie.\nHalberd left.", ["```x``` is a tie.", "Halberd left."]),
        ("````\n```\nSELECT 1\n````\nHalberd left.", ["Halberd left."]),
        ("```\n```sql\nSELECT 1\n```\nHalberd left.", ["Halberd left."]),
        ("1. The query:\n    ```\n    SELECT 1\n    ```\nHalberd left.", ["Halberd left."]),
    ],
    ids=["fence", "inline", "longer-fence", "info-string-does-not-close", "in-a-list"],
)
def test_a_code_fence_follows_commonmark(note: str, uncited: list[str]) -> None:
    assert find_uncited_claims(note) == uncited


@pytest.mark.parametrize(
    ("draft", "bad"),
    [
        (
            "- Halberd is cleared [cite:g1]\n- Bob runs it",
            "- Halberd is cleared of nothing and guilty [cite:g1]\n- Bob runs it [cite:g1]",
        ),
        (
            "- Count is 5 [cite:g1]\n- Bob runs it",
            "- Count is 50 [cite:g1]\n- Bob runs it [cite:g1]",
        ),
        (
            "## Findings\n- Bob runs it",
            "## Findings are all fabricated\n- Bob runs it [cite:g1]",
        ),
        (
            "| A | B |\n| --- | --- |\n| 1 | 2 |\n- Bob runs it",
            "| A | B |\n| --- | --- |\n| 1 | 2 | extra |\n- Bob runs it [cite:g1]",
        ),
        (
            "The main ties are:\n- Bob runs it",
            "The main ties are: all fabricated\n- Bob runs it [cite:g1]",
        ),
        (
            "Halberd leads the cell [cite:g1].\n- Bob runs it",
            "Halberd leads the cell. And he lied [cite:g1].\n- Bob runs it [cite:g1]",
        ),
    ],
    ids=["guilty", "5-to-50", "heading", "table-cell", "colon-lead-in", "after-cell-period"],
)
def test_a_repair_cannot_alter_the_end_of_the_line_before_a_flagged_line(
    draft: str, bad: str
) -> None:
    assert is_revision_of(draft, bad) is False


@pytest.mark.parametrize(
    "draft",
    [
        "- Bob runs it\n- Halberd is cleared [cite:g1]",
        "- Halberd is cleared [cite:g1]\n- Bob runs it",
        "- Halberd is cleared [cite:g1]\n## Findings\n- Bob runs it",
        "Wren stayed [cite:g1].\n| Tie | Source |\n| --- | --- |\n| Wren | [cite:g1] |\n- Bob runs it",
        "- Halberd is cleared [cite:g1]\n- Bob runs it\n- Wren stays [cite:g1]",
    ],
    ids=["first-line", "last-line", "after-heading", "after-table", "after-list"],
)
@pytest.mark.parametrize(
    "replacement",
    [
        "- Bob runs it [cite:g1]",
        "- Bob likely runs it [cite:g1]",
        "",
        "- Bob runs it [cite:g1].\n- He reports to HQ [cite:g1].",
    ],
    ids=["cited", "softened", "deleted", "split-in-two"],
)
def test_good_repairs_at_line_boundaries_still_pass(draft: str, replacement: str) -> None:
    lines = [replacement if line == "- Bob runs it" else line for line in draft.splitlines()]
    revised = "\n".join(line for line in lines if line)
    assert is_revision_of(draft, revised) is True


@pytest.mark.parametrize(
    ("draft", "bad"),
    [
        (
            "- Halberd moved $5 [cite:g1]. Bob runs it.",
            "- Halberd moved $5.7 million [cite:g1]. Bob runs it [cite:g2].",
        ),
        (
            "- Halberd moved $5 [cite:g1]. Bob runs it.",
            "- Halberd moved $5.7 million [cite:g1].",
        ),
        (
            "- Bob runs it. 5 accounts cannot be verified.",
            "- Bob runs it [cite:g1]. 15 accounts cannot be verified.",
        ),
        (
            "- Bob runs it. Halberd's role cannot be verified.",
            "- Bob denies that Halberd's role cannot be verified [cite:g1].",
        ),
        (
            "- Bob runs it. His ties are:",
            "- Bob runs it [cite:g1]. Not his ties are:",
        ),
        (
            "- Halberd moved $5 [cite:g1]. Bob runs it.",
            "- Halberd moved $5 [cite:g1] and Bob runs it [cite:g2].",
        ),
    ],
    ids=[
        "5-to-5.7m",
        "5-to-5.7m-deleted",
        "5-to-15",
        "prefix-neg",
        "prefix-lead-in",
        "merged-with-flagged",
    ],
)
def test_a_repair_cannot_alter_an_unflagged_sentence_beside_a_flagged_one(
    draft: str, bad: str
) -> None:
    assert is_revision_of(draft, bad) is False


@pytest.mark.parametrize(
    ("draft", "marker"),
    [
        (
            "- Halberd is cleared [cite:g1].\n- Bob runs it. 5 accounts cannot be verified.",
            "before",
        ),
        ("- Halberd moved $5 [cite:g1]. Bob runs it.", "after"),
        ("- Halberd moved $5 [cite:g1]. Bob runs it. 5 accounts cannot be verified.", "between"),
    ],
    ids=["before", "after", "between"],
)
@pytest.mark.parametrize(
    "replacement",
    [
        "Bob runs it [cite:g2].",
        "It is likely that Bob runs it [cite:g2].",
        "",
        "Bob runs it [cite:g2]. Also Wren helps [cite:g2].",
    ],
    ids=["cite", "soften", "delete", "split"],
)
def test_good_repairs_beside_unflagged_sentences_on_one_line_pass(
    draft: str, marker: str, replacement: str
) -> None:
    if replacement:
        revised = draft.replace("Bob runs it.", replacement)
    else:
        revised = draft.replace(" Bob runs it.", "").replace("Bob runs it. ", "")
    assert is_revision_of(draft, revised) is True


def test_fixed_seed_random_repairs_accept_good_and_refuse_bad() -> None:
    import copy
    import random
    from dataclasses import dataclass

    @dataclass
    class _Seg:
        t: str
        e: str
        f: bool
        c: str

    @dataclass
    class _Line:
        k: str
        m: str
        segs: list[_Seg | None]

    rng = random.Random(116)  # noqa: S311 — deterministic test seed, not crypto
    subjects = ["Halberd", "Bob", "Wren", "Dr. Voss", "**Mira**"]
    verbs = ["runs", "paid", "leads", "wired $5 to"]
    objects = ["the cell", "Orion", "12.5", "U.S. firms", "the front, i.e. a shell"]
    marks = ["- ", "* ", "1. ", ""]

    def make_sent() -> str:
        return f"{rng.choice(subjects)} {rng.choice(verbs)} {rng.choice(objects)}"

    def render_note(lines: list[_Line]) -> str:
        out = []
        for line in lines:
            parts = []
            for seg in line.segs:
                if seg is None:
                    continue
                cite = f" {seg.c}" if seg.c else ""
                parts.append(f"{seg.t}{cite}{seg.e}")
            if parts:
                out.append(line.m + " ".join(parts))
        return "\n".join(out)

    checked = 0
    while checked < 80:
        lines: list[_Line] = []
        for _ in range(rng.randint(2, 4)):
            kind = rng.random()
            if kind < 0.15:
                lines.append(_Line("h", "", [_Seg("## Findings", "", False, "")]))
            elif kind < 0.45:
                lines.append(
                    _Line("p", rng.choice(marks), [_Seg(make_sent(), ".", False, "[cite:g1]")])
                )
            elif kind < 0.70:
                lines.append(_Line("p", rng.choice(marks), [_Seg(make_sent(), ".", True, "")]))
            else:
                lines.append(
                    _Line(
                        "p",
                        rng.choice(marks),
                        [
                            _Seg(make_sent(), ".", False, "[cite:g1]"),
                            _Seg(make_sent(), ".", True, ""),
                            _Seg("5 accounts cannot be verified", ".", False, ""),
                        ],
                    )
                )
        draft = render_note(lines)
        flagged = [seg.t + seg.e for ln in lines for seg in ln.segs if seg is not None and seg.f]
        if not flagged or len(find_uncited_claims(draft)) != len(flagged):
            continue
        checked += 1

        good_lines = copy.deepcopy(lines)
        for ln in good_lines:
            for idx, seg in enumerate(ln.segs):
                if seg is None or not seg.f:
                    continue
                op = rng.choice(["cite", "soften", "delete", "split", "splitline"])
                if op == "cite":
                    seg.c = "[cite:g2]"
                elif op == "soften":
                    seg.t = "It is likely that " + seg.t
                    seg.c = "[cite:g2]"
                elif op == "delete":
                    ln.segs[idx] = None
                elif op == "split":
                    seg.t = f"{seg.t} [cite:g2]. Also {make_sent()}"
                    seg.c = "[cite:g2]"
                elif op == "splitline":
                    seg.t = f"{seg.t} [cite:g2].\n- Also {make_sent()}"
                    seg.c = "[cite:g2]"
        good_note = render_note(good_lines)
        if any(seg is not None for ln in good_lines for seg in ln.segs if ln.k == "p"):
            assert is_revision_of(draft, good_note) is True, (draft, good_note)

        bad_lines = copy.deepcopy(good_lines)
        unflagged = [
            (ln, i) for ln in bad_lines for i, s in enumerate(ln.segs) if s is not None and not s.f
        ]
        if not unflagged:
            continue
        ln, idx = rng.choice(unflagged)
        seg = ln.segs[idx]
        assert seg is not None
        op = rng.choice(["append", "appendtail", "prefix", "drop"])
        if op == "append":
            seg.t += " of nothing"
        elif op == "appendtail":
            if ln.k == "h" or not seg.e:
                continue
            seg.e += "7 million."
        elif op == "prefix":
            if ln.k == "h":
                continue
            seg.t = "Never " + seg.t
        elif op == "drop":
            ln.segs[idx] = None
        bad_note = render_note(bad_lines)
        if bad_note != draft:
            assert is_revision_of(draft, bad_note) is False, (op, draft, bad_note)
