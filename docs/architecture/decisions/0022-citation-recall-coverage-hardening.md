# 0022. Citation-recall coverage hardening: a P-Cite repair loop + abbreviation-robust segmentation

- **Status:** Accepted (2026-06-07)
- **Deciders:** Ariadne maintainers
- **Design:** [spec](https://github.com/ajbarea/ariadne/blob/main/plans/specs/2026-06-07-citation-coverage-hardening-design.md)

## Context

Live `workup` runs exit 1 on the citation gate despite producing high-quality notes.
The actual artifacts from two live runs (synthetic/Halberd, enron/vince.kaminski)
show two distinct causes:

- **Coverage gaps (6/7 flagged):** the agent's *synthesis / ACH* sentences (the
  decisive-finding restatement, the "Favoring H1…" verdict, trailing corroboration
  judgments) sit in their own paragraphs without the `[cite:gN]` of their basis,
  even though that evidence is cited in the bullets just above. The entity-workup
  skill has instructed against this since `547bc81` (2026-06-04) and the agent still
  slips; a prompt-only fix is empirically insufficient.
- **A gate false-positive (1/7):** a fully-cited enron sentence is mis-flagged
  because the naive sentence splitter breaks on the period inside **"i.e."** and
  orphans the tail past the last citation.

The pipeline is **pure Generation-Time Citation (G-Cite)**: the agent writes inline
`[cite:gN]` in one decoding pass, then the deterministic gate validates.

## Decision drivers

- **Coverage is the failure axis, not precision.** Both runs have `dangling: []`
  (perfect precision) and fail only recall. `# research(2026-06): G-Cite prioritizes
  precision at the cost of coverage; P-Cite-first is the high-stakes recommendation
  (arXiv:2509.21557).`
- **Don't punch a hole in the gate.** The flagged synthesis sentences genuinely
  lack a cite; the fix is to *carry the cites*, not to exempt synthesis from recall.
- **Bounded + deterministically terminated.** `# research(2026-06): LLM
  self-judgment refinement degrades over iterations (Self-Refine, arXiv:2303.17651);
  bound iterations and terminate on a deterministic check, not model self-judgment.`
  Ariadne already owns that deterministic check (`find_uncited_claims`).
- **Preserve the gate's hermetic, deterministic property** (no network, offline,
  reproducible) when fixing segmentation.
- **Reuse existing infrastructure**: the provenance ledger and the recall gate are
  the repair pass's inputs; no new evidence retrieval.
- **Conditional, legible cost** for a cost-conscious single maintainer.

## Considered options

### Closing the coverage gap

1. **Gate-driven P-Cite repair loop.** *Chosen.* After the G-Cite draft, the
   deterministic gate finds uncited claims; a bounded post-hoc pass attaches the
   `[cite:gN]` from the ledger (or softens an ungroundable claim); the gate re-checks
   and terminates. Adds P-Cite's coverage on top of G-Cite's precision (the
   documented high-stakes hybrid), using the gate we already have as the loop
   terminator, sidestepping self-refinement degradation. Cost is conditional (fires
   only on imperfect drafts) and bounded (≤2 passes).
2. **Stronger prompt only** (more forceful skill template, worked examples).
   *Rejected.* Already in place since 2026-06-04 and fails live; G-Cite's coverage
   ceiling is structural, not a wording problem.
3. **Exempt synthesis/ACH headlines from recall in the gate.** *Rejected.* Puts a
   hole in the rigor centerpiece; the synthesis claims *should* be grounded: the
   evidence exists in the ledger, the agent just failed to carry the cite.
4. **Constrained/structured decoding or a claim-assertion tool protocol.**
   *Rejected (YAGNI / over-build).* Large architectural change for a demonstrated
   failure a post-hoc pass resolves; G-Cite (generation-time) sacrifices coverage
   anyway per the research.

### Sentence segmentation

5. **PySBD (rule-based, abbreviation-aware).** *Chosen.* Zero runtime dependencies,
   offline, and deterministic, so it preserves the gate's hermetic property; 97.92% Golden
   Rule Set (`# research(2026-06): arXiv:2010.09657`). Handles `i.e.`/`e.g.`/`U.S.`/
   decimals/titles as a class, not case-by-case.
6. **Curated regex abbreviation guard.** *Rejected.* Hermetic and dep-free, but a
   partial reimplementation of a solved problem that will keep leaking on
   un-enumerated abbreviations. It is the expedient patch the ROADMAP says to avoid.
7. **spaCy / wtpsplit (ML) segmenters.** *Rejected.* Accurate but pull heavy/model
   dependencies and break the hermetic default path; overkill for the gate.

## Decision

- Add a **bounded (≤2), deterministic-gate-driven P-Cite repair loop** to
  `run_workup`: `validate_citations` → if `uncited`, a **tool-less** repair pass
  (`provenance/repair.py`, injected `call_llm` for hermetic tests) attaches ledger
  `[cite:gN]` to flagged claims or softens the ungroundable ones → re-validate →
  stop on `ok` or after the cap. The persisted note/report/manifest are post-repair.
- Gate the loop behind **`--repair / --no-repair`** (default on); `--no-repair` is an
  eval lever for measuring raw-G-Cite vs. repaired coverage.
- Replace the naive sentence splitter in `citations._iter_claim_segments` with
  **PySBD**; all downstream recall/entailment logic is unchanged.

## Consequences

- Live workups reach clean exit 0 by *grounding* synthesis claims, not by weakening
  the gate; precision is untouched. The repair pass cannot introduce dangling cites
  (re-validated each pass) and never mutates the provenance ledger, so governance is
  unaffected.
- One small pure-Python dependency (`pysbd`) enters the gate; the hermetic, offline,
  deterministic property is preserved.
- **Costs:** a conditional extra LLM call when a draft has gaps (bounded, profile
  model); a graceful exit 1 remains possible if the model cannot ground a claim in
  ≤2 passes (correct behavior: the gate still has teeth). `pysbd` is rule-frozen
  (last release 2021), which is acceptable and arguably desirable for a deterministic gate.

> **Follow-up: an empty note fails, and the draft outlives its repair, 2026-12-28.** A note with no
> text has no uncited claim, so the gate passed it, and an empty repair answer replaced a paid draft
> ([#109](https://github.com/ajbarea/ariadne/issues/109)). The gate now fails a note that has no text
> outside its headings.
>
> *An answer is used only while it is still the same note* (`is_revision_of`). This ADR lets a repair
> attach citations and soften or delete a flagged claim, and nothing else. So the draft is read as a
> form whose flagged claims are its only blanks. An answer that is used still holds every heading,
> table, code block and unflagged sentence of the draft, in order, and every claim that was cited
> still is. Text differs only where a flagged claim stood, and only as prose. An unflagged piece that
> ends its line in the draft still ends a line in the answer, so a repair cannot alter the end of a
> heading, table row, or unflagged line before a flagged claim. Where an unflagged sentence meets a
> flagged one on the same line, the answer must have a sentence end at that same place by the same
> splitter, so every unflagged sentence of the draft is a whole sentence of the answer. Citations,
> spacing, asterisk emphasis (`*`, not `_`), and list markers may change. Known limit: signs and
> spaces inside an unflagged sentence are compared loosely (`-5%` at the start of a bullet can become
> `5%`). A draft that made claims still makes one. The check guarantees only that unflagged parts
> stay intact and edits stay where flagged claims stood, so the draft is kept as well. A phrase list
> or a length threshold was rejected: it would name some bad answers, not define a good one.
>
> *Inline code is not a code fence.* A line opens a code block only as CommonMark says: three or more
> backticks, with no backtick in the text after them. A block closes at a line with at least as many
> backticks and nothing else. `# research(2026-12): CommonMark 0.31.2, 4.5 Fenced code blocks,
> https://spec.commonmark.org/0.31.2/#fenced-code-blocks`
>
> *No repair loses the draft.* Outputs (`note.md`, `provenance.jsonl`, `citations.json`,
> `tradecraft.json`, `governance.json`) write to sibling temporary files before replacing the targets
> so a full disk keeps the draft and never leaves a cut-off evidence row. Every save writes
> `citations.json` first, marked `unchecked` (`ok: false`) until the check is stored, and a finished
> save replaces it last. So once a save has written its first file, a stop leaves a run that
> `require_finished` refuses and `governance` fails, also in a folder that held a checked run.
> `governance` names a cut-off evidence row instead of crashing. `report` shows "not checked" for an
> `unchecked` run, without the passing assurance banner that a stopped save may leave behind, while the
> MCP `workup` tool does not surface one because `run_workup` raises first. A failure on the first
> save or when writing `draft.md` prints the run folder. An error or an unused answer spends its
> pass, and the CLI says why. When a repair is used, the draft stays beside the note as `draft.md`
> and the output names it. The MCP tool then keeps its temporary folder.
>
> *A run that stops early keeps its text.* What the agent had written is saved, not repaired, and
> marked `incomplete` in `citations.json`, which fails the gate. That covers an error, Ctrl-C and a
> cancelled call. When multiple finished results arrive, the note is the last finished result holding
> a citation, or else the last non-empty one; when more than one finished, non-empty result arrives,
> all of them are saved in order to `results.md` and named in the output, and the MCP tool then
> keeps its temporary folder and names the file; cost and usage recorded on
> an earlier result are kept when a later result omits them. Nothing scores an `incomplete` or
> `unchecked` run or learns from it, because its scores would measure the failure. `require_finished`
> is the one check, and every loader behind `eval`, `rubric`, `distil`, `reflect`, `compare`,
> `ratify` and `profiles --validate` calls it. With no text at all, the error is raised as before.
> `# research(2026-12): a failed query yields a ResultMessage with is_error, then raises ResultError;
> a control timeout raises a plain Exception (claude-agent-sdk 0.2.195, _errors.py, query.py).`

## Sources

- Generation-Time vs. Post-hoc Citation (P-Cite-first for high-stakes), https://arxiv.org/abs/2509.21557
- Multi-Stage Self-Verification (citation refinement), https://arxiv.org/pdf/2509.05741
- Self-Refine (iteration degradation → bound + deterministic terminator), https://arxiv.org/abs/2303.17651
- PySBD: Pragmatic Sentence Boundary Disambiguation, https://arxiv.org/abs/2010.09657
- ALCE citation precision/recall (existing gate basis), https://arxiv.org/abs/2305.14627
