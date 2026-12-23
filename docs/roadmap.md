# Roadmap

A living plan for the sensemaking harness. The canonical source is
[`ROADMAP.md`](https://github.com/ajbarea/ariadne/blob/main/ROADMAP.md) in the
repo, which holds the full backlog; this page is the short version for the docs site.

**Stance:** ground every architectural choice in current best practice.
Web-search the specific target's primary docs at the planning step; prefer an
architectural fix over an expedient patch. Each committed design decision carries
a `# research(YYYY-MM):` provenance note.

## Open architecture questions

Resolved (or partly resolved) by the
[best-practice research](research/best-practice-architecture.md). Treat the
still-open items as unsettled; don't harden code against one answer.

1. **MVP toolset boundary**: smallest set of tools/skills/hooks that
   demonstrates end-to-end value; build vs. expose a stub for a sibling
   project.
2. **Graph / multi-hop reasoning**: GraphRAG vs. agent-driven Cypher traversal
   vs. hybrid; entity resolution across stores. *(Research: hybrid graph+text +
   agentic correction; GraphRAG for multi-hop only. Entity resolution is tiered:
   exact key shipped, fuzzy and LLM-judged tiers open, see
   [ADR-0016](architecture/decisions/0016-entity-resolution-across-stores.md).)*
3. **Connector strategy**: MCP servers vs. in-process tools per store.
   *(Research: MCP tool families per store.)*
4. **Multimodal processing**: extraction tools and cross-modal fusion.
   *(Research: convert imagery/video to structured text, then reason.)*
5. **Analytic rigor & eval**: provenance, grounding, confidence, success
   metrics, structured analytic techniques. *(Researched and shipped: citation
   gate, ICD-203 tradecraft lint, planted-needle + rubric eval, governance audit;
   see the [analytic-rigor research](research/analytic-rigor-eval.md).)*
6. **Cloud vs. air-gapped fork**: per-component swap points. *(Resolved as a
   single seam at the orchestrator model; see
   [ADR-0012](architecture/decisions/0012-cloud-vs-air-gapped-deployment-fork.md).
   Remaining work is open-weight validation, not architecture.)*

## Phased build order

| Phase | Focus | Status |
| ----- | ----- | ------ |
| **0** | Scaffold & research | ✅ complete: toolchain, docs site, captured research |
| **1** | Single-store vertical slice | ✅ complete: Neo4j connector + `entity-workup` skill + provenance hook + `ariadne workup` (entity → cited note) |
| **2** | Heterogeneous retrieval | mostly complete: Postgres SQL connector + hybrid (full-text + vector, RRF) wired into the loop; dataset-agnostic seam; subagent fan-out deferred ([ADR-0005](architecture/decisions/0005-defer-subagent-fan-out.md)) |
| **3** | Multimodal fusion | planned: multimodal-to-text extraction; cross-modal evidence fusion |
| **4** | Rigor, eval & integration | mostly complete: citation gate, ICD-203 tradecraft lint, planted-needle + rubric eval, reconciliation scoring, read-only governance gate, integration interfaces |
| **5** | Deployment hardening | mostly complete: cloud-vs-air-gapped fork resolved ([ADR-0012](architecture/decisions/0012-cloud-vs-air-gapped-deployment-fork.md)); OpenTelemetry observability; a no-egress guard ([ADR-0033](architecture/decisions/0033-verifying-no-network-egress.md)); model profiles ([ADR-0013](architecture/decisions/0013-user-selectable-model-profiles.md)); published to PyPI as `ariadne-sensemaking` via trusted publishing; open-weight validation remains |
| **6** | Adaptive & self-improving harness | first slices complete ([ADR-0020](architecture/decisions/0020-adaptive-self-improving-ariadne.md)): adapt to a user's own Postgres (introspect, propose a mapping, ratify, run the existing pipeline unchanged); a declarative user ontology; a dynamic MCP surface; and bounded, audited self-improvement, `distil` / `reflect` / `compare` / `ratify` / `distil --into` (learn from a good run, reflect on a poor one, measure net effect, run the paired trials, deepen a skill) on a propose-ratify-freeze spine |

## What comes next

- **Ariadne for research**: point the loop at a researcher's own papers, with one verifiable
  `.bib` as the corpus index and answers drawn from that corpus by default.
- **Multimodal extraction**: images and video to text, then fused into the note (Phase 3).
- **Open-weight validation**: find the self-hosted model that clears the eval bar (Phase 5).

Everything else waits for a trigger, written beside each item in
[`ROADMAP.md`](https://github.com/ajbarea/ariadne/blob/main/ROADMAP.md). What has shipped, and
why, is in the [decision log](architecture/decisions/index.md).
