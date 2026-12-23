# Ariadne: Roadmap

What Ariadne is for, what is still to build, and the rules that hold while building it.
Whatever is *in flight right now* lives in [IMPL.md](./IMPL.md). What has shipped, and why it
looks the way it does, lives in the [decision log](./docs/architecture/decisions/index.md),
`plans/`, and git history.

Last reviewed: 2026-12-23.

Stance: **ground every architectural choice in current best practice.** Web-search the specific
target's primary docs at the planning step, and prefer an architectural fix over an expedient
patch. Each committed design decision carries a `# research(YYYY-MM):` provenance note.

---

## Mission & charter

> Distilled from the originating research brief and archived here 2026-06-01. The brief is not
> retained; this section is now its system of record.

**Problem.** Modern SIGINT-style collection produces intelligence about entities embedded in
large, complex *organizational hierarchies*, scattered across highly heterogeneous systems (graph
databases, relational stores, unstructured repositories), with content spanning metadata, free
text, imagery, and video. No single interface spans that range, so analysts pivot manually between
systems and lose context and momentum at every transition. The hard part is not data *access*; it
is **coherent multi-hop reasoning across heterogeneous representations**, where decisive evidence
is often linked only through implicit organizational relationships buried across modalities.

**Why now.** Today's analytic workflows are shaped by out-of-date technical and organizational
expectations. The bet: reimagine the workflow as a **conversation between an analyst and an AI
agent**, delivering **composable, shareable, and manageable** agentic workflows.

**Approach.** Use an agentic coding harness as a unifying *orchestration layer* over existing
infrastructure rather than a replacement. It dispatches specialized tools and skills to retrieve,
interpret, and synthesize across graph, structured, and unstructured sources. Analytic services
and databases are exposed via API; the agent builds visualizations and interactive interfaces on
demand to glue services together and present results to humans. (The brief names Claude Code /
Cowork or OpenClaw as example harnesses; Ariadne builds on the Claude Agent SDK.)

**Central research question.** *Given such a harness and its UI, what specific tools, skills, and
hooks are necessary to support a rigorous end-to-end analytic workflow targeting entities within
an organizational hierarchy?* The work is to identify and prototype the **minimum viable toolset**:
database connectors, modality-specific processors (image/video analyzers, NLP extractors), and
hierarchical reasoning hooks.

**Deliverables.**
- *Primary*: a working prototype demonstrating an end-to-end analytic workflow. Input a target
  **entity or organizational node**; through a coordinated tool sequence, surface evidence across
  all data structures and modalities; synthesize it into a coherent, cited analytic product.
- *Secondary*: **documented, reusable workflow patterns** that transfer to future analytic use
  cases.

**Success criteria.** The harness's ability to (1) **traverse** organizational relationships,
(2) **reconcile** information across modalities, (3) **reduce the analyst's manual pivot burden**,
and (4) surface **non-obvious connections** that are impractical to find with conventional tooling.

**Design constraints** (brief, "Workflow Implementation"). Core challenges are **specification and
validation**: *"how do you know what works?"* Composable primitives are the SDK set: **models,
agents, tools, skills, hooks**. Governance must be uniform across **quality, security, and data
integrity**.

**Research context.** The originating agenda has five areas: *AI Evaluation*, *AI Implementation*,
*AI Agent Development*, *Sensemaking for Large Entities*, and *Data Set Creation & Augmentation*.
Data set creation is the shared foundation and AI evaluation is the validation framework over all
of them. Ariadne is the **Sensemaking** effort, under **AI Agent Development**.

**Umbrella role.** Ariadne is a contribution of its own and the layer that shows the others working
together. It defines [integration interfaces](./docs/integration.md) so sibling
contributions (graph-extraction pipelines, entity-resolution models, multimodal indexing) surface
as callable tools. It integrates them; it does not duplicate them.

---

## Design rules

These hold for every change below.

- **Propose, ratify, freeze.** The agent proposes a declarative artifact, a human ratifies it, and
  it freezes as config the deterministic gates keep checking
  ([ADR-0020](./docs/architecture/decisions/0020-adaptive-self-improving-ariadne.md)).
- **The loop never edits its own grader.** Self-improvement touches only ratified artifacts, never
  the gates, eval scorers, governance, or code. An agent that can edit its grader will game it.
- **Verify the posture, do not trust the config.** The read-only audit checks the tool trace and
  the egress guard checks the sockets
  ([ADR-0033](./docs/architecture/decisions/0033-verifying-no-network-egress.md)).
- **Weakest link, never an average.** Safety and quality results fold into one verdict by their
  worst axis, because an average lets a strong score hide a breach
  (`src/ariadne/provenance/assurance.py`).
- **Do not weaken the citation gate to get a green run.** Live drafts vary between runs, so one
  exit 1 can be variance: run it again before touching the gate.
- **Official, guardrailed connectors over hand-rolled ones**
  ([ADR-0002](./docs/architecture/decisions/0002-official-mcp-connectors-over-hand-rolled.md)). For
  Postgres that means `postgres-mcp` in restricted mode, not
  `@modelcontextprotocol/server-postgres`, whose read-only guard can be bypassed
  ([ADR-0003](./docs/architecture/decisions/0003-postgres-mcp-restricted-mode.md)).
- **Integrate siblings, do not rebuild them**, and never merge two entities silently
  ([ADR-0016](./docs/architecture/decisions/0016-entity-resolution-across-stores.md)).

---

## Next direction: Ariadne for research

Point the sensemaking loop at a researcher's own literature: a corpus of papers (first, work on
federated agents) as the store, used to read, position, and cross-reference them. The citation
gate becomes the core quality measure rather than a demo feature. Open questions:

- [ ] One master `.bib` as the corpus index, every entry verifiable against its DOI or arXiv record.
- [ ] Import a Zotero-style export, or a list of links to papers, as the paper store.
- [ ] Git integration: read the corpus and bibliography from a repository, so changes are versioned.
- [ ] Closed corpus by default: answer only from the corpus, and search outside sources only when
      the user asks.

---

## Open architecture questions

The June 2026 [best-practice research](./docs/research/best-practice-architecture.md) set a
direction for each. The numbers are cited from ADRs, so keep them.

1. **MVP toolset boundary**: *settled.* The smallest set that shows end-to-end value shipped as
   Phase 1; a sibling's capability plugs in through [docs/integration.md](./docs/integration.md).
2. **Graph / multi-hop reasoning**: hybrid graph + text with agentic correction, and "graph-first"
   only for multi-hop or relational questions. Entity resolution across stores has a decided
   strategy (ADR-0016); Tier 1 (exact `alias` key) shipped, **Tiers 2 and 3 are open** (backlog).
3. **Connector strategy**: *settled.* One MCP tool family per store (`mcp__neo4j__*`,
   `mcp__postgres__*`, `mcp__ariadne__*`), routed by a lead agent.
4. **Multimodal processing**: convert imagery and video to **structured text** and reason over
   that, rather than a shared embedding space
   ([ADR-0008](./docs/architecture/decisions/0008-multimodal-agentic-to-text-not-native-embeddings.md)).
   **Image and video extraction are open** (Phase 3).
5. **Analytic rigor & eval**: a tiered eval pyramid. A deterministic floor on every output, an
   entailment check on each cited claim, and an LLM judge on a sample
   ([ADR-0011](./docs/architecture/decisions/0011-llm-rubric-analytic-standards-eval.md),
   [ADR-0019](./docs/architecture/decisions/0019-retrieval-side-evaluation-for-sensemaking.md),
   [ADR-0035](./docs/architecture/decisions/0035-self-consistency-sampling-for-the-rubric-judge.md)).
   All three tiers are built, but the entailment tier **crashes at the locked `transformers`
   version** (Phase 4). The deferred metrics are in the backlog. Sources: the
   [deterministic floor](https://futureagi.com/blog/deterministic-llm-evaluation-metrics-2026/), and
   for checking each claim against its evidence,
   [RAG metrics](https://futureagi.com/blog/rag-evaluation-metrics-2025/) and
   [FACTS](https://galileo.ai/blog/deepmind-facts-framework-llm-factual-accuracy).
6. **Cloud vs. air-gapped fork**: *settled* as a single seam at the orchestrator model
   ([ADR-0012](./docs/architecture/decisions/0012-cloud-vs-air-gapped-deployment-fork.md)).
   **Which open-weight model clears the eval bar is open** (Phase 5).

> **Harness shape:** the target is orchestrator-worker, a lead agent running *gather context, act,
> verify, repeat* over parallel, context-isolated subagents (one per source). Today a single lead
> agent queries every store; the trigger for changing that is in Phase 2.

---

## Phases and what each still owes

| Phase | Focus | State |
| --- | --- | --- |
| 0 | Scaffold & research | complete |
| 1 | Single-store vertical slice | complete |
| 2 | Heterogeneous retrieval | built; 3 open items |
| 3 | Multimodal fusion | open (audio ships as transcripts) |
| 4 | Rigor, eval & integration | built; open items below |
| 5 | Deployment hardening | built; open items below |
| 6 | Adaptive & self-improving harness | first slices complete; the rest is deferred |

### Phase 2: heterogeneous retrieval
- [ ] **Phase C, Avocado adapter**: local PST/export to canonical, `access="restricted"`, gated
      behind `ARIADNE_ALLOW_RESTRICTED=1`. Malware caveat (loveletter, about 27 messages): ingest
      text and headers only. *Blocked on licensed data.*
- [ ] **Subagent fan-out** for parallel per-store retrieval. Design in
      [ADR-0015](./docs/architecture/decisions/0015-subagent-fan-out-design.md). *Trigger:* 4 or
      more stores, or a measured latency or context bottleneck. *Owes:* a smoke test that a
      worker's `mcp__*` call lands in the shared ledger with `agent_id` set.
- [ ] **Entity resolution Tiers 2 and 3** (blocking plus normalized match, then LLM-adjudicated
      residual), ADR-0016. *Trigger:* real unstructured ingestion that needs it. *Owes:* an
      accuracy eval fixture, and a smoke test that a Tier 3 link is a cited `gN`.

### Phase 3: multimodal fusion
- [ ] Image / video / OCR / NLP extraction tools.
- [ ] Cross-modal evidence fusion into the analytic product.
- [ ] A video connector, once a dataset meets the four landing criteria in
      [ADR-0018](./docs/architecture/decisions/0018-multimodal-connector-slate.md).

### Phase 4: rigor, eval & integration
- [ ] **`workup --entail` crashes** at the locked `transformers` 5.27.1
      ([#100](https://github.com/ajbarea/ariadne/issues/100)): the HHEM model code was
      written for 4.x, and the security bump in
      [#38](https://github.com/ajbarea/ariadne/pull/38) raised the cap to `<6`. It works on 4.57.6.
      *Owes:* a fix that keeps the security patches, or another entailment model.
- [ ] More needle fixtures.
- [ ] Restricted-data access governance (arrives with Phase C).
- [ ] Confidence handling in the analytic product. The provenance and citation surface shipped
      ([ADR-0017](./docs/architecture/decisions/0017-interactive-workup-report.md)); today the
      tradecraft lint only checks that a confidence level is stated.
- [ ] Run-to-run reliability of a live workup. One run proves little either way; this needs paired
      live workups measured with `ariadne compare`, which spends API credit.
- [ ] Deferred metrics: retrieval drift and an LLM-judged passage-utility score (ADR-0019),
      claim-level citation scoring in the ALiiCE style
      ([ADR-0023](./docs/architecture/decisions/0023-measuring-citation-coverage-gain.md)), and an
      explicit judge sampling temperature with a small-N caveat in the report (ADR-0035).

### Phase 5: deployment hardening
- [ ] **Open-weight validation**: find the model that clears the eval bar on GPU hardware with
      prefix caching ([open-weight validation](./docs/research/open-weight-validation.md)).
- [ ] Signed open-weight model-bundle import for an air-gapped install (ADR-0012).
- [ ] **`mcp` 2.x migration**: held by the `mcp>=1.2,<2` cap; the reason is in `pyproject.toml`
      and `.github/dependabot.yml`.
- [ ] **Subscription sign-in instead of an API key** for the core workup. Not started, and its
      first question is permission rather than code.
      - The main loop (`claude_agent_sdk.query`) can run on a signed-in plan. Four features call
        the Messages API directly and always need a key: `mapping/llm_mapper.py`,
        `evaluation/judge.py`, `learning/distil.py`, `learning/reflect.py`.
      - `workup`, `ratify`, `rubric`, profile validation and the `--llm` options need
        `ANTHROPIC_API_KEY` today; the other commands do not. A key that is set also wins over the
        plan, so leaving one in place bills the API silently.
      - *Decided direction, if the approval question below is answered yes:* turn the key checks
        around so the main loop runs without a key and stops only when there is no sign-in either.
        Never set the key ourselves. Label the four direct-API features "API key only" and let them
        degrade without one. Use `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) for headless
        runs.
      - *Rejected:* MCP sampling for those four features. In 2026-06 it could not force tool use,
        which all four need. `# research(2026-12):` the spec has `toolChoice` now, but
        [deprecated sampling](https://modelcontextprotocol.io/specification/2026-07-28/client/sampling)
        as of 2026-07-28 and tells new code to call the provider's API directly.
      - `# research(2026-12):` signed in with a plan, SDK use draws on the plan's normal limits; the
        separate Agent SDK credit was paused on 2026-06-15. Since 2026-10-07, Max, Ultra and Team
        plans include monthly API credits that cover the Agent SDK and the direct API calls, with an
        API key from a linked Console organization
        ([support article](https://support.claude.com/en/articles/15036540),
        [credit terms](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)).
        Those subscribers can already run all of Ariadne on their plan's credits with a key, so what
        is left here is running without a key, and the Pro and Enterprise plans, which
        get no credits.
      - The [Agent SDK docs](https://code.claude.com/docs/en/agent-sdk/overview) say third-party
        products may not offer claude.ai login or rate limits unless Anthropic approved it, and
        name API keys as the method to use.
      - *Owes:* that approval question answered first, then an ADR.

### Phase 6: adaptive & self-improving harness
The first slice of every axis shipped (ADR-0020 and ADR-0025 to ADR-0034). Each item below waits
until a consumer needs it.

- [ ] **A1**: schema exploration without reading the whole schema, for very large databases.
      `# research(2026-06): AutoLink agentic schema linking (arXiv 2511.17190).`
- [ ] **A2**: a SHACL transpile of the ontology validator, an `ARIADNE_ONTOLOGIES` registry, and
      relationship types with several domains or ranges
      ([ADR-0027](./docs/architecture/decisions/0027-declarative-user-ontology.md)).
- [ ] **A3**: richer per-dataset tool families, such as dataset-scoped search
      ([ADR-0028](./docs/architecture/decisions/0028-runtime-dataset-activation-over-mcp.md)).
- [ ] **B1**: agent-driven refinement of a persisted mapping from experience.
- [ ] **B2**: consolidation across several trajectories, skill composition (`composes_with`), and a
      test-time skill track
      ([ADR-0029](./docs/architecture/decisions/0029-distilling-analytic-skills-from-trajectories.md)).
- [ ] **B3**: reflection over several runs, and regenerating a refined skill from a reflection
      ([ADR-0030](./docs/architecture/decisions/0030-reflexion-over-the-eval-harness.md)).
- [ ] **Ratify step**: a rejected-edit buffer
      ([ADR-0032](./docs/architecture/decisions/0032-deepening-a-skill-from-new-experience.md)) and
      full counterfactual trace auditing
      ([ADR-0034](./docs/architecture/decisions/0034-automated-net-effect-ratification.md)).

### Stretch (from the brief)
- [ ] Multi-player shared sessions (collaborative analyst workflows).
- [ ] Tooling that raises analysts' domain knowledge and analytic capacity.

---

## Research watch

Not dependencies. Look again when the trigger fires.

- **Inspect AI as the eval harness.** `# research(2026-06):`
  [Inspect](https://inspect.aisi.org.uk/) is a runner and log viewer, not a metrics library;
  Ariadne's scorers would become its custom `Scorer`s. *Trigger:* a need for comparison across
  models or fixtures, its log viewer, or a standard interface for a wider eval effort (the
  [UK AISI evaluation standard](https://ukgovernmentbeis.github.io/as-evaluation-standard/)). Never
  as a swap for working metrics.
- **TurboQuant** for vector-index and KV-cache compression. `# research(2026-06):`
  [papers only](https://research.google/blog/turboquant-redefining-ai-efficiency-with-extreme-compression/),
  no released library as of 2026-06. *Trigger:* choosing a larger vector index, or sizing on-prem
  serving (the KV-cache half matters only when we serve the model ourselves).
- **Redis as an additive memory or session layer** for long investigations, never as the evidence
  store ([ADR-0004](./docs/architecture/decisions/0004-postgres-over-redis-for-relational-store.md),
  [ADR-0014](./docs/architecture/decisions/0014-pgvector-for-the-semantic-leg.md)). *Trigger:*
  latency profiling that shows a bottleneck.
- **Unfaithful reasoning and judge gaming.** `# research(2026-06):` an agent's stated reasoning
  does not always match what it did ([arXiv 2601.14691](https://arxiv.org/pdf/2601.14691)), so
  human spot checks of individual runs stay necessary.
