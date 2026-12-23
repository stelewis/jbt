"""Precedence edges and comparable source sequence observations."""

from fractions import Fraction
from typing import TYPE_CHECKING

from jbt.contracts.primitives import compact_json, require
from jbt.contracts.tables.snapshot import (
    Snapshot,
    group_by,
    in_table,
    required_number,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from jbt.contracts.catalog import Row, Tables

_SEQUENCE_FIELDS = {"source.sequence", "source.sequence_domain"}
_observation_rule = in_table("observations")
_edge_rule = in_table("book_step_dependencies")

type SourceOrdinal = tuple[str, str, Fraction]


def _sequence_observation(
    step: Row, observations: Mapping[tuple, list[Row]], sources: Mapping[tuple, Row]
) -> SourceOrdinal:
    entity = step["entity_id"]
    step_key = (entity, "book_steps", compact_json([step["step_id"]]))
    txn_key = (entity, "transactions", compact_json([step["txn_id"]]))
    step_rows = observations.get(step_key, [])
    transaction_rows = observations.get(txn_key, [])
    ambiguous = step_rows and transaction_rows
    _observation_rule(not ambiguous, "source_sequence_ambiguous")
    rows = step_rows or transaction_rows
    by_name = {row["field_name"]: row for row in rows}
    _observation_rule(
        len(rows) == len(by_name) == len(_SEQUENCE_FIELDS)
        and len({row["source_record_id"] for row in rows}) == 1,
        "source_sequence_observation",
    )
    sequence = by_name["source.sequence"]
    domain = by_name["source.sequence_domain"]
    _observation_rule(
        sequence["observation_kind"] == domain["observation_kind"] == "source_field"
        and sequence["value_type"] == "decimal"
        and sequence["decimal_value_scale"] == 0
        and domain["value_type"] == "text"
        and bool(domain["text_value"])
        and all(
            row["source_record_id"] is not None
            and row["declaration_id"] is None
            and row["commodity_id"] is None
            for row in rows
        ),
        "source_sequence_observation",
    )
    source = sources[(entity, sequence["source_record_id"])]
    return (
        source["source_scope_id"],
        domain["text_value"],
        required_number(sequence, "decimal_value", "observations"),
    )


def _sequence_edges(tables: Tables) -> Iterator[tuple[SourceOrdinal, SourceOrdinal]]:
    edges = [
        row
        for row in tables["book_step_dependencies"]
        if row["constraint_kind"] == "source_sequence"
    ]
    if not edges:
        return
    observations = group_by(
        (r for r in tables["observations"] if r["field_name"] in _SEQUENCE_FIELDS),
        "entity_id",
        "record_kind",
        "record_id",
    )
    steps = {(row["entity_id"], row["step_id"]): row for row in tables["book_steps"]}
    sources = {
        (row["entity_id"], row["source_record_id"]): row
        for row in tables["source_records"]
    }
    ordinals: dict[tuple[str, str], SourceOrdinal] = {}

    def ordinal(key: tuple[str, str]) -> SourceOrdinal:
        if key not in ordinals:
            ordinals[key] = _sequence_observation(steps[key], observations, sources)
        return ordinals[key]

    for edge in edges:
        entity = edge["entity_id"]
        left = ordinal((entity, edge["before_step_id"]))
        right = ordinal((entity, edge["after_step_id"]))
        _edge_rule(left[:2] == right[:2], "source_sequence_domain")
        yield left, right


def validate_source_sequence_directions(tables: Tables, registries: list[dict]) -> None:
    """Bind comparable source edges to their retained direction rules."""
    definitions = group_by(
        (rule for registry in registries for rule in registry["source_sequences"]),
        "source_scope_id",
        "sequence_domain",
    )
    for left, right in _sequence_edges(tables):
        rules = definitions[left[:2]]
        require(
            len(rules) == 1 and rules[0]["field_name"] == "source.sequence",
            "source_sequence_registry",
            "registries.source_sequences",
        )
        ascending = rules[0]["direction"] == "ascending"
        ordered = left[2] < right[2] if ascending else left[2] > right[2]
        _edge_rule(ordered, "source_sequence_direction")


def validate_step_dependencies(snapshot: Snapshot) -> None:
    """Require forward precedence with its declared or observed reason."""
    for edge in snapshot.tables["book_step_dependencies"]:
        before = snapshot.ref("book_steps", edge, "before_step_id")
        after = snapshot.ref("book_steps", edge, "after_step_id")
        _edge_rule(before["sequence"] < after["sequence"], "precedence_forward")
        if edge["constraint_kind"] == "decision":
            declared = edge["declaration_id"] is not None
            _edge_rule(declared, "ordering_declaration")
            snapshot.declaration(
                edge,
                "declaration_id",
                "order",
                "ordering_declaration",
                "book_step_dependencies",
            )
    for left, right in _sequence_edges(snapshot.tables):
        _edge_rule(left[2] != right[2], "source_sequence_distinct")
