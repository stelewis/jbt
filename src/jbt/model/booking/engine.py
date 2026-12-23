"""Prove order, replay inventory, and publish only complete determinations."""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.ids import RecordId
from jbt.model.booking.describe import causality, describe
from jbt.model.booking.ordering import order
from jbt.model.booking.policy import PolicyIndex
from jbt.model.booking.replay import Replay
from jbt.model.booking.review import BookingReview
from jbt.model.booking.settlement import normalize_payments, settlement_targets
from jbt.model.booking.steps import ConstraintKind, Dependency
from jbt.model.events import ResolutionStatus
from jbt.model.findings import Finding, FindingCode

if TYPE_CHECKING:
    from jbt.domain.guards import GuardTarget
    from jbt.model.booking.ordering import Order
    from jbt.model.booking.policy import BookInputs
    from jbt.model.booking.records import (
        Application,
        BookChange,
        Conversion,
        Disposal,
        FeeAllocation,
        InventoryIssue,
        Weight,
    )
    from jbt.model.booking.steps import Commutativity
    from jbt.model.resolution import Resolution
    from jbt.model.review import Decision, Receipt


@dataclass(frozen=True, slots=True)
class Book:
    """Complete booking, including scoped blocking outcomes."""

    resolution: Resolution
    ordering: Order
    weights: tuple[Weight, ...]
    changes: tuple[BookChange, ...]
    fees: tuple[FeeAllocation, ...]
    disposals: tuple[Disposal, ...]
    issues: tuple[InventoryIssue, ...]
    review_targets: tuple[GuardTarget, ...]
    receipts: tuple[Receipt, ...]
    applications: tuple[Application, ...]
    conversions: tuple[Conversion, ...]


def _unsafe_checks(
    checks: tuple[Commutativity, ...], replay: Replay
) -> tuple[Commutativity, ...]:
    """Fail proofs covering a step whose action-dependent bound failed."""
    return tuple(
        replace(check, passed=False, unsafe_positions=check.unsafe_positions | failed)
        if (
            failed := frozenset(
                position
                for key in check.steps
                for position in replay.unsafe.get(key, ())
            )
        )
        else check
        for check in checks
    )


def _booked_resolution(
    resolution: Resolution, replay: Replay, findings: tuple[Finding, ...]
) -> Resolution:
    """Withhold blocked events; classify the booked ones."""
    events = replay.events
    blocked = {
        step.event
        for step in replay.description.steps
        if step.identity in replay.blocked
    }
    return replace(
        resolution,
        findings=(
            *(
                finding
                for finding in resolution.findings
                if finding.code != FindingCode.UNCLASSIFIED
                or not isinstance(finding.scope, RecordId)
                or finding.scope not in events
                or events[finding.scope].is_unclassified
            ),
            *findings,
        ),
        determinations=tuple(
            replace(
                d, status=ResolutionStatus.BLOCKED, event=None, candidates=(d.event,)
            )
            if d.identity in blocked and d.event is not None
            else replace(d, event=events[d.identity])
            if d.event is not None
            else d
            for d in resolution.determinations
        ),
    )


def book(
    inputs: BookInputs, resolution: Resolution, decisions: tuple[Decision, ...] = ()
) -> Book:
    """Book the resolved events in proven economic order."""
    index = PolicyIndex(inputs)
    events = {event.identity: event for event in resolution.events}
    settlements = settlement_targets(resolution, events)
    payment_findings = normalize_payments(index, events, settlements.targets)
    description = describe(index, tuple(events.values()))
    steps = tuple(description.steps)
    invalid_events = {
        f.scope for f in (*description.findings, *payment_findings) if f.blocking
    }
    review = BookingReview(decisions)
    edges, rejected = review.precedence(steps, events)
    by_event = {step.event: step for step in steps}
    ordering = order(
        steps,
        (
            *causality(steps, resolution),
            *edges,
            *(
                Dependency(
                    by_event[action].identity,
                    by_event[target.event].identity,
                    ConstraintKind.CAUSALITY,
                )
                for action, target in settlements.targets.items()
                if action in by_event and target.event in by_event
            ),
        ),
        invalid=rejected | {s.identity for s in steps if s.event in invalid_events},
    )
    replay = Replay(index, description, events, settlements, review)
    replay.run(ordering)
    receipts = review.finish()
    booked = _booked_resolution(
        resolution,
        replay,
        (
            *payment_findings,
            *description.findings,
            *ordering.findings,
            *replay.findings,
            *review.findings,
            *(
                Finding(issue.code, issue.posting, blocking=False)
                for issue in replay.issues
                if not issue.blocking
            ),
        ),
    )
    results = replay.results
    return Book(
        booked,
        replace(
            ordering,
            steps=tuple(replay.sequence),
            blocked=frozenset(replay.blocked),
            commutativity=_unsafe_checks(ordering.commutativity, replay),
        ),
        tuple(replay.weights),
        tuple(replay.changes),
        tuple(fee for result in results for fee in result.fee_allocations),
        tuple(
            disposal
            for result in (*results, *replay.actions)
            for disposal in result.disposals
        ),
        tuple(replay.issues),
        tuple(review.targets),
        receipts,
        (
            *(a for action in replay.actions for a in action.applications),
            *(a for a in replay.settled if a.step not in replay.blocked),
        ),
        tuple(conversion for result in results for conversion in result.conversions),
    )
