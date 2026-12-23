"""One complete pre-enrichment rule fold and its explanation evidence."""

from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING

from jbt.domain.assignments import (
    EventReviewAssignment,
    EventTagsAssignment,
    EventTextAssignment,
    LegCategoryAssignment,
)
from jbt.domain.ids import SemanticKey
from jbt.domain.quantity import LegKind
from jbt.domain.rules import RuleField, matches
from jbt.domain.time import DATE_ROLES, DateMode
from jbt.model.events import event_dates, leg_dates
from jbt.model.findings import Finding, FindingCode
from jbt.model.merge import merge
from jbt.model.rules import (
    AssignmentOutcome,
    AssignmentResult,
    Evaluation,
    PredicateResult,
    assignment_value,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.domain.ids import RecordId
    from jbt.domain.rules import MatchValue
    from jbt.model.events import Event, Leg
    from jbt.model.evidence import Movement
    from jbt.model.resolution import Inputs, Resolution
    from jbt.model.rules import Rule, RuleAssignment

type View = dict[SemanticKey, MatchValue]


def _view(movements: Mapping[RecordId, Movement], event: Event, leg: Leg) -> View:
    selected = event.selected_source
    source = movements.get(selected) if selected is not None else None
    accounts = {item.account for item in event.legs if item.account is not None}
    fields: dict[str, MatchValue] = {
        "transactions.payee": event.payee,
        "transactions.narration": event.narration,
        "transactions.description_as_stated": event.description,
        "transactions.event_kind": SemanticKey(event.kind.value),
        "transactions.event_state": SemanticKey(event.state.value),
        "transactions.review_state": SemanticKey(event.review.value),
        "transactions.tags": event.tags,
        "postings.amount": leg.amount,
        "postings.commodity_id": leg.commodity,
        "postings.account_id": next(iter(accounts)) if len(accounts) == 1 else None,
        "postings.category_id": leg.category,
        "postings.posting_role": SemanticKey(leg.role.value),
    }
    for role, event_date, leg_date in zip(
        DATE_ROLES, event_dates(event), leg_dates(leg), strict=True
    ):
        fields[f"transactions.date_{role}"] = event_date
        fields[f"postings.date_{role}"] = (
            event_date if leg_date.mode == DateMode.INHERIT else leg_date.value
        )
    return {
        **{SemanticKey(field): value for field, value in fields.items()},
        **(dict(source.observations) if source is not None else {}),
    }


def _current(event: Event, leg: Leg, field: RuleField) -> MatchValue:
    match field:
        case RuleField.CATEGORY:
            return leg.category
        case RuleField.PAYEE:
            return event.payee
        case RuleField.NARRATION:
            return event.narration
        case RuleField.REVIEW:
            return event.review.value
        case RuleField.TAGS:
            return event.tags


def _assign(
    event: Event, leg: Leg, assignment: RuleAssignment, revision: RecordId
) -> tuple[Event, Leg]:
    field, value = assignment_value(assignment)
    if isinstance(assignment, LegCategoryAssignment):
        return event, replace(leg, category=assignment.category, rules=(revision,))
    policies = dict(event.rules)
    policies[field] = (*policies.get(field, ()), revision)
    match assignment:
        case EventTextAssignment():
            event = replace(event, **{assignment.field.value: value})
        case EventReviewAssignment():
            event = replace(event, review=assignment.state)
        case EventTagsAssignment():
            event = replace(
                event, tags=tuple(sorted(set(event.tags) | set(assignment.tags)))
            )
    return replace(event, rules=tuple(sorted(policies.items()))), leg


class _EventFold:
    """Apply rules in order; first scalar assignments win, tags accumulate."""

    def __init__(self, original: Event) -> None:
        self.original = original
        self.event = original
        self.assigned: set[tuple[RecordId, RuleField]] = set()

    def evaluate(self, rule: Rule, leg: Leg, view: View) -> tuple[Leg, Evaluation]:
        leg_id = self.original.leg_id(leg)
        eligible = rule.validity.applies(self.original.when)
        predicates = tuple(
            PredicateResult(
                predicate,
                view.get(predicate.field),
                matches(predicate, view.get(predicate.field)),
            )
            for predicate in rule.predicates
        )
        results = []
        if eligible and all(result.matches for result in predicates):
            for assignment in rule.assignments:
                field, value = assignment_value(assignment)
                target = (
                    leg_id if field == RuleField.CATEGORY else self.original.identity
                )
                if field == RuleField.TAGS:
                    selected = isinstance(value, tuple) and bool(
                        set(value) - set(self.event.tags)
                    )
                    outcome = (
                        AssignmentOutcome.APPLIED
                        if selected
                        else AssignmentOutcome.REDUNDANT
                    )
                else:
                    selected = (target, field) not in self.assigned
                    outcome = (
                        AssignmentOutcome.REDUNDANT
                        if _current(self.event, leg, field) == value
                        else AssignmentOutcome.APPLIED
                        if selected
                        else AssignmentOutcome.SHADOWED
                    )
                if selected:
                    self.event, leg = _assign(
                        self.event, leg, assignment, rule.declaration
                    )
                self.assigned.add((target, field))
                results.append(AssignmentResult(field, value, outcome, selected))
        return leg, Evaluation(
            self.original.identity, leg_id, rule, eligible, predicates, tuple(results)
        )


def _enrich_event(
    rules: tuple[Rule, ...], movements: Mapping[RecordId, Movement], event: Event
) -> tuple[Event, list[Evaluation]]:
    legs = [
        replace(leg, rule_basis=event.leg_id(leg))
        if leg.kind == LegKind.BOUNDARY
        else leg
        for leg in event.legs
    ]
    # Every rule sees the facts as they were before any assignment.
    views = {
        index: _view(movements, event, leg)
        for index, leg in enumerate(legs)
        if leg.kind == LegKind.BOUNDARY
    }
    fold = _EventFold(event)
    evaluations = []
    for rule in rules:
        for index, view in views.items():
            legs[index], evaluation = fold.evaluate(rule, legs[index], view)
            evaluations.append(evaluation)
    return replace(fold.event, legs=tuple(legs)), evaluations


def _rule_findings(
    rules: tuple[Rule, ...], evaluations: list[Evaluation]
) -> list[Finding]:
    matching_by_rule: dict[RecordId, list[Evaluation]] = defaultdict(list)
    for evaluation in evaluations:
        if evaluation.matched:
            matching_by_rule[evaluation.rule.declaration].append(evaluation)
    findings = []
    for rule in rules:
        matching = matching_by_rule[rule.declaration]
        results = [r for evaluation in matching for r in evaluation.assignments]
        codes = []
        if not matching:
            codes.append(FindingCode.RULE_UNUSED)
        elif not any(result.selected for result in results):
            codes.append(FindingCode.RULE_SHADOWED)
        if results and all(r.outcome == AssignmentOutcome.REDUNDANT for r in results):
            codes.append(FindingCode.RULE_REDUNDANT)
        findings.extend(
            Finding(code, rule.declaration, blocking=False) for code in codes
        )
    return findings


def enrich(inputs: Inputs, resolution: Resolution) -> Resolution:
    """Retain all evaluations; diagnostics aggregate the same contributions."""
    movements = {movement.source_record: movement for movement in inputs.movements}
    rules = tuple(sorted(inputs.rules, key=lambda r: (r.order, r.key.value)))
    events = {}
    evaluations: list[Evaluation] = []
    for event in resolution.events:
        events[event.identity], evidence = _enrich_event(rules, movements, event)
        evaluations.extend(evidence)
    enriched = resolution.with_events(events)
    return replace(
        enriched.with_findings(
            *(
                Finding(FindingCode.UNCLASSIFIED, event.identity, blocking=False)
                for event in enriched.events
                if event.is_unclassified
            ),
            *_rule_findings(inputs.rules, evaluations),
        ),
        rules=tuple(evaluations),
    )


def resolve(inputs: Inputs) -> Resolution:
    """Return every determination; conflicts never select an arrival winner."""
    return enrich(inputs, merge(inputs))
