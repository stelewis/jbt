"""Classify balancing legs against the original facts in declaration order."""

from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.domain.ids import SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import LegKind, equal
from jbt.domain.time import DATE_ROLES
from jbt.model.events import event_dates

if TYPE_CHECKING:
    from jbt.domain.quantity import ReviewState
    from jbt.model.events import Event, Leg
    from jbt.model.resolution import Resolution


class Field(StrEnum):
    """Facts available to standing rules."""

    DESCRIPTION = "description"
    PAYEE = "payee"
    NARRATION = "narration"
    KIND = "event_kind"
    STATE = "event_state"
    REVIEW = "review_state"
    POSTED = "date_posted"
    TRADED = "date_traded"
    ACCOUNT = "account"
    COMMODITY = "commodity"
    CATEGORY = "category"
    ROLE = "role"
    AMOUNT = "amount"


class Operator(StrEnum):
    """Literal comparisons only."""

    EQUALS = "equals"
    IN = "in"
    CONTAINS = "contains"


type Operand = str | SemanticKey | date | ExactDecimal


@dataclass(frozen=True, slots=True)
class Predicate:
    """Equality is membership in a singleton set of operands."""

    field: Field
    operator: Operator
    operands: tuple[Operand, ...]

    def matches(self, value: Operand | None) -> bool:
        """Missing evidence never matches; decimal scale is immaterial."""
        if value is None:
            return False
        if self.operator == Operator.CONTAINS:
            text = self.operands[0]
            return isinstance(text, str) and isinstance(value, str) and text in value
        if isinstance(value, ExactDecimal):
            return any(
                isinstance(item, ExactDecimal) and equal(value, item)
                for item in self.operands
            )
        return value in self.operands


@dataclass(frozen=True, slots=True)
class Rule:
    """An absent scalar leaves the field available to later rules."""

    key: SemanticKey
    predicates: tuple[Predicate, ...]
    category: SemanticKey | None
    payee: str | None
    narration: str | None
    review: ReviewState | None
    tags: tuple[str, ...]


def _facts(event: Event, leg: Leg) -> dict[Field, Operand | None]:
    accounts = {item.account for item in event.legs if item.account is not None}
    dates = event_dates(event)
    return {
        Field.PAYEE: event.payee,
        Field.NARRATION: event.narration,
        Field.DESCRIPTION: event.description,
        Field.KIND: SemanticKey(event.kind.value),
        Field.STATE: SemanticKey(event.state.value),
        Field.REVIEW: SemanticKey(event.review.value),
        Field.POSTED: dates[DATE_ROLES.index("posted")],
        Field.TRADED: dates[DATE_ROLES.index("traded")],
        Field.ACCOUNT: next(iter(accounts)) if len(accounts) == 1 else None,
        Field.AMOUNT: leg.amount,
        Field.COMMODITY: leg.commodity,
        Field.CATEGORY: leg.category,
        Field.ROLE: SemanticKey(leg.role.value),
    }


def _enrich(event: Event, rules: tuple[Rule, ...]) -> Event:
    views = {
        index: _facts(event, leg)
        for index, leg in enumerate(event.legs)
        if leg.kind == LegKind.BOUNDARY
    }
    matched = []
    categories: dict[int, SemanticKey] = {}
    for rule in rules:
        applies = False
        for index, facts in views.items():
            if all(p.matches(facts[p.field]) for p in rule.predicates):
                applies = True
                if rule.category is not None:
                    categories.setdefault(index, rule.category)
        if applies:
            matched.append(rule)
    if not matched:
        return event
    legs = list(event.legs)
    for index, category in categories.items():
        legs[index] = replace(legs[index], category=category)
    return replace(
        event,
        legs=tuple(legs),
        payee=next((r.payee for r in matched if r.payee is not None), event.payee),
        narration=next(
            (r.narration for r in matched if r.narration is not None), event.narration
        ),
        review=next((r.review for r in matched if r.review is not None), event.review),
        tags=tuple(sorted(set(event.tags).union(*(r.tags for r in matched)))),
        matched_rules=tuple(r.key for r in matched),
    )


def enrich(resolution: Resolution, rules: tuple[Rule, ...]) -> Resolution:
    """Apply event fields once per match and categories per balancing leg."""
    if not rules:
        return resolution
    return replace(
        resolution, events=tuple(_enrich(e, rules) for e in resolution.events)
    )
