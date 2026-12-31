# Ariadne: implementation state

What is being worked on right now. Plans and the backlog are in [ROADMAP.md](./ROADMAP.md). How
each shipped piece came to be is in the [ADRs](./docs/architecture/decisions/index.md), `plans/`,
and git history.

## Now

Branch ci/skips-declared: in CI a test that skips fails the run unless `tests/ci-skips.toml` names it
(`tests/ci_skips.py` is techne's copy, edit it there), and a job of its own runs the 14 container
tests. Verify: `CI=true make test-integration` (needs Docker), `uv run pytest
tests/unit/test_ci_skips.py`. Next: review, CI, then the orchestrator merges.

Branch fix/test-leftovers: a test run leaves nothing in the temporary folder (ajbarea/klepsydra#1182).
`ratify` removes the copies of the skills it stages; `tests/leftovers.py` is techne's copy (edit it
there) and fails a passed test that leaves something. Verify: `uv run pytest
tests/unit/test_leftovers.py tests/unit/test_ratify.py`. Next: review, CI, then the orchestrator merges.

Branch fix/empty-notes: an empty note fails the citation check, a repair answer is used only while it
is still the same note (including keeping unflagged line endings intact, keeping unflagged sentences
whole where they meet flagged ones on the same line, disallowing underscore emphasis removal, and
allowing deleting flagged lines ending in asterisk emphasis), a run that stops early or fails before
checking citations keeps its text on disk (marked `incomplete` or `unchecked` with `citations.json`
ordered so any stopped save leaves `require_finished` refusing and `governance` failing, and
`provenance.jsonl` written atomically; `report` shows no passing banner for such a run), `governance` names a cut-off evidence row instead of
crashing, failures on the first save or `draft.md` print the run folder, a late error or
empty/background result keeps the last cited or non-empty finished note along with its recorded cost
and usage (saving all non-empty finished results to `results.md` when more than one arrives, a file the MCP tool keeps and names),
`--no-repair` prints its folder on failure or interrupt, and the MCP `workup` tool names a failed
check above the note (#109, ADR-0022). Verify: `make lint && make test-unit` (and `uv run pytest
tests/unit/test_workup_note_kept.py tests/unit/test_citation_repair.py tests/unit/test_mcp_server.py
tests/unit/test_note_outputs.py tests/unit/test_cli_governance.py tests/unit/test_citation_validate.py`).
Next: one check of the last fixes, then merge.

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
