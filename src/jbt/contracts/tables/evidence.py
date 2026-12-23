"""Observations, provenance edges, and required provenance coverage."""

import json
from typing import TYPE_CHECKING

from jbt.contracts.primitives import (
    ContractError,
    compact_json,
    holds_only_value,
    require,
)
from jbt.contracts.tables.snapshot import Snapshot, in_table
from jbt.domain.journal import DecisionKind

if TYPE_CHECKING:
    from jbt.contracts.catalog import Row

_EVIDENCE_TABLES = {"source_record": "source_records", "declaration": "declarations"}
_DECISION_KINDS = frozenset(DecisionKind)
_OBSERVATION_VALUES = ("decimal_value_coefficient", "text_value", "date_value")
# Fields whose presence always needs a provenance edge.
_PROVENANCE_FIELDS = {
    "transactions": (
        "event_kind event_state date_authorized date_traded date_posted "
        "date_settled date_value payee narration"
    ),
    "postings": (
        "amount posting_role leg_kind price_per_unit original_amount fx_rate_as_stated"
    ),
    "book_steps": "sequence operation_kind effective_date",
    "posting_weights": "weight_kind amount",
    "inventory_changes": (
        "change_role units_delta principal_delta "
        "capitalized_fee_delta expensed_fee_delta"
    ),
    "component_conversions": "source_amount target_amount rate",
    "disposals": "proceeds_total disposal_fees_total",
    "fee_allocations": "amount book_amount treatment",
    "inventory_fee_changes": "amount_delta book_amount_delta",
    "balances": "amount",
    "prices": "rate date basis",
}

_observation_rule = in_table("observations")
_provenance_rule = in_table("provenance")


def _record_ref(
    snapshot: Snapshot, row: Row, specs: dict[str, dict], location: str
) -> None:
    kind = row["record_kind"]
    referable = kind in specs and kind not in {"provenance", "build"}
    require(referable, "record_kind", location)
    try:
        key = json.loads(row["record_id"])
    except (ValueError, TypeError) as error:
        msg = "record_key_encoding"
        raise ContractError(msg, location) from error
    arity = len(specs[kind]["primary_key"]) - 1
    require(type(key) is list and len(key) == arity, "record_key_arity", location)
    require(all(type(v) in {str, int, bool} for v in key), "record_key_type", location)
    require(compact_json(key) == row["record_id"], "record_key_encoding", location)
    found = (row["entity_id"], *key) in snapshot.indexes[kind]
    require(found, "record_reference", location)


def validate_evidence(snapshot: Snapshot, specs: dict[str, dict]) -> None:
    """Require observations and provenance to cite existing records."""
    for row in snapshot.tables["observations"]:
        _record_ref(snapshot, row, specs, "observations")
        unsourced = row["source_record_id"] is None
        _observation_rule(
            unsourced != (row["declaration_id"] is None), "observation_evidence"
        )
        _observation_rule(
            holds_only_value(row, _OBSERVATION_VALUES, row["value_type"]),
            "observation_value",
        )
        if row["observation_kind"] == "source_status":
            _observation_rule(
                row["field_name"] == "source.status" and row["value_type"] == "text",
                "source_status",
            )
    for row in snapshot.tables["provenance"]:
        _provenance(snapshot, row, specs)


def _provenance(snapshot: Snapshot, row: Row, specs: dict[str, dict]) -> None:
    _record_ref(snapshot, row, specs, "provenance")
    logical = specs[row["record_kind"]]["logical_fields"]
    _provenance_rule(row["field_name"] in logical, "provenance_field")
    evidence = snapshot.indexes[_EVIDENCE_TABLES[row["evidence_kind"]]]
    cited = (row["entity_id"], row["evidence_id"]) in evidence
    _provenance_rule(cited, "provenance_evidence")
    if row["value_origin"] in {"rule", "booking", "action"}:
        _provenance_rule(row["derivation_id"] is not None, "provenance_derivation")
    if row["value_origin"] == "correction":
        declared = row["evidence_kind"] == "declaration"
        _provenance_rule(declared, "correction_evidence")
        decision = snapshot.ref("declarations", row, "evidence_id")
        _provenance_rule(
            decision["declaration_kind"] in _DECISION_KINDS, "correction_evidence"
        )


def validate_provenance_coverage(snapshot: Snapshot, specs: dict[str, dict]) -> None:
    """Require provenance for every stated financial field."""
    covered = {
        (row["entity_id"], row["record_kind"], row["record_id"], row["field_name"])
        for row in snapshot.tables["provenance"]
    }
    for table, required in _PROVENANCE_FIELDS.items():
        key_fields = specs[table]["primary_key"][1:]
        for row in snapshot.tables[table]:
            if table == "transactions" and row["event_state"] != "recognized":
                continue
            record_id = compact_json([row[field] for field in key_fields])
            for field in required.split():
                physical = field if field in row else f"{field}_coefficient"
                if row[physical] is not None:
                    edge = (row["entity_id"], table, record_id, field)
                    require(
                        edge in covered,
                        "provenance_completeness",
                        f"{table}.{field}",
                    )
