# Ariadne: implementation state

What is being worked on right now. Plans and the backlog are in [ROADMAP.md](./ROADMAP.md). How
each shipped piece came to be is in the [ADRs](./docs/architecture/decisions/index.md), `plans/`,
and git history.

## Now

Branch fix/ratify-and-empty-notes: `ratify --apply` cannot lose a skill (#108), and any drop in
`grounded` or `citation_coverage` rejects, as does losing the score (#110, ADR-0031). `distil` no
longer overwrites a folder. Verify: `uv run pytest tests/unit/test_ratify.py
tests/unit/test_cli_ratify.py tests/unit/test_netcheck.py tests/unit/test_cli_distil.py`. The first
two reviews' findings are fixed. Next: a check of the last changes, then merge.

Branch fix/empty-notes: an empty note fails the citation check, a repair answer is used only while it
is still the same note, a run that stops early keeps its text marked incomplete, and the MCP `workup`
tool names a failed check above the note (#109, ADR-0022). Verify: `uv run pytest
tests/unit/test_workup_note_kept.py tests/unit/test_citation_repair.py tests/unit/test_mcp_server.py`.
Two reviews' findings are fixed. Next: a third review of the PR, then merge.

The shared logger (ajbarea/techne#654), merged in #105:

- `src/ariadne/applog.py` is techne's copy: never edit it here, run techne's `sync_logger.py` instead.
- `observability.setup_logging` sets it up for both; `cli._logged` writes one line per command, and
  `mcp_server._Server` one per tool call.
- `log_secrets.HideSecrets` takes store logins and API keys out of each line: drivers repeat them in
  their errors. It covers what the environment and the command line hold, in any variable.
- `index` leaves by `os._exit`, and so does a command that loaded torch: no `process.stop`.
- `__version__` now comes from the installed package (it said 0.1.0).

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
