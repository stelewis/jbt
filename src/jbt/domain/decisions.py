"""Typed decisions pinned to retained native review evidence."""

# ruff: noqa: D105

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from jbt.domain.assignments import (
    EVENT_ASSIGNMENTS,
    LEG_ASSIGNMENTS,
    Assignment,
    assignment_field,
)
from jbt.domain.errors import DecisionError
from jbt.domain.fields import (
    digest_text,
    exact_items,
    exact_type,
    require,
    sorted_unique,
)
from jbt.domain.guards import GuardReference
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.journal import DecisionKind
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import FactKind

_MIN_SPLIT_CHILDREN = 2


def _digest_set(values: tuple[str, ...], items: str, location: str) -> None:
    exact_items(values, (str,), items)
    require(bool(values), location, "nonempty_required")
    for value in values:
        digest_text(value, location)
    sorted_unique(values, str.encode, location)


def _records(entity: EntityId, records: tuple[RecordId, ...], location: str) -> None:
    exact_items(records, (RecordId,), location)
    require(bool(records), location, "nonempty_required")
    for record in records:
        record.require(entity=entity, kind=RecordKind.SOURCE_RECORD)
    sorted_unique(records, lambda record: record.value.encode(), location)


@dataclass(frozen=True, slots=True)
class ReviewBasisRef:
    """Seals for the reviewed attempt and immutable expected basis."""

    attempt_digest: str
    basis_digest: str

    def __post_init__(self) -> None:
        digest_text(self.attempt_digest, "review_basis_ref.attempt_digest")
        digest_text(self.basis_digest, "review_basis_ref.basis_digest")


@dataclass(frozen=True, slots=True)
class EventReviewRef:
    """An entity-qualified EVENT guard address."""

    event: RecordId

    def __post_init__(self) -> None:
        exact_type(self.event, (RecordId,), "event_review_ref")
        self.event.require(entity=self.event.entity, kind=RecordKind.EVENT)

    @property
    def guard_reference(self) -> GuardReference:
        """Use the native EVENT guard table, not a financial projection."""
        return GuardReference(
            self.event.entity, SemanticKey("review_events"), (self.event.value,)
        )


@dataclass(frozen=True, slots=True)
class LegReviewRef:
    """An entity-qualified LEG guard address."""

    leg: RecordId

    def __post_init__(self) -> None:
        exact_type(self.leg, (RecordId,), "leg_review_ref")
        self.leg.require(entity=self.leg.entity, kind=RecordKind.LEG)

    @property
    def guard_reference(self) -> GuardReference:
        """Use the native LEG guard table, not a financial projection."""
        return GuardReference(
            self.leg.entity, SemanticKey("review_legs"), (self.leg.value,)
        )


def _common(entity: EntityId, review: ReviewBasisRef, location: str) -> None:
    exact_type(entity, (EntityId,), f"{location}.entity")
    exact_type(review, (ReviewBasisRef,), f"{location}.review")


def _same_entity(
    entity: EntityId, reference: EventReviewRef | LegReviewRef, location: str
) -> None:
    require(
        reference.guard_reference.entity == entity, location, "same_entity_required"
    )


def _target(
    entity: EntityId, target: EventReviewRef | LegReviewRef, location: str
) -> None:
    exact_type(target, (EventReviewRef, LegReviewRef), location)
    _same_entity(entity, target, location)


@dataclass(frozen=True, slots=True)
class AssignBody:
    """Target-specific ordered field changes, never arbitrary paths."""

    entity: EntityId
    review: ReviewBasisRef
    target: EventReviewRef | LegReviewRef
    assignments: tuple[Assignment, ...]

    def __post_init__(self) -> None:
        _common(self.entity, self.review, "assign_body")
        _target(self.entity, self.target, "assign_body.target")
        expected = (
            EVENT_ASSIGNMENTS
            if type(self.target) is EventReviewRef
            else LEG_ASSIGNMENTS
        )
        exact_items(self.assignments, expected, "assign_body.assignments")
        require(bool(self.assignments), "assign_body.assignments", "nonempty_required")
        sorted_unique(
            self.assignments,
            lambda item: assignment_field(item).encode(),
            "assign_body.assignments",
        )


@dataclass(frozen=True, slots=True)
class SplitChild:
    """Authored exact amount retaining stated precision."""

    child_key: SemanticKey
    amount: ExactDecimal

    def __post_init__(self) -> None:
        exact_type(self.child_key, (SemanticKey,), "split_child.child_key")
        exact_type(self.amount, (ExactDecimal,), "split_child.amount")


@dataclass(frozen=True, slots=True)
class SplitBody:
    """A structural split whose conservation needs retained parent facts."""

    entity: EntityId
    review: ReviewBasisRef
    parent: LegReviewRef
    children: tuple[SplitChild, ...]

    def __post_init__(self) -> None:
        _common(self.entity, self.review, "split_body")
        exact_type(self.parent, (LegReviewRef,), "split_body.parent")
        _same_entity(self.entity, self.parent, "split_body.parent")
        exact_items(self.children, (SplitChild,), "split_body.children")
        require(
            len(self.children) >= _MIN_SPLIT_CHILDREN,
            "split_body.children",
            "two_children_required",
        )
        sorted_unique(
            self.children,
            lambda child: child.child_key.value.encode(),
            "split_body.children",
        )


class IdentityMode(StrEnum):
    """Persistent key correspondence or exact occurrence reassignment."""

    KEY_FAMILY = "key_family"
    OCCURRENCE = "occurrence"


@dataclass(frozen=True, slots=True)
class IdentityBody:
    """Explicit correspondence anchored at one reviewed source occurrence."""

    entity: EntityId
    review: ReviewBasisRef
    mode: IdentityMode
    canonical: RecordId
    members: tuple[RecordId, ...]

    def __post_init__(self) -> None:
        _common(self.entity, self.review, "identity_body")
        exact_type(self.mode, (IdentityMode,), "identity_body.mode")
        exact_type(self.canonical, (RecordId,), "identity_body.canonical")
        _records(self.entity, self.members, "identity_body.members")
        require(
            self.canonical in self.members,
            "identity_body.canonical",
            "canonical_member_required",
        )


@dataclass(frozen=True, slots=True)
class StatementRevisionBody:
    """Reviewed replacement partitions one declared financial scope."""

    entity: EntityId
    review: ReviewBasisRef
    replaced: tuple[str, ...]
    replacement: tuple[str, ...]
    account: SemanticKey
    fact_kind: FactKind
    basis: SemanticKey
    start: date
    end: date

    def __post_init__(self) -> None:
        _common(self.entity, self.review, "statement_revision_body")
        for name, values in (
            ("replaced", self.replaced),
            ("replacement", self.replacement),
        ):
            _digest_set(values, f"statement_revision_body.{name}", name)
        require(
            not set(self.replaced) & set(self.replacement),
            "statement_revision_body",
            "disjoint_statements_required",
        )
        exact_type(self.account, (SemanticKey,), "statement_revision_body.account")
        exact_type(self.basis, (SemanticKey,), "statement_revision_body.basis")
        exact_type(self.fact_kind, (FactKind,), "statement_revision_body.fact_kind")
        require(
            self.fact_kind in {FactKind.MOVEMENT, FactKind.BALANCE},
            "statement_revision_body.fact_kind",
            "supported_fact_kind_required",
        )
        exact_type(self.start, (date,), "statement_revision_body.start")
        exact_type(self.end, (date,), "statement_revision_body.end")
        require(self.start < self.end, "statement_revision_body", "nonempty_period")


@dataclass(frozen=True, slots=True)
class TransferBody:
    """Explicit source position legs; conservation belongs to booking."""

    entity: EntityId
    review: ReviewBasisRef
    outgoing: tuple[RecordId, ...]
    incoming: tuple[RecordId, ...]
    commodity: SemanticKey

    def __post_init__(self) -> None:
        _common(self.entity, self.review, "transfer_body")
        exact_type(self.commodity, (SemanticKey,), "transfer_body.commodity")
        for name, records in (("outgoing", self.outgoing), ("incoming", self.incoming)):
            location = f"transfer_body.{name}"
            exact_items(records, (RecordId,), location)
            for record in records:
                record.require(entity=self.entity, kind=RecordKind.LEG)
            sorted_unique(records, lambda record: record.value.encode(), location)
        require(
            bool(self.outgoing or self.incoming), "transfer_body", "nonempty_required"
        )
        require(
            not set(self.outgoing) & set(self.incoming),
            "transfer_body",
            "disjoint_legs_required",
        )


@dataclass(frozen=True, slots=True)
class DocumentLinkBody:
    """Archive-only blob evidence attached to a native event or leg."""

    entity: EntityId
    review: ReviewBasisRef
    target: EventReviewRef | LegReviewRef
    documents: tuple[str, ...]

    def __post_init__(self) -> None:
        _common(self.entity, self.review, "document_link_body")
        _target(self.entity, self.target, "document_link_body.target")
        _digest_set(
            self.documents,
            "document_link_body.documents",
            "document_link_body.documents",
        )


@dataclass(frozen=True, slots=True)
class LifecycleLinkBody:
    """A reviewed assertion relating a failed attempt to its fee."""

    entity: EntityId
    review: ReviewBasisRef
    attempt: EventReviewRef
    fee: EventReviewRef

    def __post_init__(self) -> None:
        _common(self.entity, self.review, "lifecycle_link_body")
        for name, reference in (("attempt", self.attempt), ("fee", self.fee)):
            exact_type(reference, (EventReviewRef,), f"lifecycle_link_body.{name}")
            _same_entity(self.entity, reference, f"lifecycle_link_body.{name}")
        require(
            self.attempt != self.fee, "lifecycle_link_body", "distinct_events_required"
        )


@dataclass(frozen=True, slots=True)
class ActionSettlementBody:
    """Affirm that one retained cash posting settles an action."""

    entity: EntityId
    review: ReviewBasisRef
    action: EventReviewRef
    cash: LegReviewRef

    def __post_init__(self) -> None:
        _common(self.entity, self.review, "action_settlement_body")
        exact_type(self.action, (EventReviewRef,), "action_settlement_body.action")
        exact_type(self.cash, (LegReviewRef,), "action_settlement_body.cash")
        self.action.event.require(entity=self.entity, kind=RecordKind.EVENT)
        self.cash.leg.require(entity=self.entity, kind=RecordKind.LEG)


@dataclass(frozen=True, slots=True)
class OrderBody:
    """Precedence between two stable booking steps, never sequence ranks."""

    entity: EntityId
    review: ReviewBasisRef
    before: RecordId
    after: RecordId

    def __post_init__(self) -> None:
        _common(self.entity, self.review, "order_body")
        for step in (self.before, self.after):
            exact_type(step, (RecordId,), "order_body.step")
            step.require(entity=self.entity, kind=RecordKind.STEP)
        require(self.before != self.after, "order_body", "distinct_steps_required")


@dataclass(frozen=True, slots=True)
class LotSlice:
    """Positive units from one stable lot in a named source position."""

    position: SemanticKey
    lot: RecordId
    units: ExactDecimal

    def __post_init__(self) -> None:
        exact_type(self.position, (SemanticKey,), "lot_slice.position")
        exact_type(self.lot, (RecordId,), "lot_slice.lot")
        exact_type(self.units, (ExactDecimal,), "lot_slice.units")
        require(
            self.units.rational().numerator > 0, "lot_slice", "positive_units_required"
        )


@dataclass(frozen=True, slots=True)
class LotSelectionBody:
    """Ordered, exact slices of individual inventory for one position leg."""

    entity: EntityId
    review: ReviewBasisRef
    target: RecordId
    slices: tuple[LotSlice, ...]

    def __post_init__(self) -> None:
        _common(self.entity, self.review, "lot_selection_body")
        exact_type(self.target, (RecordId,), "lot_selection_body.target")
        self.target.require(entity=self.entity, kind=RecordKind.LEG)
        exact_items(self.slices, (LotSlice,), "lot_selection_body.slices")
        require(
            bool(self.slices)
            and len({item.lot for item in self.slices}) == len(self.slices),
            "lot_selection_body.slices",
            "distinct_lots_required",
        )
        for item in self.slices:
            item.__post_init__()
            item.lot.require(entity=self.entity, kind=RecordKind.LOT)


type StructuralBody = (
    IdentityBody
    | StatementRevisionBody
    | TransferBody
    | DocumentLinkBody
    | LifecycleLinkBody
    | ActionSettlementBody
    | OrderBody
    | LotSelectionBody
)
type Body = AssignBody | SplitBody | StructuralBody

_BODY_KINDS: dict[type, DecisionKind] = {
    AssignBody: DecisionKind.ASSIGN,
    SplitBody: DecisionKind.SPLIT,
    IdentityBody: DecisionKind.IDENTITY,
    StatementRevisionBody: DecisionKind.STATEMENT_REVISION,
    TransferBody: DecisionKind.TRANSFER,
    DocumentLinkBody: DecisionKind.LINK,
    LifecycleLinkBody: DecisionKind.LINK,
    ActionSettlementBody: DecisionKind.LINK,
    OrderBody: DecisionKind.ORDER,
    LotSelectionBody: DecisionKind.LOT_SELECTION,
}


def decision_kind(body: Body) -> DecisionKind:
    """Derive custody kind only from an exact live body type."""
    if (kind := _BODY_KINDS.get(type(body))) is None:
        raise DecisionError(constraint="closed_body_required", location="decision.body")
    return kind


def _references(
    entity: EntityId, table: str, keys: tuple[str, ...]
) -> tuple[GuardReference, ...]:
    return tuple(GuardReference(entity, SemanticKey(table), (key,)) for key in keys)


def structural_references(body: StructuralBody) -> tuple[GuardReference, ...]:
    """Bind compound review operands to the exact sealed decision body."""
    match body:
        case IdentityBody():
            references = _references(
                body.entity,
                "review_sources",
                tuple(record.value for record in body.members),
            )
        case StatementRevisionBody():
            references = _references(
                body.entity, "review_statements", (*body.replaced, *body.replacement)
            )
        case TransferBody():
            references = tuple(
                LegReviewRef(record).guard_reference
                for record in (*body.outgoing, *body.incoming)
            )
        case DocumentLinkBody():
            references = (
                body.target.guard_reference,
                *_references(body.entity, "review_documents", body.documents),
            )
        case LifecycleLinkBody():
            references = (body.attempt.guard_reference, body.fee.guard_reference)
        case ActionSettlementBody():
            references = (body.action.guard_reference, body.cash.guard_reference)
        case OrderBody():
            references = tuple(
                step_review_reference(step) for step in (body.before, body.after)
            )
        case LotSelectionBody():
            references = (lot_selection_reference(body.target),)
        case _:
            raise DecisionError(
                constraint="structural_body_required", location="decision.body"
            )
    return tuple(
        sorted(references, key=lambda reference: (reference.table.value, reference.key))
    )


def step_review_reference(step: RecordId) -> GuardReference:
    """Address a step descriptor before economic ordering."""
    return GuardReference(step.entity, SemanticKey("review_steps"), (step.value,))


def lot_selection_reference(posting: RecordId) -> GuardReference:
    """Address the inventory available to a position posting."""
    return GuardReference(
        posting.entity, SemanticKey("review_lot_selections"), (posting.value,)
    )
