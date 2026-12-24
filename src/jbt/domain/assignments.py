"""Typed field edits shared by standing rules and reviewed corrections."""

# ruff: noqa: D105

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from itertools import pairwise
from typing import TYPE_CHECKING

from jbt.domain.errors import DecisionError
from jbt.domain.ids import SemanticKey
from jbt.domain.quantity import EventState, ReviewState
from jbt.domain.time import LegDate

if TYPE_CHECKING:
    from collections.abc import Callable


def _require(valid: bool, location: str, constraint: str) -> None:  # noqa: FBT001
    if not valid:
        raise DecisionError(constraint=constraint, location=location)


def _exact_type(value: object, expected: tuple[type, ...], location: str) -> None:
    _require(type(value) in expected, location, "exact_type_required")


def _exact_items[T](
    values: tuple[T, ...], expected: tuple[type, ...], location: str
) -> None:
    _exact_type(values, (tuple,), location)
    for value in values:
        _exact_type(value, expected, location)


def _sorted_unique[T](
    values: tuple[T, ...], key: Callable[[T], bytes], location: str
) -> None:
    _require(
        all(left < right for left, right in pairwise(map(key, values))),
        location,
        "sorted_unique_required",
    )


def _utf8_text(value: str, location: str) -> None:
    _exact_type(value, (str,), location)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise DecisionError(constraint="utf8_required", location=location) from error


class EventTextField(StrEnum):
    """Closed descriptive fields assignable to an event."""

    PAYEE = "payee"
    NARRATION = "narration"


class AssignmentDateRole(StrEnum):
    """Civil-date roles, without inheritance between roles."""

    AUTHORIZED = "authorized"
    TRADED = "traded"
    POSTED = "posted"
    SETTLED = "settled"
    VALUE = "value"


@dataclass(frozen=True, slots=True)
class EventTextAssignment:
    """Exact UTF-8 text or explicit absence; no key normalization."""

    field: EventTextField
    value: str | None

    def __post_init__(self) -> None:
        _exact_type(self.field, (EventTextField,), "event_text_assignment.field")
        if self.value is not None:
            _utf8_text(self.value, "event_text_assignment.value")


@dataclass(frozen=True, slots=True)
class EventTagsAssignment:
    """An immutable UTF-8-sorted unique set, including empty text."""

    tags: tuple[str, ...]

    def __post_init__(self) -> None:
        _exact_items(self.tags, (str,), "event_tags_assignment.tags")
        for tag in self.tags:
            _utf8_text(tag, "event_tags_assignment.tags")
        _sorted_unique(self.tags, str.encode, "event_tags_assignment.tags")


@dataclass(frozen=True, slots=True)
class EventReviewAssignment:
    """Review disposition independent of economic participation."""

    state: ReviewState

    def __post_init__(self) -> None:
        _exact_type(self.state, (ReviewState,), "event_review_assignment.state")


@dataclass(frozen=True, slots=True)
class EventStateAssignment:
    """Reviewed cancellation cannot create source recognition or revision."""

    state: EventState

    def __post_init__(self) -> None:
        _exact_type(self.state, (EventState,), "event_state_assignment.state")
        _require(
            self.state == EventState.CANCELLED,
            "event_state_assignment.state",
            "cancellation_only",
        )


@dataclass(frozen=True, slots=True)
class EventDateAssignment:
    """An exact civil date or explicit absence, never a datetime."""

    role: AssignmentDateRole
    value: date | None

    def __post_init__(self) -> None:
        _exact_type(self.role, (AssignmentDateRole,), "event_date_assignment.role")
        if self.value is not None:
            _exact_type(self.value, (date,), "event_date_assignment.value")


@dataclass(frozen=True, slots=True)
class LegCategoryAssignment:
    """An entity-local category key or explicit absence."""

    category: SemanticKey | None

    def __post_init__(self) -> None:
        if self.category is not None:
            _exact_type(
                self.category, (SemanticKey,), "leg_category_assignment.category"
            )


@dataclass(frozen=True, slots=True)
class LegDateAssignment:
    """An explicit posting date mode, distinct from nullable event dates."""

    role: AssignmentDateRole
    date: LegDate

    def __post_init__(self) -> None:
        _exact_type(self.role, (AssignmentDateRole,), "leg_date_assignment.role")
        _exact_type(self.date, (LegDate,), "leg_date_assignment.date")


type Assignment = (
    EventTextAssignment
    | EventTagsAssignment
    | EventReviewAssignment
    | EventStateAssignment
    | EventDateAssignment
    | LegCategoryAssignment
    | LegDateAssignment
)

EVENT_ASSIGNMENTS = (
    EventTextAssignment,
    EventTagsAssignment,
    EventReviewAssignment,
    EventStateAssignment,
    EventDateAssignment,
)
LEG_ASSIGNMENTS = (LegCategoryAssignment, LegDateAssignment)


def assignment_field(assignment: Assignment) -> str:
    """Derive the semantic field from the closed assignment operation."""
    _exact_type(assignment, (*EVENT_ASSIGNMENTS, *LEG_ASSIGNMENTS), "assignment")
    match assignment:
        case EventTextAssignment():
            return assignment.field.value
        case EventTagsAssignment():
            return "tags"
        case EventReviewAssignment():
            return "review_state"
        case EventStateAssignment():
            return "event_state"
        case EventDateAssignment() | LegDateAssignment():
            return f"{assignment.role.value}_date"
        case LegCategoryAssignment():
            return "category_id"
