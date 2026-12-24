# Ariadne: implementation state

What is being worked on right now. Plans and the backlog are in [ROADMAP.md](./ROADMAP.md). How
each shipped piece came to be is in the [ADRs](./docs/architecture/decisions/index.md), `plans/`,
and git history.

## Now

Branch feat/shared-logger-654: the CLI and the MCP server log through techne's shared logger
(ajbarea/techne#654).

- `src/ariadne/applog.py` is techne's copy: never edit it here, run techne's `sync_logger.py` instead.
- `observability.setup_logging` sets it up for both; `cli._logged` writes one line per command.
- `index` leaves by `os._exit`, so its run has a `command.ended` line and no `process.stop`.
- Next: ty, unit tests and CI green, then review.

## Done

- ✅ First slices of the adaptive harness, both axes:
  [ADR-0020](./docs/architecture/decisions/0020-adaptive-self-improving-ariadne.md) and
  ADR-0025 to ADR-0034. `ariadne ratify` has also run once against live stores (ADR-0034, last
  follow-up).

## Next

- 📋 **Ariadne for research**: the next direction. Its open questions come first (ROADMAP, "Next
  direction").
- 📋 **`workup --entail` crashes** at the locked `transformers` version (ROADMAP, Phase 4).
- 📋 **Subscription sign-in**: check whether a published plugin may offer it before any code
  (ROADMAP, Phase 5).
- Blocked: the Avocado adapter, on licensed data (ROADMAP, Phase 2).

Everything else in ROADMAP waits for the trigger written beside it.

## Verify

- `make lint` and `make test-unit`: no stores or API key needed.
- `make actionlint` and `make zizmor`: after a workflow change.
- `uv run ariadne governance tests/fixtures/sample_workup`: the offline governance gate.
- Live workups need `ANTHROPIC_API_KEY` and the stores: `docker compose up -d` in `infra/neo4j` and
  `infra/postgres`. A fresh Neo4j container also needs `infra/neo4j/seed.cypher` loaded by hand.
