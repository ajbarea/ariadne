"""Canonical records -> store-load statements.

Pure transform (no DB connection), so it is fully unit-testable;
``datasets.load.load_graph`` runs its output against a live Neo4j. Covers the graph
records (Entity/Relationship) only: Document/Attribute records go to Postgres through
``unstructured.document_store``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ariadne.datasets.canonical import Canonical, Entity, Relationship

if TYPE_CHECKING:
    from collections.abc import Iterable


def label(entity_type: str) -> str:
    # "person" -> "Person"; matches the existing seed's typed labels.
    return entity_type[:1].upper() + entity_type[1:]


def _props(attributes: dict[str, str], alias: str = "n") -> str:
    # Sorted, so the same record always renders the same statement.
    return ", ".join(f"{alias}.{k} = {v!r}" for k, v in sorted(attributes.items()))


def index_graph(records: Iterable[Canonical]) -> list[str]:
    """Return idempotent Cypher (MERGE) for Entity/Relationship records only."""
    out: list[str] = []
    for rec in records:
        if isinstance(rec, Entity):
            stmt = f"MERGE (n:{label(rec.type)} {{id: {rec.id!r}}}) SET n.name = {rec.name!r}"
            if rec.attributes:
                stmt += ", " + _props(rec.attributes, "n")
            if rec.aliases:
                # List property so the subgraph resolver can match on alias membership
                # (ADR-0016 Tier-1 exact-key) and the `aliases` key exists in the graph
                # — without it the resolver's `n.aliases` clause warns "key does not exist".
                stmt += ", n.aliases = [" + ", ".join(repr(a) for a in rec.aliases) + "]"
            out.append(stmt)
        elif isinstance(rec, Relationship):
            stmt = (
                f"MATCH (a {{id: {rec.src!r}}}), (b {{id: {rec.dst!r}}}) "
                f"MERGE (a)-[r:{rec.type}]->(b)"
            )
            if rec.attributes:
                stmt += " SET " + _props(rec.attributes, "r")
            out.append(stmt)
        # Document / Attribute records are loaded by unstructured.document_store.
    return out
