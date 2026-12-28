"""Provenance ledger — records every evidence-store tool call and assigns a citation id.

Each graph, relational, or hybrid-search call the agent makes is recorded here as
``gN`` (g1, g2, …), one sequence across all stores.
The agent cites facts as ``[cite:gN]``; the citation validator checks coverage.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def write_atomic(path: str | Path, content: str) -> None:
    """Write ``content`` to a temp file in the same folder, then replace ``path``."""
    target = Path(path)
    tmp = target.parent / f".{target.name}.{secrets.token_hex(4)}.tmp"
    try:
        with tmp.open("x", encoding="utf-8") as fh:
            fh.write(content)
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class ProvenanceLedger:
    """An append-only, in-memory ledger of evidence-store tool calls for one workup run."""

    def __init__(self, excerpt_chars: int = 2000) -> None:
        self._entries: list[dict[str, Any]] = []
        self._excerpt_chars = excerpt_chars

    def record(self, tool: str, tool_input: dict[str, Any], response: str) -> str:
        """Record a tool call and return its assigned citation id (``gN``)."""
        cite_id = f"g{len(self._entries) + 1}"
        full = str(response)
        entry: dict[str, Any] = {
            "id": cite_id,
            "ts": datetime.now(UTC).isoformat(),
            "tool": tool,
            "tool_input": tool_input,
            "response_excerpt": full[: self._excerpt_chars],
        }
        # Record the original length only when truncated, so the report can warn the
        # analyst that the evidence they're verifying against is partial.
        if len(full) > self._excerpt_chars:
            entry["response_full_len"] = len(full)
        self._entries.append(entry)
        return cite_id

    @property
    def entries(self) -> list[dict[str, Any]]:
        return list(self._entries)

    def has(self, cite_id: str) -> bool:
        return any(e["id"] == cite_id for e in self._entries)

    def to_jsonl(self) -> str:
        """Serialize the ledger entries as newline-delimited JSON."""
        return "".join(json.dumps(entry) + "\n" for entry in self._entries)

    def write_jsonl(self, path: str | Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(target, self.to_jsonl())

    @staticmethod
    def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
        """Load the entries written by ``write_jsonl`` (skips blank lines)."""
        target = Path(path)
        entries: list[dict[str, Any]] = []
        for lineno, line in enumerate(target.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise json.JSONDecodeError(
                    f"{target.name}:{lineno}: {exc.msg}", exc.doc, exc.pos
                ) from exc
        return entries
