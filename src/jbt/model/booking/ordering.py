"""Economic precedence and deterministic serialization of booking steps."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from itertools import pairwise
from typing import TYPE_CHECKING

from jbt.domain.inventory import OperationKind, PositionKind
from jbt.model.booking.steps import (
    ConstraintKind,
    Dependency,
    ProofLog,
    batch_proof,
    cost_conflicts,
    property_proofs,
    shortage_code,
)
from jbt.model.findings import Finding, FindingCode

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.model.booking.steps import (
        Adjacency,
        BalanceKey,
        Commutativity,
        PropertyBound,
        Step,
    )


@dataclass(frozen=True, slots=True)
class Order:
    """Resolved replay sequence and explicit ordering failures."""

    steps: tuple[Step, ...]
    descriptors: tuple[Step, ...]
    dependencies: tuple[Dependency, ...]
    commutativity: tuple[Commutativity, ...]
    findings: tuple[Finding, ...]
    blocked: frozenset[RecordId]
    action_dependent: dict[RecordId, dict[SemanticKey, PropertyBound]]

    def event_sequence(self) -> dict[str, int]:
        """Number booked events from one in replay order."""
        return {step.event.value: seq for seq, step in enumerate(self.steps, start=1)}


def _time_edges(members: list[Step], *, complete: bool) -> set[Dependency]:
    dated: dict[date, list[Step]] = defaultdict(list)
    timed: dict[tuple[int, str], list[Step]] = defaultdict(list)
    for step in members:
        if (instant := step.instant) is None:
            dated[step.when].append(step)
        else:
            timed[instant].append(step)
    if not complete and not timed:
        return {
            Dependency(left.identity, right.identity, ConstraintKind.EFFECTIVE_TIME)
            for left, right in pairwise(
                sorted(members, key=lambda step: (step.when, step.identity.value))
            )
            if left.when != right.when
        }
    complete |= bool(dated)
    edges = {
        Dependency(left.identity, right.identity, ConstraintKind.EFFECTIVE_TIME)
        for before, after in pairwise(sorted(timed))
        for left in (timed[before] if complete else timed[before][-1:])
        for right in (timed[after] if complete else timed[after][:1])
    }
    # Date-only frontiers bound timed steps independently of their UTC rank.
    days = sorted(dated)
    pairs = [(dated[before], dated[after]) for before, after in pairwise(days)]
    for cohort in timed.values():
        for step in cohort:
            prior = bisect_left(days, step.when) - 1
            following = bisect_right(days, step.when)
            if prior >= 0:
                pairs.append((dated[days[prior]], [step]))
            if following < len(days):
                pairs.append(([step], dated[days[following]]))
    edges.update(
        Dependency(left.identity, right.identity, ConstraintKind.EFFECTIVE_TIME)
        for before_group, after_group in pairs
        for left in before_group
        for right in after_group
    )
    return edges


def _temporal_edges(steps: tuple[Step, ...]) -> set[Dependency]:
    footprints: dict[BalanceKey, list[Step]] = defaultdict(list)
    for step in steps:
        for position in step.footprint:
            for key in step.balances(position):
                footprints[key].append(step)
    edges = set()
    for (position, _), members in footprints.items():
        needs_precedence = any(
            step.operation == OperationKind.ACTION for step in members
        ) or any(
            c.position == position
            and (c.kind == PositionKind.PROPERTY or c.cost_measured)
            for step in members
            for c in step.changes
        )
        edges.update(_time_edges(members, complete=needs_precedence))
    return edges


def _source_edges(steps: tuple[Step, ...]) -> set[Dependency]:
    groups: dict[tuple[SemanticKey, SemanticKey], dict[int, list[Step]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for step in steps:
        if (sequence := step.source_sequence) is not None:
            ordinal = sequence.ordinal
            groups[sequence.scope, sequence.domain][
                ordinal if sequence.ascending else -ordinal
            ].append(step)
    return {
        Dependency(left.identity, right.identity, ConstraintKind.SOURCE_SEQUENCE)
        for ordinals in groups.values()
        for before, after in pairwise(sorted(ordinals))
        for left in ordinals[before]
        for right in ordinals[after]
    }


class _Serialization:
    """Topological readiness with cohort proofs and blocking propagation."""

    def __init__(
        self,
        steps: tuple[Step, ...],
        incoming: Adjacency,
        outgoing: Adjacency,
        invalid: frozenset[RecordId],
    ) -> None:
        self.by_id = {step.identity: step for step in steps}
        self.incoming = incoming
        self.outgoing = outgoing
        self.proofs = property_proofs(steps, incoming, outgoing)
        self.checks = ProofLog()
        for proof in self.proofs.checks:
            self.checks.record(proof)
        conflicts = cost_conflicts(steps, outgoing)
        for conflict in conflicts:
            self.checks.record(conflict)
        conflicted = {key for conflict in conflicts for key in conflict.steps}
        self.findings = [
            Finding(FindingCode.MISSING_ORDER, key, blocking=True)
            for key in sorted(conflicted, key=lambda key: key.value)
        ]
        self.blocked = set(invalid) | conflicted
        self.emitted: list[Step] = []

    def _emit(self, batch: tuple[Step, ...]) -> None:
        eligible = tuple(s for s in batch if s.identity not in self.blocked)
        if not eligible:
            return
        failures = self.proofs.failures
        unsafe_positions = frozenset(
            position
            for step in eligible
            for position in failures.get(step.identity, {})
        )
        if len(eligible) > 1:
            self.checks.record(batch_proof(eligible, unsafe_positions))
        for step in eligible:
            if step.footprint & unsafe_positions:
                code = shortage_code(failures.get(step.identity, {}).values())
                self.findings.append(Finding(code, step.identity, blocking=True))
                self.blocked.add(step.identity)
        self.emitted.extend(s for s in eligible if s.identity not in self.blocked)

    def run(self) -> None:
        """Serialize date by date, leaving cyclic steps blocked."""
        ready = [
            (self.by_id[key].when, key.value, key)
            for key, parents in self.incoming.items()
            if not parents
        ]
        heapify(ready)
        remaining = set(self.by_id)
        while ready:
            when = ready[0][0]
            available = []
            while ready and ready[0][0] == when:
                available.append(self.by_id[heappop(ready)[2]])
            batch = tuple(
                sorted(
                    available,
                    key=lambda s: (
                        s.operation != OperationKind.OPENING,
                        s.identity.value,
                    ),
                )
            )
            self._emit(batch)
            for step in batch:
                remaining.remove(step.identity)
                for child in self.outgoing[step.identity]:
                    if step.identity in self.blocked:
                        self.blocked.add(child)
                    self.incoming[child].remove(step.identity)
                    if not self.incoming[child]:
                        heappush(ready, (self.by_id[child].when, child.value, child))
        if remaining:
            self.blocked.update(remaining)
            self.findings.extend(
                Finding(FindingCode.ORDER_CYCLE, key, blocking=True)
                for key in sorted(remaining, key=lambda key: key.value)
            )


def order(
    steps: tuple[Step, ...],
    constraints: tuple[Dependency, ...],
    *,
    invalid: frozenset[RecordId] = frozenset(),
) -> Order:
    """Prove quantity prefix safety and serialize the precedence graph."""
    if len({step.identity for step in steps}) != len(steps):
        message = "duplicate_booking_step"
        raise ValueError(message)
    edges = _temporal_edges(steps) | _source_edges(steps) | set(constraints)
    incoming = {step.identity: set() for step in steps}
    outgoing = {step.identity: set() for step in steps}
    for edge in edges:
        incoming[edge.after].add(edge.before)
        outgoing[edge.before].add(edge.after)
    serialization = _Serialization(steps, incoming, outgoing, invalid)
    serialization.run()
    return Order(
        tuple(serialization.emitted),
        steps,
        tuple(
            sorted(
                edges,
                key=lambda e: (e.before.value, e.after.value, e.kind.value),
            )
        ),
        serialization.checks.checks(),
        tuple(serialization.findings),
        frozenset(serialization.blocked),
        serialization.proofs.deferred,
    )
