"""Standing rule declarations and the evidence of their evaluation."""

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.domain.assignments import (
    EventReviewAssignment,
    EventTagsAssignment,
    EventTextAssignment,
    LegCategoryAssignment,
)
from jbt.domain.rules import MatchValue, Predicate, RuleField
from jbt.domain.time import DATE_ROLES

if TYPE_CHECKING:
    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.model.policy import Validity

type RuleAssignment = (
    EventTextAssignment
    | EventTagsAssignment
    | EventReviewAssignment
    | LegCategoryAssignment
)

MATCH_FIELDS = frozenset(
    {
        "transactions.payee",
        "transactions.narration",
        "transactions.description_as_stated",
        "transactions.event_kind",
        "transactions.event_state",
        "transactions.review_state",
        "transactions.tags",
        "postings.amount",
        "postings.commodity_id",
        "postings.account_id",
        "postings.category_id",
        "postings.posting_role",
        *(f"transactions.date_{role}" for role in DATE_ROLES),
        *(f"postings.date_{role}" for role in DATE_ROLES),
    }
)


def assignment_value(assignment: RuleAssignment) -> tuple[RuleField, MatchValue]:
    """Use the same typed assignments as reviewed corrections."""
    match assignment:
        case EventTextAssignment():
            return RuleField(f"transactions.{assignment.field.value}"), assignment.value
        case EventTagsAssignment():
            return RuleField.TAGS, assignment.tags
        case EventReviewAssignment():
            return RuleField.REVIEW, assignment.state.value
        case LegCategoryAssignment():
            return RuleField.CATEGORY, assignment.category


@dataclass(frozen=True, slots=True)
class Rule:
    """A declaration evaluated in order against every balancing leg."""

    key: SemanticKey
    declaration: RecordId
    order: int
    validity: Validity
    predicates: tuple[Predicate, ...]
    assignments: tuple[RuleAssignment, ...]

    def __post_init__(self) -> None:
        """One rule cannot assign the same field twice."""
        fields = [assignment_value(assignment)[0] for assignment in self.assignments]
        if len(fields) != len(set(fields)):
            message = "unique_rule_assignment_fields_required"
            raise ValueError(message)


class AssignmentOutcome(StrEnum):
    """The contribution of one matching assignment."""

    APPLIED = "applied"
    SHADOWED = "shadowed"
    REDUNDANT = "redundant"


@dataclass(frozen=True, slots=True)
class PredicateResult:
    """The exact operand, observed fact and comparison used by the fold."""

    predicate: Predicate
    observed: MatchValue
    matches: bool


@dataclass(frozen=True, slots=True)
class AssignmentResult:
    """A competing assignment and whether it contributes to the result."""

    field: RuleField
    value: MatchValue
    outcome: AssignmentOutcome
    selected: bool


@dataclass(frozen=True, slots=True)
class Evaluation:
    """One rule at one native balancing-leg evaluation unit."""

    event: RecordId
    leg: RecordId
    rule: Rule
    eligible: bool
    predicates: tuple[PredicateResult, ...]
    assignments: tuple[AssignmentResult, ...]

    @property
    def matched(self) -> bool:
        """Eligibility and every predicate must hold."""
        return self.eligible and all(result.matches for result in self.predicates)
