"""Strict canonical wire boundary for guarded decision bodies.

Wire objects spell each body field by its name. The schema closes every
shape, so reading only has to say which operands name records and which
body, link or assignment variant a discriminator selects.
"""

from dataclasses import fields, is_dataclass
from datetime import date
from enum import Enum
from functools import partial
from typing import Any

from jsonschema import ValidationError

from jbt.artifacts.integrity import ArtifactIntegrityError, decode_document
from jbt.contracts.primitives import ContractError
from jbt.contracts.schemas.engine import validate_builtin
from jbt.contracts.schemas.journal import decision_body_schema
from jbt.domain.assignments import (
    Assignment,
    EventDateAssignment,
    EventReviewAssignment,
    EventStateAssignment,
    EventTagsAssignment,
    EventTextAssignment,
    LegCategoryAssignment,
    LegDateAssignment,
)
from jbt.domain.canonical import encode_json
from jbt.domain.decisions import (
    ActionSettlementBody,
    AssignBody,
    Body,
    DocumentLinkBody,
    EventReviewRef,
    IdentityBody,
    LegReviewRef,
    LifecycleLinkBody,
    LotSelectionBody,
    LotSlice,
    OrderBody,
    ReviewBasisRef,
    SplitBody,
    StatementRevisionBody,
    TransferBody,
    decision_kind,
)
from jbt.domain.errors import DomainError
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.domain.typed import Reader

_BODIES: dict[str, type[Body]] = {
    "assign": AssignBody,
    "split": SplitBody,
    "identity": IdentityBody,
    "statement_revision": StatementRevisionBody,
    "transfer": TransferBody,
    "order": OrderBody,
    "lot_selection": LotSelectionBody,
}
_LINKS: dict[str, type[Body]] = {
    "document": DocumentLinkBody,
    "lifecycle": LifecycleLinkBody,
    "action_settlement": ActionSettlementBody,
}
_ASSIGNMENTS: dict[str, type[Assignment]] = {
    "event_text": EventTextAssignment,
    "event_tags": EventTagsAssignment,
    "event_review": EventReviewAssignment,
    "event_state": EventStateAssignment,
    "event_date": EventDateAssignment,
    "leg_category": LegCategoryAssignment,
    "leg_date": LegDateAssignment,
}
_ASSIGNMENT_KINDS: dict[type, str] = {v: k for k, v in _ASSIGNMENTS.items()}
# Operands naming records, by kind; None marks a guarded review reference.
_REFERENCES: dict[type[Body], dict[str, RecordKind | None]] = {
    AssignBody: {"target": None},
    SplitBody: {"parent": None},
    IdentityBody: dict.fromkeys(("canonical", "members"), RecordKind.SOURCE_RECORD),
    TransferBody: dict.fromkeys(("outgoing", "incoming"), RecordKind.LEG),
    OrderBody: dict.fromkeys(("before", "after"), RecordKind.STEP),
    LotSelectionBody: {"target": RecordKind.LEG},
    DocumentLinkBody: {"target": None},
    LifecycleLinkBody: {"attempt": None, "fee": None},
    ActionSettlementBody: {"action": None, "cash": None},
}
# The wire spells these fields differently.
_NAMES: dict[type, dict[str, str]] = {
    LegCategoryAssignment: {"category": "category_id"},
    LotSlice: {"position": "position_id", "lot": "lot_id"},
}


def _reference(entity: EntityId, kind: RecordKind | None, value: Any) -> object:  # noqa: ANN401
    if kind is None:
        owner = EntityId(value["entity_id"])
        if "event_id" in value:
            event = RecordId(owner, RecordKind.EVENT, value["event_id"])
            return EventReviewRef(event)
        return LegReviewRef(RecordId(owner, RecordKind.LEG, value["leg_id"]))
    if isinstance(value, list):
        return tuple(RecordId(entity, kind, item) for item in value)
    return RecordId(entity, kind, value)


def _read_body(document: dict) -> Body:
    """Read a schema-validated document; the schema closes every variant."""
    entity = EntityId(document["entity_id"])
    review = ReviewBasisRef(**document["review"])
    variant = (
        _LINKS[document["link_kind"]]
        if document["kind"] == "link"
        else _BODIES[document["kind"]]
    )
    reader = Reader(
        scalars={
            SemanticKey: SemanticKey,
            date: date.fromisoformat,
            ExactDecimal: lambda value: ExactDecimal(**value),
            # Only lot slices nest record references.
            RecordId: partial(RecordId, entity, RecordKind.LOT),
        },
        enclosing={},
        names=_NAMES,
    )
    given = {
        name: _reference(entity, kind, document[name])
        for name, kind in _REFERENCES.get(variant, {}).items()
    }
    if variant is AssignBody:
        given["assignments"] = tuple(
            reader.read(_ASSIGNMENTS[row["kind"]], row)
            for row in document["assignments"]
        )
    return reader.read(variant, document, entity=entity, review=review, **given)


def _wire(value: object) -> object:
    match value:
        case SemanticKey() | RecordId() | EntityId() | Enum():
            return value.value
        case date():
            return value.isoformat()
        case tuple():
            return [_wire(item) for item in value]
        case EventReviewRef():
            return {
                "entity_id": value.event.entity.value,
                "event_id": value.event.value,
            }
        case LegReviewRef():
            return {"entity_id": value.leg.entity.value, "leg_id": value.leg.value}
    return _object(value) if is_dataclass(value) else value


def _object(value: Any) -> dict[str, object]:  # noqa: ANN401 - a body dataclass
    names = _NAMES.get(type(value), {})
    wire = {
        names.get(item.name, item.name): _wire(getattr(value, item.name))
        for item in fields(value)
    }
    if kind := _ASSIGNMENT_KINDS.get(type(value)):
        return {"kind": kind, **wire}
    return wire


def _write_body(body: Body) -> dict:
    kind = decision_kind(body)
    body.__post_init__()
    body.review.__post_init__()
    link = next((name for name, v in _LINKS.items() if v is type(body)), None)
    operands = _object(body)
    return {
        "schema_version": 1,
        "kind": kind.value,
        **({} if link is None else {"link_kind": link}),
        "entity_id": operands.pop("entity"),
        **operands,
    }


def _validate(document: dict[str, object]) -> None:
    try:
        validate_builtin(document, decision_body_schema)
    except ValidationError as error:
        raise ContractError(
            code="decision_body_schema", location="decision_body"
        ) from error


def encode_decision_body(body: Body) -> bytes:
    """Validate constructors and schema before sealing canonical bytes."""
    try:
        document = _write_body(body)
        _validate(document)
        return encode_json(document, integer_strings=False)
    except DomainError as error:
        raise ContractError(
            code="decision_body_domain", location=error.location
        ) from error


def decode_decision_body(payload: bytes) -> Body:
    """Reject noncanonical bytes and invalid or unsupported operations."""
    if type(payload) is not bytes:
        raise ContractError(code="decision_body_bytes", location="decision_body")
    try:
        document = decode_document(payload, "decision_body")
        _validate(document)
        if encode_json(document, integer_strings=False) != payload:
            raise ContractError(
                code="decision_body_canonical", location="decision_body"
            )
        return _read_body(document)
    except ArtifactIntegrityError as error:
        raise ContractError(
            code="decision_body_json", location="decision_body"
        ) from error
    except DomainError as error:
        raise ContractError(
            code="decision_body_domain", location=error.location
        ) from error
