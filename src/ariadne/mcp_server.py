"""Ariadne as an MCP server — usable from any MCP client (ADR-0009).

A host agent (Claude Code, Copilot, Gemini CLI, Cursor, ...) calls ``workup`` and
Ariadne runs its own gather->act->verify->synthesize loop internally, returning the
cited analytic note. ``list_datasets`` and ``list_profiles`` name the valid arguments,
``connect_dataset`` activates a ratified user store (ADR-0028), and ``hybrid_search``
is offered for composition. Run as ``ariadne-sensemaking`` (stdio; ``ariadne-mcp`` is
an alias) or ``python -m ariadne.mcp_server``.

Config caveat: the tool is portable, the data is not -- point the server at your
stores (NEO4J_*/DATABASE_URI) + ANTHROPIC_API_KEY per install.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from ariadne import applog
from ariadne.provenance.citations import CitationReport
from ariadne.runs import slug as entity_slug

log = logging.getLogger(__name__)


_FAILED = {"event": "tool.failed"}


class _Server(FastMCP):
    """FastMCP sends a tool's error to the client only; this leaves a line for each call."""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        with applog.unit(log, "tool.ended", tool=name):
            try:
                return await super().call_tool(name, arguments)
            except ToolError as error:  # it names the tool; its cause says what broke, and where
                log.error("%s failed", name, exc_info=error.__cause__ or error, extra=_FAILED)
                raise


mcp = _Server(
    "ariadne",
    instructions="Rigorous, citation-grounded entity sensemaking over heterogeneous "
    "stores. Use `workup` to produce a cited analytic note for a target entity.",
)

_Runner = Callable[..., Awaitable[int]]


def _failure_warning(run: Path) -> str:
    """A line for the top of a note whose run failed, naming what failed.

    The note was paid for and may still be useful, so it is returned, not replaced by an error.
    """
    recorded = run / "citations.json"
    problems = (
        CitationReport.from_payload(json.loads(recorded.read_text(encoding="utf-8"))).problems
        if recorded.exists()
        else []
    )
    named = "; ".join(problems) or "the agent run ended with an error"
    return f"> **Warning: this note did not pass its checks:** {named}."


def _holds_note(folder: Path) -> bool:
    return any(folder.rglob("note.md"))


async def run_workup_tool(
    entity: str,
    *,
    dataset: str = "synthetic",
    sql: bool = False,
    semantic: bool = False,
    profile: str = "default",
    env: dict[str, str] | None = None,
    runner: _Runner | None = None,
    out_root: str | None = None,
    slug: str | None = None,
) -> str:
    """Run a workup and return the cited note text (testable core, DI'd runner).

    A note whose run did not exit 0 comes back under a warning that names what failed. Without
    ``out_root`` the run gets a temporary folder, which is deleted once all its text is returned.
    """
    from ariadne.cli import DRAFT_NAME, RESULTS_NAME, run_workup

    runner = runner or run_workup
    base_env = dict(os.environ) if env is None else dict(env)
    created_tmp = out_root is None
    out_root = out_root or tempfile.mkdtemp(prefix="ariadne-mcp-")
    slug = slug or entity_slug(entity)
    returned = False
    try:
        code = await runner(
            entity,
            out_root,
            base_env,
            with_sql=sql,
            dataset=dataset,
            with_semantic=semantic,
            profile=profile,
        )
        run = Path(out_root) / dataset / slug / "latest"
        note = run / "note.md"
        if note.exists():
            text = note.read_text(encoding="utf-8")
            if code != 0:
                text = f"{_failure_warning(run)}\n\n{text}"
            kept = [
                f"> {why} {path}."
                for name, why in (
                    (DRAFT_NAME, "Citation repair changed this note. The draft is in"),
                    (RESULTS_NAME, "The run finished more than one result. All of them are in"),
                )
                if (path := run.resolve() / name).exists()
            ]
            returned = not kept
            return "\n\n".join([text, *kept])
        return f"Workup for {entity!r} produced no analytic note (check stores / API key)."
    finally:
        if created_tmp and (returned or not _holds_note(Path(out_root))):
            shutil.rmtree(out_root, ignore_errors=True)


@mcp.tool()
async def workup(
    entity: str,
    dataset: str = "synthetic",
    sql: bool = False,
    semantic: bool = False,
    profile: str = "default",
) -> str:
    """Produce a rigorous, citation-grounded analytic note for a target entity.

    Traverses the graph + (optionally) relational and semantic stores, reconciles
    across sources, and returns a note where every fact carries a [cite:gN] source.
    A note that failed its checks starts with a warning that names the failure.
    The ``profile`` selects the model + operating envelope from the deployment's
    curated allowlist (see ``list_profiles``).
    """
    return await run_workup_tool(
        entity, dataset=dataset, sql=sql, semantic=semantic, profile=profile
    )


@mcp.tool()
async def list_profiles() -> dict[str, Any]:
    """List the model profiles this deployment offers (the curated allowlist)."""
    from ariadne.profiles import load_profiles

    return {
        name: {"model": p.model, "egress": p.egress, "description": p.description}
        for name, p in load_profiles(dict(os.environ)).items()
    }


def list_datasets_info(env: dict[str, str]) -> dict[str, dict[str, str]]:
    """Every dataset a host agent can target: built-ins + ``$ARIADNE_MAPPINGS`` user mappings.

    Imports the built-in adapters for their registration side-effect (the MCP server is a
    separate entry point from the CLI, so they aren't otherwise loaded), then discovers any
    ratified user mappings under ``$ARIADNE_MAPPINGS`` (ADR-0025). Each name is a valid
    ``dataset`` argument to ``workup``. ``activate_dataset`` checks a name against this
    list before it exposes a per-dataset tool.
    """
    import ariadne.datasets.enron  # side-effect: register the built-in adapters
    import ariadne.datasets.lahman
    import ariadne.datasets.synthetic
    import ariadne.datasets.worldspeech  # noqa: F401  (last side-effect import; binds nothing read)
    from ariadne.datasets.base import DATASETS
    from ariadne.datasets.mapping_source import discover_and_register

    discover_and_register(env)
    return {
        name: {"entity_type": a.entity_type, "access": a.access}
        for name, a in sorted(DATASETS.items())
    }


@mcp.tool()
async def list_datasets() -> dict[str, Any]:
    """List the datasets this deployment can work up (built-ins + user-mapped stores).

    Each name is a valid ``dataset`` argument to ``workup``; ``access`` is "public" or
    "restricted". User stores ratified under ``$ARIADNE_MAPPINGS`` (ADR-0025) appear here
    once their mapping is in place.
    """
    return list_datasets_info(dict(os.environ))


def activate_dataset(name: str, env: dict[str, str], *, add_tool: Callable[[str], str]) -> str:
    """Activate a ratified dataset at runtime and register its per-dataset tool (ADR-0028).

    ``name`` must be an already-ratified mapping under ``$ARIADNE_MAPPINGS`` (or a
    built-in) — the agent *activates*, it never onboards unvetted data. Ensures the
    adapter is registered (via ``list_datasets_info``) and calls ``add_tool(name)`` to
    expose a ``workup_<name>`` tool, returning the new tool's name. Raises ``ValueError``
    when ``name`` is not an available dataset (the governance gate).
    """
    available = list_datasets_info(env)
    if name not in available:
        raise ValueError(
            f"{name!r} is not an available dataset; ratify a mapping.toml under "
            f"$ARIADNE_MAPPINGS, or pick one of {sorted(available)}"
        )
    return add_tool(name)


def _make_dataset_workup(dataset: str) -> Callable[..., Awaitable[str]]:
    """Build the per-dataset ``workup_<dataset>`` handler (a thin ``workup(dataset=...)``)."""

    async def _workup(
        entity: str, sql: bool = False, semantic: bool = False, profile: str = "default"
    ) -> str:
        return await run_workup_tool(
            entity, dataset=dataset, sql=sql, semantic=semantic, profile=profile
        )

    return _workup


@mcp.tool()
async def connect_dataset(name: str, ctx: Context) -> str:
    """Activate a ratified user dataset at runtime, exposing a ``workup_<name>`` tool (ADR-0028).

    ``name`` must be a mapping.toml ratified under ``$ARIADNE_MAPPINGS`` (or a built-in).
    The new tool appears in ``tools/list`` — connected clients are notified via
    ``notifications/tools/list_changed`` — and the dataset becomes workup-able without a
    server restart. Human ratification still happens offline; this only *activates*, it
    never onboards a raw connection string (the ADR-0020 governance boundary).
    """

    def _add(dataset: str) -> str:
        tool_name = f"workup_{dataset}"
        ctx.fastmcp.add_tool(
            _make_dataset_workup(dataset),
            name=tool_name,
            description=f"Produce a cited analytic note for an entity in the {dataset!r} dataset.",
        )
        return tool_name

    tool_name = activate_dataset(name, dict(os.environ), add_tool=_add)
    # The official SDK does not auto-notify on add_tool, and only delivers from within a
    # request context — send it here, by hand (ADR-0028).
    await ctx.session.send_tool_list_changed()
    return f"Activated {name!r}: call {tool_name}(entity=...) or workup(dataset={name!r})."


@mcp.tool()
async def hybrid_search(query: str, limit: int = 5) -> dict[str, Any]:
    """Full-text + semantic (RRF) search over indexed email-body documents."""
    import psycopg

    from ariadne.unstructured.embed import SentenceTransformerEmbedder
    from ariadne.unstructured.search_tool import _format_content, search_documents

    dsn = os.environ.get("DATABASE_URI", "postgresql://ariadne:ariadne@localhost:5432/intel")
    with psycopg.connect(dsn, autocommit=True) as conn:
        results = search_documents(conn, query, SentenceTransformerEmbedder(), limit=limit)
    return _format_content(results)


def main() -> None:
    """Entry point -- runs the stdio MCP server."""
    from ariadne.observability import setup_logging, setup_telemetry

    setup_logging(stderr=False)  # FastMCP already shows its own lines there
    setup_telemetry()
    mcp.run()


if __name__ == "__main__":
    main()
