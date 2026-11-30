"""Economic precedence and collective proofs for additive quantity steps."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from functools import reduce
from heapq import heapify, heappop, heappush
from itertools import combinations, pairwise
from typing import TYPE_CHECKING

from jbt.domain.inventory import OperationKind, PositionKind
from jbt.domain.numbers import BoundedRational, ExactDecimal
from jbt.domain.time import TimeObservation, resolve_instant
from jbt.model.quantity import Finding, FindingCode

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import date

    from jbt.domain.ids import RecordId, SemanticKey


class ConstraintKind(StrEnum):
    """Only evidenced economic constraints create graph edges."""

    EFFECTIVE_TIME = "effective_time"
    CAUSALITY = "causality"
    SOURCE_SEQUENCE = "source_sequence"
    DECISION = "decision"


class ProofKind(StrEnum):
    """Collective proofs authorize serialization without chronology."""

    DISJOINT = "disjoint_footprints"
    ADDITIVE = "additive_claim_quantities"
    NONNEGATIVE = "property_reductions_first"
    INDEPENDENT_ROOTS = "independent_inventory_roots"


@dataclass(frozen=True, slots=True)
class QuantityChange:
    """One atomic step delta after aggregation within a position."""

    position: SemanticKey
    kind: PositionKind
    amount: ExactDecimal
    declaration: RecordId
    cost_measured: bool = False


@dataclass(frozen=True, slots=True)
class SourceSequence:
    """An ordinal comparable only within one registered source domain."""

    record: RecordId
    scope: SemanticKey
    domain: SemanticKey
    ordinal: ExactDecimal
    ascending: bool


type BalanceKey = tuple[SemanticKey, SemanticKey | None]


@dataclass(frozen=True, slots=True)
class Step:
    """Stable operation descriptor with a conservative position footprint."""

    identity: RecordId
    event: RecordId
    key: SemanticKey
    operation: OperationKind
    when: date
    time: TimeObservation | None
    changes: tuple[QuantityChange, ...]
    unresolved_positions: frozenset[SemanticKey]
    source_sequence: SourceSequence | None = None
    transit_balances: frozenset[BalanceKey] = frozenset()

    @property
    def footprint(self) -> frozenset[SemanticKey]:
        """Include positions without a usable policy or nonzero net change."""
        return self.unresolved_positions | {change.position for change in self.changes}

    def balances(self, position: SemanticKey) -> tuple[BalanceKey, ...]:
        """Address the same transit holdings that inventory replay consumes."""
        if self.transit_balances:
            return tuple(
                sorted(
                    (key for key in self.transit_balances if key[0] == position),
                    key=lambda key: key[1].value if key[1] else "",
                )
            ) or ((position, None),)
        return ((position, None),)


@dataclass(frozen=True, slots=True)
class Dependency:
    """Precedence is distinct from a serialization tie."""

    before: RecordId
    after: RecordId
    kind: ConstraintKind
    declaration: RecordId | None = None


@dataclass(frozen=True, slots=True)
class Commutativity:
    """One proof covers every permutation of its ready cohort."""

    steps: tuple[RecordId, ...]
    proofs: tuple[ProofKind, ...]
    passed: bool
    unsafe_positions: frozenset[SemanticKey]


@dataclass(frozen=True, slots=True)
class PropertyBound:
    """Prefix balance bounds before adding ordered action deltas."""

    lower: BoundedRational
    upper: BoundedRational

    def failure(self, action_delta: BoundedRational) -> FindingCode | None:
        """Distinguish a definite shortage from insufficient precedence."""
        if self.lower.add(action_delta).numerator >= 0:
            return None
        if self.upper.add(action_delta).numerator < 0:
            return FindingCode.PROPERTY_NEGATIVE
        return FindingCode.MISSING_ORDER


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


def _instant(step: Step) -> tuple[int, str] | None:
    if step.time is None or step.time.local is None or step.time.offset_minutes is None:
        return None
    instant = resolve_instant(step.time, resolution=None)
    return instant.unix_seconds, (instant.fraction or "").ljust(38, "0")


def _time_edges(members: list[Step], *, complete: bool) -> set[Dependency]:
    dated: dict[date, list[Step]] = defaultdict(list)
    timed: dict[tuple[int, str], list[Step]] = defaultdict(list)
    for step in members:
        if (instant := _instant(step)) is None:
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


def _temporal_edges(
    steps: tuple[Step, ...],
) -> set[Dependency]:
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
            ordinal = int(sequence.ordinal.coefficient)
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


def _proof(steps: tuple[Step, ...], unsafe: frozenset[SemanticKey]) -> Commutativity:
    changes: dict[BalanceKey, list[QuantityChange]] = defaultdict(list)
    for step in steps:
        for change in step.changes:
            for balance in step.balances(change.position):
                changes[balance].append(change)
    proofs = set()
    for values in changes.values():
        if len(values) == 1:
            proofs.add(ProofKind.DISJOINT)
        elif values[0].cost_measured:
            proofs.add(ProofKind.INDEPENDENT_ROOTS)
        elif values[0].kind == PositionKind.PROPERTY:
            proofs.add(ProofKind.NONNEGATIVE)
        else:
            proofs.add(ProofKind.ADDITIVE)
    return Commutativity(
        tuple(s.identity for s in steps),
        tuple(sorted(proofs)),
        not unsafe,
        unsafe,
    )


def _reachable(start: RecordId, edges: dict[RecordId, set[RecordId]]) -> set[RecordId]:
    visited: set[RecordId] = set()
    pending = list(edges[start])
    while pending:
        key = pending.pop()
        if key not in visited:
            visited.add(key)
            pending.extend(edges[key] - visited)
    return visited


def _quantity_sum(values: Iterable[ExactDecimal]) -> BoundedRational:
    return reduce(
        BoundedRational.add,
        (value.rational() for value in values),
        BoundedRational(0, 1, 0),
    )


def _chain_balances(
    amounts: dict[RecordId, ExactDecimal],
    descriptors: dict[RecordId, Step],
    incoming: dict[RecordId, set[RecordId]],
    *,
    action_dependent: bool,
) -> dict[RecordId, PropertyBound] | None:
    chain = sorted(
        amounts,
        key=lambda key: (
            descriptors[key].when,
            _instant(descriptors[key]) or (0, ""),
            key.value,
        ),
    )
    if not all(before in incoming[after] for before, after in pairwise(chain)):
        return None
    balance = BoundedRational(0, 1, 0)
    bounds = {}
    for key in chain:
        balance = balance.add(amounts[key].rational())
        if amounts[key].coefficient.startswith("-") and (
            action_dependent or balance.numerator < 0
        ):
            bounds[key] = PropertyBound(balance, balance)
    return bounds


def _property_prefix_bounds(
    amounts: dict[RecordId, ExactDecimal],
    incoming: dict[RecordId, set[RecordId]],
    outgoing: dict[RecordId, set[RecordId]],
    *,
    action_dependent: bool,
) -> tuple[dict[RecordId, PropertyBound], bool]:
    negatives = {
        key: value
        for key, value in amounts.items()
        if value.coefficient.startswith("-")
    }
    positives = {
        key: value for key, value in amounts.items() if int(value.coefficient) > 0
    }
    possible_reductions = _quantity_sum(negatives.values())
    possible_additions = _quantity_sum(positives.values())
    bounds = {}
    has_incomparables = False
    for key, reduction in negatives.items():
        ancestors = _reachable(key, incoming)
        descendants = _reachable(key, outgoing)
        if key in ancestors:
            continue  # The graph fold reports cycles and blocks descendants.
        has_incomparables |= (
            len((ancestors | descendants) & amounts.keys()) < len(amounts) - 1
        )
        lower = possible_reductions.subtract(
            _quantity_sum(negatives[k] for k in descendants & negatives.keys())
        ).add(_quantity_sum(positives[k] for k in ancestors & positives.keys()))
        if lower.numerator >= 0 and not action_dependent:
            continue
        upper = possible_additions.subtract(
            _quantity_sum(positives[k] for k in descendants & positives.keys())
        ).add(
            _quantity_sum(
                (reduction, *(negatives[k] for k in ancestors & negatives.keys()))
            )
        )
        bounds[key] = PropertyBound(lower, upper)
    return bounds, has_incomparables


def _property_reductions(
    steps: tuple[Step, ...],
    incoming: dict[RecordId, set[RecordId]],
    outgoing: dict[RecordId, set[RecordId]],
) -> tuple[
    dict[RecordId, dict[SemanticKey, FindingCode]],
    dict[RecordId, dict[SemanticKey, PropertyBound]],
    tuple[Commutativity, ...],
]:
    """Prove prefix safety from graph reachability, not heap readiness."""
    descriptors = {step.identity: step for step in steps}
    action_positions = {
        position
        for step in steps
        if step.operation == OperationKind.ACTION
        for position in step.footprint
    }
    positions: dict[SemanticKey, dict[RecordId, ExactDecimal]] = defaultdict(dict)
    for step in steps:
        for change in step.changes:
            if change.kind == PositionKind.PROPERTY and not change.cost_measured:
                positions[change.position][step.identity] = change.amount
    failures: dict[RecordId, dict[SemanticKey, FindingCode]] = defaultdict(dict)
    deferred: dict[RecordId, dict[SemanticKey, PropertyBound]] = defaultdict(dict)
    proofs = []
    zero = BoundedRational(0, 1, 0)
    for position, amounts in sorted(positions.items(), key=lambda item: item[0].value):
        action_dependent = position in action_positions
        bounds = _chain_balances(
            amounts, descriptors, incoming, action_dependent=action_dependent
        )
        has_incomparables = False
        if bounds is None:
            bounds, has_incomparables = _property_prefix_bounds(
                amounts, incoming, outgoing, action_dependent=action_dependent
            )
        failed = False
        for key, bound in bounds.items():
            if action_dependent:
                deferred[key][position] = bound
            elif (code := bound.failure(zero)) is not None:
                failures[key][position] = code
                failed = True
        if has_incomparables:
            proofs.append(
                Commutativity(
                    tuple(sorted(amounts, key=lambda key: key.value)),
                    (ProofKind.NONNEGATIVE,),
                    not failed,
                    frozenset({position}) if failed else frozenset(),
                )
            )
    return failures, deferred, tuple(proofs)


def _cost_cohorts(
    steps: tuple[Step, ...],
) -> dict[tuple[BalanceKey, date | tuple[int, str]], list[Step]]:
    cohorts: dict[tuple[BalanceKey, date | tuple[int, str]], list[Step]] = defaultdict(
        list
    )
    affected = frozenset(
        position
        for step in steps
        if step.operation == OperationKind.ACTION
        for position in step.footprint
    )
    for step in steps:
        instant = _instant(step)
        tracked = (step.footprint & affected) | {
            change.position for change in step.changes if change.cost_measured
        }
        for position in tracked:
            for balance in step.balances(position):
                cohorts[(balance, step.when)].append(step)
                if instant is not None:
                    cohorts[(balance, instant)].append(step)
    return cohorts


def _cost_conflicts(
    steps: tuple[Step, ...], outgoing: dict[RecordId, set[RecordId]]
) -> tuple[Commutativity, ...]:
    conflicts = {}
    reachable: dict[RecordId, set[RecordId]] = {}
    consuming = {OperationKind.REDUCTION, OperationKind.TRANSFER, OperationKind.ACTION}
    for ((position, _), _), members in _cost_cohorts(steps).items():
        if len(members) == 1 or not any(
            step.operation in consuming for step in members
        ):
            continue
        for step in members:
            if step.identity not in reachable:
                reachable[step.identity] = _reachable(step.identity, outgoing)
        for before, after in combinations(members, 2):
            if (
                {before.operation, after.operation} & consuming
                and after.identity not in reachable[before.identity]
                and before.identity not in reachable[after.identity]
            ):
                pair = tuple(
                    sorted((before.identity, after.identity), key=lambda key: key.value)
                )
                conflicts[pair, position] = Commutativity(
                    steps=pair,
                    proofs=(),
                    passed=False,
                    unsafe_positions=frozenset({position}),
                )
    return tuple(conflicts.values())


def _record_proof(
    checks: dict[frozenset[RecordId], Commutativity], proof: Commutativity
) -> None:
    scope = frozenset(proof.steps)
    if previous := checks.get(scope):
        proof = Commutativity(
            previous.steps,
            tuple(sorted(set(previous.proofs) | set(proof.proofs))),
            previous.passed and proof.passed,
            previous.unsafe_positions | proof.unsafe_positions,
        )
    checks[scope] = proof


def order(  # noqa: C901, PLR0912 - explicit DAG readiness, proof, and blocking propagation
    steps: tuple[Step, ...],
    constraints: tuple[Dependency, ...],
    *,
    invalid: frozenset[RecordId] = frozenset(),
) -> Order:
    """Prove quantity prefix safety and serialize the precedence graph."""
    by_id = {step.identity: step for step in steps}
    if len(by_id) != len(steps):
        message = "duplicate_booking_step"
        raise ValueError(message)
    edges = _temporal_edges(steps) | _source_edges(steps) | set(constraints)
    incoming = {key: set() for key in by_id}
    outgoing = {key: set() for key in by_id}
    for edge in edges:
        incoming[edge.after].add(edge.before)
        outgoing[edge.before].add(edge.after)
    property_failures, action_dependent, property_proofs = _property_reductions(
        steps, incoming, outgoing
    )
    ready = [
        (by_id[key].when, key.value, key)
        for key, parents in incoming.items()
        if not parents
    ]
    heapify(ready)
    remaining = set(by_id)
    emitted = []
    checks: dict[frozenset[RecordId], Commutativity] = {}
    for proof in property_proofs:
        _record_proof(checks, proof)
    conflicts = _cost_conflicts(steps, outgoing)
    conflicted = {key for conflict in conflicts for key in conflict.steps}
    for conflict in conflicts:
        _record_proof(checks, conflict)
    findings = [
        Finding(FindingCode.MISSING_ORDER, key, blocking=True)
        for key in sorted(conflicted, key=lambda key: key.value)
    ]
    blocked = set(invalid) | conflicted
    while ready:
        when = ready[0][0]
        available = []
        while ready and ready[0][0] == when:
            available.append(by_id[heappop(ready)[2]])
        batch = tuple(
            sorted(
                available,
                key=lambda s: (s.operation != OperationKind.OPENING, s.identity.value),
            )
        )
        eligible = tuple(step for step in batch if step.identity not in blocked)
        if eligible:
            unsafe_positions = frozenset(
                position
                for step in eligible
                for position in property_failures.get(step.identity, {})
            )
            if len(eligible) > 1:
                _record_proof(checks, _proof(eligible, unsafe_positions))
            unsafe = tuple(
                step for step in eligible if step.footprint & unsafe_positions
            )
            for step in unsafe:
                codes = property_failures.get(step.identity, {}).values()
                code = (
                    FindingCode.PROPERTY_NEGATIVE
                    if FindingCode.PROPERTY_NEGATIVE in codes
                    else FindingCode.MISSING_ORDER
                )
                findings.append(Finding(code, step.identity, blocking=True))
                blocked.add(step.identity)
            emitted.extend(step for step in eligible if step.identity not in blocked)
        for step in batch:
            remaining.remove(step.identity)
            for child in outgoing[step.identity]:
                if step.identity in blocked:
                    blocked.add(child)
                incoming[child].remove(step.identity)
                if not incoming[child]:
                    heappush(ready, (by_id[child].when, child.value, child))
    if remaining:
        blocked.update(remaining)
        findings.extend(
            Finding(FindingCode.ORDER_CYCLE, key, blocking=True)
            for key in sorted(remaining, key=lambda key: key.value)
        )
    return Order(
        tuple(emitted),
        steps,
        tuple(
            sorted(
                edges,
                key=lambda e: (
                    e.before.value,
                    e.after.value,
                    e.kind.value,
                    e.declaration.value if e.declaration else "",
                ),
            )
        ),
        tuple(checks.values()),
        tuple(findings),
        frozenset(blocked),
        action_dependent,
    )
