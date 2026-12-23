"""Wire form of reviewed guard targets, sealed bases and receipt boundaries."""

# Exception arguments are stable codes, not formatted messages.
# ruff: noqa: EM101
from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

from jbt.artifacts.documents import narrow
from jbt.artifacts.integrity import decode_document
from jbt.contracts.primitives import ContractError, require
from jbt.domain.canonical import encode_json
from jbt.domain.guards import (
    FieldKind,
    GuardField,
    GuardReference,
    GuardTarget,
)
from jbt.domain.ids import EntityId, SemanticKey
from jbt.domain.review import compound_candidates

if TYPE_CHECKING:
    from collections.abc import Sequence

_BASIS_SCHEMA_VERSION = 2
_FIELD_KINDS: dict[str, FieldKind] = {
    "string": "string",
    "integer": "integer",
    "boolean": "boolean",
    "date": "date",
    "list": "list",
}


def _record(value: object, code: str, location: str) -> dict[str, object]:
    record = narrow(value, dict, code, location)
    require(all(type(key) is str for key in record), code, location)
    return record


def _document(value: object) -> dict[str, object]:
    return _record(value, "review_object", "review")


def _text(value: object, location: str) -> str:
    return narrow(value, str, "review_text", location)


def write_target(target: GuardTarget) -> dict[str, object]:
    """Retain explicit schema types, identity, activity and physical values."""
    return {
        "entity_id": target.reference.entity.value,
        "table": target.reference.table.value,
        "key": list(target.reference.key),
        "active": target.active,
        "fields": [
            {
                "name": field.name,
                "kind": field.kind,
                "nullable": field.nullable,
                "value": field.json_value(),
            }
            for field in target.fields
        ],
    }


def _field(value: dict[str, object]) -> GuardField:
    require(
        set(value) == {"name", "kind", "nullable", "value"},
        "basis_field_schema",
        "basis",
    )
    kind = _text(value["kind"], "kind")
    require(kind in _FIELD_KINDS, "basis_field_schema", "basis")
    nullable = narrow(value["nullable"], bool, "basis_field_schema", "basis")
    item = value["value"]
    if kind == "list":
        item = tuple(
            _text(part, "basis.field")
            for part in narrow(item, list, "basis_field_value", "basis")
        )
    elif kind == "date" and item is not None:
        try:
            item = date.fromisoformat(_text(item, "date"))
        except ValueError as error:
            raise ContractError("basis_field_value", "basis") from error
    if item is not None and not isinstance(item, str | int | bool | date | tuple):
        raise ContractError("basis_field_value", "basis")
    try:
        return GuardField(
            _text(value["name"], "name"), _FIELD_KINDS[kind], nullable, item
        )
    except ValueError as error:
        raise ContractError("basis_field_value", "basis") from error


def _reference(entity: object, table: object, key: Sequence[object]) -> GuardReference:
    return GuardReference(
        EntityId(_text(entity, "entity")),
        SemanticKey(_text(table, "table")),
        tuple(_text(part, "key") for part in key),
    )


def read_target(value: object) -> GuardTarget:
    """Decode a closed guard wire; the model owns profile completeness."""
    record = _document(value)
    require(
        set(record) == {"entity_id", "table", "key", "active", "fields"},
        "basis_target_schema",
        "basis",
    )
    key = narrow(record["key"], list, "basis_target_schema", "basis")
    active = narrow(record["active"], bool, "basis_target_schema", "basis")
    require(len(key) == 1, "basis_target_schema", "basis")
    fields = narrow(record["fields"], list, "basis_fields", "basis")
    return GuardTarget(
        _reference(record["entity_id"], record["table"], key),
        tuple(_field(_document(item)) for item in fields),
        active,
    )


def encode_basis(target: GuardTarget) -> bytes:
    """Seal the reviewed target a decision is expected to apply to."""
    return encode_json(
        {"schema_version": _BASIS_SCHEMA_VERSION, "target": write_target(target)},
        integer_strings=False,
    )


def decode_basis(payload: bytes) -> GuardTarget:
    """Read a retained basis, rejecting other schema versions."""
    basis = decode_document(payload, "basis")
    require(
        set(basis) == {"schema_version", "target"}
        and type(basis["schema_version"]) is int
        and basis["schema_version"] == _BASIS_SCHEMA_VERSION,
        "decision_basis_schema",
        "journal",
    )
    return read_target(basis["target"])


def _restored_change(
    value: object, inventory: dict[GuardReference, tuple[GuardTarget, ...]]
) -> tuple[GuardReference, tuple[GuardTarget, ...]]:
    change = _document(value)
    address = change["key"]
    candidates = change["candidates"]
    if (
        set(change) != {"entity_id", "table", "key", "candidates"}
        or type(address) is not list
        or len(address) != 1
        or type(candidates) is not list
    ):
        raise ContractError("review_boundary_schema", "review")
    reference = _reference(change["entity_id"], change["table"], address)
    restored = tuple(read_target(target) for target in candidates)
    require(
        all(target.reference == reference for target in restored)
        and restored != inventory.get(reference, ()),
        "review_boundary_change",
        "review",
    )
    return reference, restored


def _undo(
    receipt: dict[str, object],
    inventory: dict[GuardReference, tuple[GuardTarget, ...]],
) -> None:
    """Restore one decision's pre-entry state and check its receipt."""
    changes = narrow(receipt["restore"], list, "review_boundary_schema", "review")
    references: set[GuardReference] = set()
    for value in changes:
        reference, restored = _restored_change(value, inventory)
        require(reference not in references, "review_boundary_change", "review")
        references.add(reference)
        if restored:
            inventory[reference] = restored
        else:
            inventory.pop(reference, None)
    expected = read_target(receipt["expected"])
    candidates = receipt["candidates"]
    observed = (
        compound_candidates(expected, _targets(inventory))
        if expected.reference.table.value == "review_merge"
        else inventory.get(expected.reference, ())
    )
    require(
        type(candidates) is list
        and tuple(read_target(target) for target in candidates) == observed,
        "review_boundary_receipt",
        "review",
    )


def _targets(
    inventory: dict[GuardReference, tuple[GuardTarget, ...]],
) -> tuple[GuardTarget, ...]:
    return tuple(target for group in inventory.values() for target in group)


def review_boundary(value: object, key: str | None) -> tuple[GuardTarget, ...]:
    """Reconstruct reviewed pre-entry state from one tail and reverse changes."""
    review = _document(value)
    tail = review["tail"]
    receipts = review["receipts"]
    if type(tail) is not list or type(receipts) is not list:
        raise ContractError("review_boundary_schema", "review")
    inventory: dict[GuardReference, tuple[GuardTarget, ...]] = {}
    for item in tail:
        target = read_target(item)
        inventory[target.reference] = (*inventory.get(target.reference, ()), target)
    result = _targets(inventory)
    found = key is None
    keys: set[str] = set()
    for item in reversed(receipts):
        receipt = _document(item)
        decision_key = _text(receipt["decision_key"], "decision_key")
        require(decision_key not in keys, "review_boundary_duplicate", "review")
        keys.add(decision_key)
        _undo(receipt, inventory)
        if decision_key == key:
            found = True
            result = _targets(inventory)
    require(found, "review_boundary_missing", "review")
    return result
