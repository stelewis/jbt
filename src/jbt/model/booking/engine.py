"""Prove order, replay inventory, and publish only complete determinations."""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.ids import RecordId
from jbt.model.booking.describe import describe, opening_dependencies
from jbt.model.booking.ordering import order
from jbt.model.booking.policy import PolicyIndex
from jbt.model.booking.replay import Replay
from jbt.model.events import ResolutionStatus
from jbt.model.findings import Finding, FindingCode

if TYPE_CHECKING:
    from jbt.model.booking.ordering import Order
    from jbt.model.booking.policy import BookInputs
    from jbt.model.booking.records import (
        BookChange,
        Disposal,
        FeeAllocation,
        InventoryIssue,
        Weight,
    )
    from jbt.model.booking.steps import Commutativity
    from jbt.model.resolution import Resolution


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


def book(inputs: BookInputs, resolution: Resolution) -> Book:
    """Book the resolved events in proven economic order."""
    index = PolicyIndex(inputs)
    events = {event.identity: event for event in resolution.events}
    description = describe(index, resolution.events)
    steps = tuple(description.steps)
    invalid_events = {f.scope for f in description.findings if f.blocking}
    ordering = order(
        steps,
        opening_dependencies(steps),
        invalid=frozenset(s.identity for s in steps if s.event in invalid_events),
    )
    replay = Replay(index, description, events)
    replay.run(ordering)
    booked = _booked_resolution(
        resolution,
        replay,
        (
            *description.findings,
            *ordering.findings,
            *replay.findings,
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
    )
