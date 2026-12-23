"""Canonical economic identities and the source support behind events."""

import json
from collections import defaultdict
from typing import TYPE_CHECKING

from jbt.contracts.primitives import ContractError, compact_json, present
from jbt.contracts.tables.snapshot import Snapshot, in_table
from jbt.domain.identity import (
    AcquiredAnchor,
    AuthoredAnchor,
    Occurrence,
    SourceKeyAnchor,
    event_id,
)
from jbt.domain.ids import EntityId, SemanticKey

if TYPE_CHECKING:
    from jbt.contracts.catalog import Row

_SOURCE_KEY_ARITY = 4
_TARGETS = {"transaction": "transactions", "corporate_action": "corporate_actions"}

_identity_rule = in_table("economic_identities")
_support_rule = in_table("event_support")
_source_rule = in_table("source_records")
_event_rule = in_table("transactions")

type SourceKeys = dict[tuple[str, ...], set[str]]


def _source_key_fields(row: Row) -> list[str]:
    try:
        fields = json.loads(row["anchor_id"])
    except json.JSONDecodeError as error:
        msg = "source_key_anchor_encoding"
        raise ContractError(msg, "economic_identities") from error
    _identity_rule(
        isinstance(fields, list)
        and len(fields) == _SOURCE_KEY_ARITY
        and all(isinstance(value, str) and value for value in fields)
        and compact_json(fields) == row["anchor_id"],
        "source_key_anchor_encoding",
    )
    return fields


def _source_key_index(snapshot: Snapshot) -> SourceKeys:
    keys = defaultdict(set)
    for source in snapshot.tables["source_records"]:
        keyless = source["source_key_domain"] is None
        _source_rule(keyless == (source["source_key"] is None), "source_key_pair")
        if not keyless:
            key = (
                source["entity_id"],
                source["source_scope_id"],
                source["source_section"],
                source["source_key_domain"],
                source["source_key"],
            )
            keys[key].add(source["source_record_id"])
    return keys


def validate_identities(snapshot: Snapshot) -> None:
    """Require each identity to be anchored and canonically derived."""
    rows = snapshot.tables["economic_identities"]
    keyed = any(row["anchor_kind"] == "source_key" for row in rows)
    source_keys = _source_key_index(snapshot) if keyed else {}
    for row in rows:
        _identity(snapshot, row, source_keys)


def _identity(snapshot: Snapshot, row: Row, source_keys: SourceKeys) -> None:
    target = _TARGETS[row["record_kind"]]
    _identity_rule(
        (row["entity_id"], row["record_id"]) in snapshot.indexes[target],
        "economic_identity_target",
    )
    _anchor_evidence(snapshot, row, source_keys)
    if row["record_kind"] == "transaction":
        canonical = event_id(
            EntityId(row["entity_id"]),
            Occurrence(_anchor(snapshot, row), SemanticKey(row["event_key"])),
        )
        _identity_rule(
            row["record_id"] == canonical.value, "economic_identity_canonical"
        )
    if row["decision_declaration_id"] is not None:
        snapshot.declaration(
            row,
            "decision_declaration_id",
            "identity",
            "identity_decision_kind",
            "economic_identities",
        )
    if row["identity_state"] == "retired":
        event = snapshot.ref(target, row, "record_id")
        if target == "corporate_actions":
            event = snapshot.ref("transactions", event, "txn_id")
        _identity_rule(event["event_state"] == "retracted", "retired_event")


def _anchor_evidence(snapshot: Snapshot, row: Row, source_keys: SourceKeys) -> None:
    match row["anchor_kind"]:
        case "source_record":
            records = snapshot.indexes["source_records"]
            found = (row["entity_id"], row["anchor_id"]) in records
        case "source_key":
            found = (row["entity_id"], *_source_key_fields(row)) in source_keys
        case _:
            found = any(
                declaration["entity_id"] == row["entity_id"]
                and declaration["declaration_key"] == row["anchor_id"]
                for declaration in snapshot.tables["declarations"]
            )
    _identity_rule(found, "identity_anchor")


def _anchor(
    snapshot: Snapshot, row: Row
) -> AcquiredAnchor | SourceKeyAnchor | AuthoredAnchor:
    match row["anchor_kind"]:
        case "source_record":
            source = snapshot.ref("source_records", row, "anchor_id")
            return AcquiredAnchor(
                source["source_blob_digest"],
                SemanticKey(source["source_scope_id"]),
                SemanticKey(source["source_section"]),
                SemanticKey(source["record_locator"]),
            )
        case "source_key":
            fields = _source_key_fields(row)
            return SourceKeyAnchor(*(SemanticKey(value) for value in fields))
        case _:
            return AuthoredAnchor(SemanticKey(row["anchor_id"]))


def validate_event_support(snapshot: Snapshot) -> None:
    """Require acquired events to be supported by their anchoring evidence."""
    source_keys = _source_key_index(snapshot)
    identities = snapshot.indexes["economic_identities"]
    for event in snapshot.tables["transactions"]:
        key = (event["entity_id"], "transaction", event["txn_id"])
        _event_rule(key in identities, "economic_identity_required")
    support = defaultdict(list)
    for row in snapshot.tables["event_support"]:
        key = (row["entity_id"], "transaction", row["txn_id"])
        identity = present(
            identities.get(key), "event_support_identity", "event_support"
        )
        _support_rule(
            identity["identity_state"] == "active", "event_support_active_identity"
        )
        event = snapshot.ref("transactions", row, "txn_id")
        _support_rule(
            event["event_state"] != "retracted" or row["support_kind"] == "replaced",
            "event_support_retracted",
        )
        _support_rule(
            identity["anchor_kind"] != "declaration", "event_support_acquired"
        )
        support[key].append(row)
    for row in snapshot.tables["economic_identities"]:
        if (
            row["record_kind"] == "transaction"
            and row["anchor_kind"] != "declaration"
            and row["identity_state"] != "retired"
        ):
            members = support[(row["entity_id"], "transaction", row["record_id"])]
            _supported(snapshot, row, members, source_keys)


def _supported(
    snapshot: Snapshot, row: Row, members: list[Row], source_keys: SourceKeys
) -> None:
    _support_rule(bool(members), "event_support_required")
    anchors = (
        {row["anchor_id"]}
        if row["anchor_kind"] == "source_record"
        else source_keys[(row["entity_id"], *_source_key_fields(row))]
    )
    _support_rule(
        any(
            member["source_record_id"] in anchors
            and member["event_key"] == row["event_key"]
            for member in members
        ),
        "event_support_anchor",
    )
    event = snapshot.ref("transactions", row, "record_id")
    if event["event_state"] != "retracted":
        selected = any(member["support_kind"] == "selected" for member in members)
        _support_rule(selected, "event_support_selected")
