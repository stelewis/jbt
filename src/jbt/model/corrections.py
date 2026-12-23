"""Enrich-stage decisions: reviewed field edits and leg splits."""

from dataclasses import replace
from typing import TYPE_CHECKING

from jbt.domain.assignments import (
    EventDateAssignment,
    EventReviewAssignment,
    EventStateAssignment,
    EventTagsAssignment,
    EventTextAssignment,
    LegCategoryAssignment,
    LegDateAssignment,
    assignment_field,
)
from jbt.domain.canonical import json_text
from jbt.domain.decisions import AssignBody, EventReviewRef, LegReviewRef, SplitBody
from jbt.domain.errors import GuardError
from jbt.domain.guards import (
    Guard,
    GuardOutcome,
    GuardTarget,
    evaluate_guard,
    projection_digest,
)
from jbt.domain.ids import SemanticKey
from jbt.domain.quantity import LegKind, ReviewState, total
from jbt.domain.time import DATE_ROLES
from jbt.model.events import ResolutionStatus, event_dates, leg_dates
from jbt.model.findings import Finding, FindingCode
from jbt.model.review import (
    Fold,
    Receipt,
    ReviewInventory,
    event_references,
    event_targets,
    targets,
)

if TYPE_CHECKING:
    from jbt.domain.guards import GuardReference
    from jbt.domain.journal import JournalEntry
    from jbt.model.events import Event
    from jbt.model.resolution import Inputs, Resolution
    from jbt.model.review import Decision, Restore

_COMMON_FIELDS = (
    "dates",
    "event_kind",
    "event_state",
    "effective_date",
    "effective_role",
    "source_identity",
)
_PROFILES = {
    "review_events": (*_COMMON_FIELDS, "legs"),
    "review_legs": (*_COMMON_FIELDS, "parent", "leg"),
}


class _InvalidCorrectionError(ValueError):
    """A well-formed decision cannot operate on this native model state."""

    def __init__(self, cause: FindingCode) -> None:
        self.cause = cause
        super().__init__(cause.value)


def profile(target: GuardTarget) -> tuple[str, ...]:
    """Own the complete profile; bodies cannot request weaker fields."""
    names = _PROFILES.get(target.reference.table.value, ())
    schemas = {
        "accounts": ("list", False),
        **dict.fromkeys(names, ("string", False)),
    }
    if (
        not names
        or {field.name: (field.kind, field.nullable) for field in target.fields}
        != schemas
    ):
        code = "native_guard_profile_required"
        raise GuardError(code, "correction.guard")
    return tuple(sorted(schemas))


def _meaning(event: Event) -> Event:
    return replace(
        event,
        corrections=(),
        legs=tuple(replace(leg, corrections=()) for leg in event.legs),
    )


def _rule_redundant(event: Event, body: AssignBody) -> bool:
    """A standing rule already determines every assigned field."""
    if isinstance(body.target, EventReviewRef):
        policies = dict(event.rules)
        return all(
            any(
                field.value == f"transactions.{assignment_field(assignment)}"
                for field in policies
            )
            and assignment_field(assignment) not in dict(event.corrections)
            for assignment in body.assignments
        )
    if not isinstance(body.target, LegReviewRef) or not all(
        isinstance(assignment, LegCategoryAssignment) for assignment in body.assignments
    ):
        return False
    return any(
        event.leg_id(leg) == body.target.leg
        and bool(leg.rules)
        and "category_id" not in dict(leg.corrections)
        for leg in event.legs
    )


def _assign_date(
    event: Event, assignment: EventDateAssignment, inputs: Inputs
) -> Event:
    values = list(event_dates(event))
    values[DATE_ROLES.index(assignment.role.value)] = assignment.value
    is_effective = assignment.role.value == event.effective_role.value
    if is_effective and (assignment.value is None or assignment.value > inputs.horizon):
        raise _InvalidCorrectionError(FindingCode.CORRECTION_DATE)
    return replace(
        event,
        dates=tuple(values),
        when=assignment.value if is_effective else event.when,
        times=tuple(
            (role, time)
            for role, time in event.times
            if role.value != assignment.role.value or time.date == assignment.value
        ),
    )


def _assign_event(
    event: Event, body: AssignBody, entry: JournalEntry, inputs: Inputs
) -> Event:
    changes = dict(event.corrections)
    for assignment in body.assignments:
        changes[assignment_field(assignment)] = entry.revision_id
        match assignment:
            case EventTextAssignment():
                event = replace(event, **{assignment.field.value: assignment.value})
            case EventReviewAssignment():
                event = replace(event, review=ReviewState(assignment.state.value))
            case EventStateAssignment():
                event = replace(event, state=assignment.state)
            case EventTagsAssignment():
                event = replace(event, tags=assignment.tags)
            case EventDateAssignment():
                event = _assign_date(event, assignment, inputs)
    return replace(event, corrections=tuple(sorted(changes.items())))


def _assign_leg(
    event: Event,
    body: AssignBody,
    target: LegReviewRef,
    entry: JournalEntry,
    inputs: Inputs,
) -> Event:
    legs = []
    for original in event.legs:
        leg = original
        if event.leg_id(leg) != target.leg:
            legs.append(leg)
            continue
        changes = dict(leg.corrections)
        for assignment in body.assignments:
            changes[assignment_field(assignment)] = entry.revision_id
            match assignment:
                case LegCategoryAssignment():
                    if leg.kind != LegKind.BOUNDARY:
                        raise _InvalidCorrectionError(FindingCode.CATEGORY_TARGET)
                    category = assignment.category
                    if category is not None and category not in inputs.categories:
                        raise _InvalidCorrectionError(FindingCode.CATEGORY_UNKNOWN)
                    leg = replace(
                        leg, category=SemanticKey(category.value) if category else None
                    )
                case LegDateAssignment():
                    dates = list(leg_dates(leg))
                    dates[DATE_ROLES.index(assignment.role.value)] = assignment.date
                    leg = replace(leg, dates=tuple(dates))
        legs.append(replace(leg, corrections=tuple(sorted(changes.items()))))
    return replace(event, legs=tuple(legs))


def _split(event: Event, body: SplitBody, entry: JournalEntry) -> Event:
    legs = []
    for leg in event.legs:
        if event.leg_id(leg) != body.parent.leg:
            legs.append(leg)
            continue
        amount = total(child.amount for child in body.children)
        if leg.kind != LegKind.BOUNDARY or (amount.coefficient, amount.scale) != (
            leg.amount.coefficient,
            leg.amount.scale,
        ):
            raise _InvalidCorrectionError(FindingCode.SPLIT)
        corrections = {**dict(leg.corrections), "amount": entry.revision_id}
        legs.extend(
            replace(
                leg,
                key=SemanticKey(
                    "split:"
                    + json_text([leg.key.value, entry.key.value, child.child_key.value])
                ),
                amount=child.amount,
                corrections=tuple(sorted(corrections.items())),
            )
            for child in body.children
        )
    return replace(event, legs=tuple(legs))


class _Corrections:
    """Apply decisions at their original positions against live targets."""

    def __init__(self, inputs: Inputs, resolution: Resolution) -> None:
        self.inputs = inputs
        self.resolution = resolution
        self.determinations = list(resolution.determinations)
        self.findings = list(resolution.findings)
        self.receipts: list[Receipt] = []
        self.assigned: set[tuple[GuardReference, str]] = set()
        self.inventory = ReviewInventory(targets(resolution))
        self.locations = {
            reference: index
            for index, determination in enumerate(self.determinations)
            if determination.event is not None
            for reference in event_references(determination.event)
        }

    def apply(self, decision: Decision) -> None:
        entry, body, expected = decision.entry, decision.body, decision.expected
        if not isinstance(body, AssignBody | SplitBody):
            message = "enrich_decision_required"
            raise TypeError(message)
        if isinstance(body, AssignBody):
            fields = {
                (expected.reference, assignment_field(item))
                for item in body.assignments
            }
            if fields & self.assigned:
                self.findings.append(
                    Finding(FindingCode.CONFLICT, entry.revision_id, blocking=True)
                )
            self.assigned.update(fields)
        candidates = self.inventory.get(expected.reference)
        names = profile(expected)
        guard = Guard(expected.reference, names, projection_digest(expected, names))
        evaluation = evaluate_guard(guard, candidates)
        restore = ()
        if evaluation.outcome == GuardOutcome.APPLIED:
            restore = self._mutate(entry, body, expected.reference)
        else:
            self.findings.append(
                Finding(FindingCode.GUARD, entry.revision_id, blocking=True)
            )
        self.receipts.append(Receipt(entry, expected, candidates, evaluation, restore))

    def _mutate(
        self,
        entry: JournalEntry,
        body: AssignBody | SplitBody,
        reviewed: GuardReference,
    ) -> Restore:
        target = body.target if isinstance(body, AssignBody) else body.parent
        if target.guard_reference != reviewed:
            message = "decision_basis_target_mismatch"
            raise ValueError(message)
        index = self.locations[reviewed]
        determination = self.determinations[index]
        if (event := determination.event) is None:
            message = "applied_guard_without_resolved_event"
            raise RuntimeError(message)
        try:
            if isinstance(body, SplitBody):
                updated = _split(event, body, entry)
            elif isinstance(body.target, EventReviewRef):
                updated = _assign_event(event, body, entry, self.inputs)
            else:
                updated = _assign_leg(event, body, body.target, entry, self.inputs)
        except _InvalidCorrectionError as error:
            self.findings.append(Finding(error.cause, entry.revision_id, blocking=True))
            updated = event
        if (
            isinstance(body, AssignBody)
            and _rule_redundant(event, body)
            and _meaning(updated) == _meaning(event)
        ):
            self.findings.append(
                Finding(FindingCode.REDUNDANT, entry.revision_id, blocking=False)
            )
        if isinstance(body, SplitBody):
            for reference in event_references(event):
                del self.locations[reference]
            self.locations.update(dict.fromkeys(event_references(updated), index))
        self.determinations[index] = replace(determination, event=updated)
        if updated == event:
            return ()
        return self.inventory.update(
            event_references(event),
            event_targets(
                updated, active=determination.status == ResolutionStatus.RESOLVED
            ),
        )

    def finish(self) -> Fold:
        # Classification findings describe the enriched result, not the rule tail.
        resolution = replace(
            self.resolution,
            determinations=tuple(self.determinations),
            findings=tuple(self.findings),
        ).reclassified()
        blocking = {f.scope for f in resolution.findings if f.blocking}
        blocked = {
            _parent(receipt.expected)
            for receipt in self.receipts
            if receipt.entry.revision_id in blocking
        }
        for determination in resolution.determinations:
            if (
                determination.identity.value in blocked
                and determination.event is not None
                and determination.status == ResolutionStatus.RESOLVED
            ):
                event = determination.event
                restore = dict(self.receipts[-1].restore)
                for reference, before in self.inventory.update(
                    event_references(event), event_targets(event, active=False)
                ):
                    restore.setdefault(reference, before)
                self.receipts[-1] = replace(
                    self.receipts[-1], restore=tuple(restore.items())
                )
        return Fold(
            resolution.blocking(blocked), tuple(self.receipts), self.inventory.targets()
        )


def _parent(expected: GuardTarget) -> str:
    """The event a reviewed event or leg target belongs to."""
    if expected.reference.table.value == "review_events":
        return str(expected.reference.key[0])
    return next(str(f.value) for f in expected.fields if f.name == "parent")


def fold(
    inputs: Inputs, resolution: Resolution, decisions: tuple[Decision, ...]
) -> Fold:
    """Apply active revisions in supplied first-record logical order."""
    state = _Corrections(inputs, resolution)
    for decision in decisions:
        state.apply(decision)
    return state.finish()
