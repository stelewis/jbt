"""User-addressed structural decisions, resolved against reviewed targets."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, ClassVar

from jbt.contracts.primitives import require
from jbt.domain.decisions import (
    ActionSettlementBody,
    DocumentLinkBody,
    EventReviewRef,
    IdentityBody,
    LegReviewRef,
    LifecycleLinkBody,
    LotSelectionBody,
    LotSlice,
    OrderBody,
    StatementRevisionBody,
    TransferBody,
)
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.journal import DecisionStage
from jbt.domain.numbers import ExactDecimal
from jbt.domain.review import compound_target
from jbt.runtime.review.boundary import ReviewTable
from jbt.runtime.review.identity import identity_operand, source_claims

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import date

    from jbt.domain.decisions import (
        Body,
        IdentityMode,
        ReviewBasisRef,
        StructuralBody,
    )
    from jbt.domain.guards import GuardTarget
    from jbt.domain.ids import EntityId
    from jbt.domain.quantity import FactKind
    from jbt.runtime.review.boundary import Boundary


@dataclass(frozen=True, slots=True)
class Selection:
    """The guarded target and the body it seals once reviewed."""

    target: GuardTarget
    body: Callable[[ReviewBasisRef], Body]


def _selection(
    operands: tuple[GuardTarget, ...],
    body: Callable[[EntityId, ReviewBasisRef], StructuralBody],
) -> Selection:
    require(bool(operands), "decision_operands_required", "decide")
    target = compound_target(operands)
    return Selection(target, partial(body, target.reference.entity))


def _record(target: GuardTarget, kind: RecordKind) -> RecordId:
    return RecordId(target.reference.entity, kind, str(target.reference.key[0]))


def _records(
    targets: tuple[GuardTarget, ...], kind: RecordKind
) -> tuple[RecordId, ...]:
    return tuple(
        sorted(
            (_record(target, kind) for target in targets),
            key=lambda record: record.value,
        )
    )


def _keys(targets: tuple[GuardTarget, ...]) -> tuple[str, ...]:
    return tuple(sorted(str(target.reference.key[0]) for target in targets))


@dataclass(frozen=True, slots=True)
class IdentityRequest:
    """Source record or transaction IDs whose correspondence is asserted.

    A transaction ID names every source record claiming that transaction.
    """

    stage: ClassVar = DecisionStage.MERGE
    mode: IdentityMode
    canonical: str
    members: tuple[str, ...]

    def resolve(self, boundary: Boundary) -> Selection:
        """Expand operands to source records; the canonical one anchors."""
        require(
            len(self.members) == len(set(self.members)),
            "duplicate_decision_member",
            "decide",
        )
        claims = source_claims(boundary.targets)
        operands = {
            identifier: identity_operand(claims, identifier)
            for identifier in sorted({self.canonical, *self.members})
        }
        # Records named directly stay as given, so a repeat is rejected.
        direct = [
            operand.records[0]
            for operand in operands.values()
            if not operand.names_transaction
        ]
        expanded = {
            record
            for operand in operands.values()
            if operand.names_transaction
            for record in operand.records
        }
        targets = tuple(
            boundary.operand(record, ReviewTable.SOURCES)
            for record in (*direct, *sorted(expanded.difference(direct)))
        )
        canonical = operands[self.canonical].records[0]
        return _selection(
            targets,
            lambda entity, review: IdentityBody(
                entity,
                review,
                self.mode,
                RecordId(entity, RecordKind.SOURCE_RECORD, canonical),
                _records(targets, RecordKind.SOURCE_RECORD),
            ),
        )


@dataclass(frozen=True, slots=True)
class RevisionRequest:
    """A requested scoped replacement of retained statement evidence."""

    stage: ClassVar = DecisionStage.MERGE
    replaced: tuple[str, ...]
    replacement: tuple[str, ...]
    account: str
    fact_kind: FactKind
    basis: str
    start: date
    end: date

    def resolve(self, boundary: Boundary) -> Selection:
        """Select the replaced and replacement statements."""
        replaced, replacement = (
            tuple(
                boundary.operand(value, ReviewTable.STATEMENTS) for value in identifiers
            )
            for identifiers in (self.replaced, self.replacement)
        )
        return _selection(
            (*replaced, *replacement),
            lambda entity, review: StatementRevisionBody(
                entity,
                review,
                _keys(replaced),
                _keys(replacement),
                SemanticKey(self.account),
                self.fact_kind,
                SemanticKey(self.basis),
                self.start,
                self.end,
            ),
        )


@dataclass(frozen=True, slots=True)
class TransferRequest:
    """Explicit outgoing and incoming source leg addresses."""

    stage: ClassVar = DecisionStage.LINK
    outgoing: tuple[str, ...]
    incoming: tuple[str, ...]
    commodity: str

    def resolve(self, boundary: Boundary) -> Selection:
        """Select the legs moving out of and into accounts."""
        outgoing, incoming = (
            tuple(boundary.operand(value, ReviewTable.LEGS) for value in identifiers)
            for identifiers in (self.outgoing, self.incoming)
        )
        return _selection(
            (*outgoing, *incoming),
            lambda entity, review: TransferBody(
                entity,
                review,
                _records(outgoing, RecordKind.LEG),
                _records(incoming, RecordKind.LEG),
                SemanticKey(self.commodity),
            ),
        )


def _require_archive_only(target: GuardTarget) -> None:
    fields = {field.name: field for field in target.fields}
    require(
        "archive_only" in fields
        and fields["archive_only"].kind == "boolean"
        and not fields["archive_only"].nullable
        and fields["archive_only"].value is True
        and "blob_digest" in fields
        and fields["blob_digest"].kind == "string"
        and not fields["blob_digest"].nullable
        and fields["blob_digest"].value == target.reference.key[0],
        "archive_only_document_required",
        "decide",
    )


@dataclass(frozen=True, slots=True)
class DocumentLinkRequest:
    """Native target and retained archive-only blob digests."""

    stage: ClassVar = DecisionStage.LINK
    target: str
    documents: tuple[str, ...]

    def resolve(self, boundary: Boundary) -> Selection:
        """Select the event or leg and its archived evidence."""
        native = boundary.operand(self.target, ReviewTable.EVENTS, ReviewTable.LEGS)
        documents = tuple(
            boundary.operand(value, ReviewTable.DOCUMENTS) for value in self.documents
        )
        for item in documents:
            _require_archive_only(item)
        reference = (
            EventReviewRef(_record(native, RecordKind.EVENT))
            if native.reference.table.value == ReviewTable.EVENTS
            else LegReviewRef(_record(native, RecordKind.LEG))
        )
        return _selection(
            (native, *documents),
            lambda entity, review: DocumentLinkBody(
                entity, review, reference, _keys(documents)
            ),
        )


@dataclass(frozen=True, slots=True)
class LifecycleLinkRequest:
    """Explicit event addresses, without inferred failure evidence."""

    stage: ClassVar = DecisionStage.LINK
    attempt: str
    fee: str

    def resolve(self, boundary: Boundary) -> Selection:
        """Select the failed attempt and its fee."""
        attempt, fee = (
            boundary.operand(value, ReviewTable.EVENTS)
            for value in (self.attempt, self.fee)
        )
        return _selection(
            (attempt, fee),
            lambda entity, review: LifecycleLinkBody(
                entity,
                review,
                EventReviewRef(_record(attempt, RecordKind.EVENT)),
                EventReviewRef(_record(fee, RecordKind.EVENT)),
            ),
        )


@dataclass(frozen=True, slots=True)
class ActionSettlementRequest:
    """Rendered action event and settling cash posting."""

    stage: ClassVar = DecisionStage.LINK
    action: str
    cash: str

    def resolve(self, boundary: Boundary) -> Selection:
        """Select the action and the leg that settles it."""
        action = boundary.operand(self.action, ReviewTable.EVENTS)
        cash = boundary.operand(self.cash, ReviewTable.LEGS)
        return _selection(
            (action, cash),
            lambda entity, review: ActionSettlementBody(
                entity,
                review,
                EventReviewRef(_record(action, RecordKind.EVENT)),
                LegReviewRef(_record(cash, RecordKind.LEG)),
            ),
        )


@dataclass(frozen=True, slots=True)
class OrderRequest:
    """Rendered step addresses in the reviewed direction."""

    stage: ClassVar = DecisionStage.BOOK
    before: str
    after: str

    def resolve(self, boundary: Boundary) -> Selection:
        """Select the two booking steps."""
        before, after = (
            boundary.operand(value, ReviewTable.STEPS)
            for value in (self.before, self.after)
        )
        return _selection(
            (before, after),
            lambda entity, review: OrderBody(
                entity,
                review,
                _record(before, RecordKind.STEP),
                _record(after, RecordKind.STEP),
            ),
        )


@dataclass(frozen=True, slots=True)
class LotSelectionRequest:
    """Rendered posting and ordered position, lot, units operands."""

    stage: ClassVar = DecisionStage.BOOK
    target: str
    slices: tuple[tuple[str, str, str], ...]

    def resolve(self, boundary: Boundary) -> Selection:
        """Select the posting whose inventory the slices consume."""
        posting = boundary.operand(self.target, ReviewTable.LOT_SELECTIONS)
        return _selection(
            (posting,),
            lambda entity, review: LotSelectionBody(
                entity,
                review,
                _record(posting, RecordKind.LEG),
                tuple(
                    LotSlice(
                        SemanticKey(position),
                        RecordId(entity, RecordKind.LOT, lot),
                        ExactDecimal.parse(units),
                    )
                    for position, lot, units in self.slices
                ),
            ),
        )


type DecisionRequest = (
    IdentityRequest
    | RevisionRequest
    | TransferRequest
    | DocumentLinkRequest
    | LifecycleLinkRequest
    | ActionSettlementRequest
    | OrderRequest
    | LotSelectionRequest
)
