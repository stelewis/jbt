"""Parse user-addressed enrichment corrections and splits."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from functools import partial
from typing import TYPE_CHECKING, ClassVar

from jbt.contracts.primitives import ContractError, require
from jbt.contracts.rules import field_registry
from jbt.contracts.values import text
from jbt.domain.assignments import (
    Assignment,
    AssignmentDateRole,
    EventDateAssignment,
    EventReviewAssignment,
    EventStateAssignment,
    EventTagsAssignment,
    EventTextAssignment,
    EventTextField,
    LegCategoryAssignment,
    LegDateAssignment,
)
from jbt.domain.decisions import (
    AssignBody,
    EventReviewRef,
    LegReviewRef,
    SplitBody,
    SplitChild,
)
from jbt.domain.errors import DomainError
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.journal import DecisionStage
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState, ReviewState
from jbt.domain.time import DateMode, LegDate
from jbt.runtime.review.boundary import ReviewTable, select_target
from jbt.runtime.review.requests import Selection

if TYPE_CHECKING:
    from jbt.domain.decisions import ReviewBasisRef
    from jbt.domain.guards import GuardTarget
    from jbt.runtime.review.boundary import Boundary


def _state[T: (ReviewState, EventState)](kind: type[T], value: str | None) -> T:
    require(value is not None, "correction_value_required", "correct")
    return kind(value)


def _tags(value: str | None) -> EventTagsAssignment:
    require(value is not None, "correction_value_required", "correct")
    tags = json.loads(text(value, "tags"))
    require(
        type(tags) is list and all(type(tag) is str for tag in tags),
        "correction_tags",
        "correct",
    )
    return EventTagsAssignment(tuple(tags))


def _leg_date(role: AssignmentDateRole, value: str | None) -> LegDateAssignment:
    mode = (
        DateMode(value)
        if value in {"inherit", "unknown"}
        else DateMode.VALUE
        if value is not None
        else DateMode.UNKNOWN
    )
    return LegDateAssignment(
        role,
        LegDate(
            mode,
            date.fromisoformat(value)
            if mode == DateMode.VALUE and value is not None
            else None,
        ),
    )


def _assignment(field: str, value: str | None) -> Assignment:
    registry = {row["field_name"]: row for row in field_registry()}
    require(
        field in registry and registry[field]["correction_allowed"],
        "correction_field_prohibited",
        "correct",
    )
    table, name = field.split(".", 1)
    dated = name.startswith("date_") and not name.endswith("_mode")
    match table, name:
        case "transactions", "payee" | "narration":
            return EventTextAssignment(EventTextField(name), value)
        case "transactions", "review_state":
            return EventReviewAssignment(_state(ReviewState, value))
        case "transactions", "event_state":
            return EventStateAssignment(_state(EventState, value))
        case "transactions", "tags":
            return _tags(value)
        case "postings", "category_id":
            return LegCategoryAssignment(
                SemanticKey(value) if value is not None else None
            )
        case "transactions", _ if dated:
            return EventDateAssignment(
                AssignmentDateRole(name.removeprefix("date_")),
                date.fromisoformat(value) if value is not None else None,
            )
        case "postings", _ if dated:
            return _leg_date(AssignmentDateRole(name.removeprefix("date_")), value)
        case _:
            code = "correction_operation_unsupported"
            raise ContractError(code, "correct")


def _split_child(value: str) -> SplitChild:
    child_key, separator, amount = value.partition("=")
    require(bool(separator), "split_child_syntax", "correct")
    return SplitChild(SemanticKey(child_key), ExactDecimal.parse(amount))


@dataclass(frozen=True, slots=True)
class CorrectionRequest:
    """One field assignment, or a split of one leg into child amounts."""

    stage: ClassVar = DecisionStage.ENRICH
    identifier: str
    field: str | None
    value: str | None
    children: tuple[str, ...]

    def resolve(self, boundary: Boundary) -> Selection:
        """Select the corrected event or leg."""
        targets = select_target(boundary.targets, self.identifier)
        require(len(targets) == 1, "correction_target_not_resolved", "correct")
        return Selection(
            targets[0], partial(self._body, targets[0], boundary.categories)
        )

    def _body(
        self,
        target: GuardTarget,
        categories: frozenset[str],
        reviewed: ReviewBasisRef,
    ) -> AssignBody | SplitBody:
        entity = target.reference.entity
        identifier = str(target.reference.key[0])
        table = target.reference.table.value
        require(
            table in {ReviewTable.EVENTS, ReviewTable.LEGS},
            "correction_target_kind",
            "correct",
        )
        is_leg = table == ReviewTable.LEGS
        reference = (
            LegReviewRef(RecordId(entity, RecordKind.LEG, identifier))
            if is_leg
            else EventReviewRef(RecordId(entity, RecordKind.EVENT, identifier))
        )
        if self.children:
            if not isinstance(reference, LegReviewRef) or self.field is not None:
                code = "split_leg_required"
                raise ContractError(code, "correct")
            children = sorted(
                map(_split_child, self.children),
                key=lambda child: child.child_key.value,
            )
            return SplitBody(entity, reviewed, reference, tuple(children))
        field = text(self.field, "assignment_field")
        try:
            assignment = _assignment(field, self.value)
        except (ValueError, RecursionError) as error:
            if isinstance(error, DomainError | ContractError):
                raise
            code = "correction_value_invalid"
            raise ContractError(code, "correct") from error
        require(
            field.startswith("postings." if is_leg else "transactions."),
            "assignment_target_kind",
            "correct",
        )
        if (
            isinstance(assignment, LegCategoryAssignment)
            and assignment.category is not None
        ):
            require(
                assignment.category.value in categories,
                "category_not_registered",
                "correct",
            )
        return AssignBody(entity, reviewed, reference, (assignment,))
