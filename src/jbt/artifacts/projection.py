"""Catalog-aware physical rows and generic field provenance."""

import json
from collections.abc import Mapping
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING, TypeIs

from jbt.artifacts.integrity import byte_digest
from jbt.contracts.catalog import tabular_schema
from jbt.contracts.primitives import ContractError, require
from jbt.domain.canonical import encode_json
from jbt.domain.ids import EntityId, RecordId, SemanticKey
from jbt.domain.numbers import ExactDecimal

type Evidence = tuple[str, str, str, str | None]

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence


def _single_evidence(value: Evidence | tuple[Evidence, ...]) -> TypeIs[Evidence]:
    return bool(value) and isinstance(value[0], str)


def capitalized_postings(
    allocations: Iterable[Mapping[str, object]],
) -> frozenset[object]:
    """Identify fee postings wholly included in carrying cost."""
    capitalized, other = set(), set()
    for allocation in allocations:
        posting = allocation["fee_posting_id"]
        if posting is not None:
            target = capitalized if allocation["treatment"] == "capitalized" else other
            target.add(posting)
    return frozenset(capitalized - other)


def projected_amount(row: Mapping[str, object]) -> ExactDecimal:
    """Read a required amount from its three physical columns."""
    coefficient = row["amount_coefficient"]
    scale, source_scale = row["amount_scale"], row["amount_source_scale"]
    if (
        not isinstance(coefficient, str)
        or type(scale) is not int
        or (source_scale is not None and type(source_scale) is not int)
    ):
        code = "numeric_group"
        raise ContractError(code, "amount")
    return ExactDecimal(coefficient, scale, source_scale)


def projection_key(*parts: object) -> str:
    """Hash a structured grain without ambiguous textual concatenation."""
    return byte_digest(encode_json(list(parts), integer_strings=False))


def _stored(value: object) -> object:
    """Render typed identities, enumerations and dates as their stored text."""
    match value:
        case SemanticKey() | RecordId() | EntityId() | StrEnum():
            return value.value
        case date():
            return value.isoformat()
    return value


def model_balance_assertions(
    tables: Mapping[str, Sequence[Mapping[str, object]]],
) -> Iterator[Mapping[str, object]]:
    """Keep evidence-only source points out of one entity's assertions."""
    excluded = {
        projection_key("assertion", row["source_record_id"])
        for row in tables.get("source_records", ())
        if row["model_eligible"] is False
    }
    for row in tables.get("balance_assertions", ()):
        if row["assertion_set_id"] not in excluded:
            yield row


def unknown_openings(
    tables: Mapping[str, Sequence[Mapping[str, object]]],
) -> frozenset[object]:
    """Positions of adopted accounts that no opening point seeds.

    Their quantities are unknown, not zero. Transit starts empty.
    """
    adopted = {
        json.loads(str(row["payload_json"]))["account_id"]
        for row in tables.get("declarations", ())
        if row["declaration_kind"] == "account_adoption"
    }
    if not adopted:
        return frozenset()
    openings = {
        row["txn_id"]
        for row in tables.get("transactions", ())
        if row["event_kind"] == "opening"
    }
    seeded = {
        row["position_id"]
        for row in tables.get("postings", ())
        if row["txn_id"] in openings
    }
    return frozenset(
        row["position_id"]
        for row in tables.get("positions", ())
        if row["account_id"] in adopted
        and row["purpose"] != "in_transit"
        and row["position_id"] not in seeded
    )


class Rows:
    """Fill nullable cells only; required fields remain explicit."""

    def __init__(self, entity_id: str) -> None:
        """Capture one entity and the canonical physical catalog."""
        self.entity = entity_id
        self.specs = {item["name"]: item for item in tabular_schema()["tables"]}
        self.tables: dict[str, list[dict[str, object]]] = {
            name: [] for name in self.specs if name != "build"
        }

    def add(
        self,
        table: str,
        fields: Mapping[str, object],
        *,
        evidence: Evidence
        | tuple[Evidence, ...]
        | Mapping[str, tuple[Evidence, ...]]
        | None,
    ) -> dict[str, object]:
        """Expand exact decimal groups and record non-null field provenance.

        Identities, enumerations and dates are stored as their text.
        """
        spec = self.specs[table]
        logical = {
            name: _stored(value)
            for name, value in {"entity_id": self.entity, **fields}.items()
        }
        require(
            set(logical) <= set(spec["logical_fields"]),
            "unknown_projection_field",
            table,
        )
        row: dict[str, object] = {}
        for name, encoding in spec["logical_fields"].items():
            require(
                name in logical or encoding.endswith("?"),
                "missing_projection_field",
                f"{table}.{name}",
            )
            value = logical.get(name)
            if encoding.removesuffix("?") == "decimal":
                require(
                    value is None or isinstance(value, ExactDecimal),
                    "projection_decimal",
                    table,
                )
                for suffix in ("coefficient", "scale", "source_scale"):
                    row[f"{name}_{suffix}"] = (
                        getattr(value, suffix) if value is not None else None
                    )
            else:
                row[name] = value
        self.tables[table].append(row)
        if evidence is not None:
            key = [logical[field] for field in spec["primary_key"][1:]]
            for field, value in fields.items():
                if field in spec["primary_key"] or value is None:
                    continue
                if isinstance(evidence, Mapping):
                    sources = evidence[field]
                elif _single_evidence(evidence):
                    sources = (evidence,)
                else:
                    sources = evidence
                require(bool(sources), "missing_projection_evidence", table)
                for kind, identifier, origin, derivation in sources:
                    self.add(
                        "provenance",
                        {
                            "provenance_id": projection_key(
                                table, key, field, kind, identifier
                            ),
                            "record_kind": table,
                            "record_id": encode_json(key, integer_strings=False)
                            .decode()
                            .strip(),
                            "field_name": field,
                            "value_origin": origin,
                            "evidence_kind": kind,
                            "evidence_id": identifier,
                            "derivation_id": derivation,
                        },
                        evidence=None,
                    )
        return row

    def finish(self) -> dict[str, list[dict[str, object]]]:
        """Sort each grain by its catalog key for deterministic emission."""
        for name, rows in self.tables.items():
            keys = self.specs[name]["sort_key"]
            rows.sort(
                key=lambda row: tuple((row[key] is not None, row[key]) for key in keys)
            )
        return self.tables
