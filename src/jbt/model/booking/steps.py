"""Booking step descriptors and the proofs that they commute."""

from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from functools import reduce
from itertools import combinations, pairwise
from typing import TYPE_CHECKING

from jbt.domain.ids import RecordId, SemanticKey
from jbt.domain.inventory import OperationKind, PositionKind
from jbt.domain.numbers import BoundedRational
from jbt.domain.time import TimeObservation, resolve_instant
from jbt.model.findings import FindingCode

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import date

    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking.policy import SourceSequence

# A position's balance, partitioned by transfer while in transit.
type BalanceKey = tuple[SemanticKey, SemanticKey | None]
type Adjacency = dict[RecordId, set[RecordId]]

_ZERO = BoundedRational(0, 1, 0)
_CONSUMING = frozenset(
    {OperationKind.REDUCTION, OperationKind.TRANSFER, OperationKind.ACTION}
)


class ConstraintKind(StrEnum):
    """Only evidenced economic constraints create graph edges."""

    EFFECTIVE_TIME = "effective_time"
    CAUSALITY = "causality"
    SOURCE_SEQUENCE = "source_sequence"
    DECISION = "decision"


@dataclass(frozen=True, slots=True)
class QuantityChange:
    """One atomic step delta after aggregation within a position."""

    position: SemanticKey
    kind: PositionKind
    amount: ExactDecimal
    declaration: RecordId
    cost_measured: bool = False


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

    @property
    def instant(self) -> tuple[int, str] | None:
        """A comparable instant, only when an offset is evidenced."""
        time = self.time
        if time is None or time.local is None or time.offset_minutes is None:
            return None
        instant = resolve_instant(time, resolution=None)
        return instant.unix_seconds, (instant.fraction or "").ljust(38, "0")

    def balances(self, position: SemanticKey) -> tuple[BalanceKey, ...]:
        """Address the same transit holdings that inventory replay consumes."""
        transit = tuple(
            sorted(
                (key for key in self.transit_balances if key[0] == position),
                key=lambda key: key[1].value if key[1] else "",
            )
        )
        return transit or ((position, None),)


@dataclass(frozen=True, slots=True)
class Dependency:
    """Precedence is distinct from a serialization tie."""

    before: RecordId
    after: RecordId
    kind: ConstraintKind
    declaration: RecordId | None = None


class ProofKind(StrEnum):
    """Collective proofs authorize serialization without chronology."""

    DISJOINT = "disjoint_footprints"
    ADDITIVE = "additive_claim_quantities"
    NONNEGATIVE = "property_reductions_first"
    INDEPENDENT_ROOTS = "independent_inventory_roots"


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


def shortage_code(codes: Iterable[FindingCode]) -> FindingCode:
    """A definite shortage outranks missing precedence."""
    return (
        FindingCode.PROPERTY_NEGATIVE
        if FindingCode.PROPERTY_NEGATIVE in codes
        else FindingCode.MISSING_ORDER
    )


class ProofLog:
    """Merge proofs that cover the same set of steps."""

    def __init__(self) -> None:
        """Start with no proofs."""
        self._checks: dict[frozenset[RecordId], Commutativity] = {}

    def record(self, proof: Commutativity) -> None:
        """Keep one combined check per step set, in first-seen order."""
        scope = frozenset(proof.steps)
        if previous := self._checks.get(scope):
            proof = Commutativity(
                previous.steps,
                tuple(sorted(set(previous.proofs) | set(proof.proofs))),
                previous.passed and proof.passed,
                previous.unsafe_positions | proof.unsafe_positions,
            )
        self._checks[scope] = proof

    def checks(self) -> tuple[Commutativity, ...]:
        """Every recorded check."""
        return tuple(self._checks.values())


def batch_proof(
    steps: tuple[Step, ...], unsafe: frozenset[SemanticKey]
) -> Commutativity:
    """Explain why one ready cohort commutes."""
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
        tuple(s.identity for s in steps), tuple(sorted(proofs)), not unsafe, unsafe
    )


def reachable(start: RecordId, edges: Adjacency) -> set[RecordId]:
    """Every step ordered after (or before) one step."""
    visited: set[RecordId] = set()
    pending = list(edges[start])
    while pending:
        key = pending.pop()
        if key not in visited:
            visited.add(key)
            pending.extend(edges[key] - visited)
    return visited


def _quantity_sum(values: Iterable[ExactDecimal]) -> BoundedRational:
    return reduce(BoundedRational.add, (value.rational() for value in values), _ZERO)


def _chain_bounds(
    amounts: dict[RecordId, ExactDecimal],
    descriptors: dict[RecordId, Step],
    incoming: Adjacency,
    *,
    action_dependent: bool,
) -> dict[RecordId, PropertyBound] | None:
    """Bound a totally ordered chain exactly, or report it is not one."""
    chain = sorted(
        amounts,
        key=lambda key: (
            descriptors[key].when,
            descriptors[key].instant or (0, ""),
            key.value,
        ),
    )
    if not all(before in incoming[after] for before, after in pairwise(chain)):
        return None
    balance = _ZERO
    bounds = {}
    for key in chain:
        balance = balance.add(amounts[key].rational())
        if amounts[key].coefficient.startswith("-") and (
            action_dependent or balance.numerator < 0
        ):
            bounds[key] = PropertyBound(balance, balance)
    return bounds


def _prefix_bounds(
    amounts: dict[RecordId, ExactDecimal],
    incoming: Adjacency,
    outgoing: Adjacency,
    *,
    action_dependent: bool,
) -> tuple[dict[RecordId, PropertyBound], bool]:
    """Bound each reduction by what reachability forces before it."""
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
        ancestors = reachable(key, incoming)
        descendants = reachable(key, outgoing)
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


@dataclass(frozen=True, slots=True)
class PropertyProofs:
    """Definite failures, action-dependent bounds, and collective checks."""

    failures: dict[RecordId, dict[SemanticKey, FindingCode]]
    deferred: dict[RecordId, dict[SemanticKey, PropertyBound]]
    checks: tuple[Commutativity, ...]


def property_proofs(
    steps: tuple[Step, ...], incoming: Adjacency, outgoing: Adjacency
) -> PropertyProofs:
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
    checks = []
    for position, amounts in sorted(positions.items(), key=lambda item: item[0].value):
        action_dependent = position in action_positions
        bounds = _chain_bounds(
            amounts, descriptors, incoming, action_dependent=action_dependent
        )
        has_incomparables = False
        if bounds is None:
            bounds, has_incomparables = _prefix_bounds(
                amounts, incoming, outgoing, action_dependent=action_dependent
            )
        failed = False
        for key, bound in bounds.items():
            if action_dependent:
                deferred[key][position] = bound
            elif (code := bound.failure(_ZERO)) is not None:
                failures[key][position] = code
                failed = True
        if has_incomparables:
            checks.append(
                Commutativity(
                    tuple(sorted(amounts, key=lambda key: key.value)),
                    (ProofKind.NONNEGATIVE,),
                    not failed,
                    frozenset({position}) if failed else frozenset(),
                )
            )
    return PropertyProofs(failures, deferred, tuple(checks))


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
        instant = step.instant
        tracked = (step.footprint & affected) | {
            change.position for change in step.changes if change.cost_measured
        }
        for position in tracked:
            for balance in step.balances(position):
                cohorts[(balance, step.when)].append(step)
                if instant is not None:
                    cohorts[(balance, instant)].append(step)
    return cohorts


def cost_conflicts(
    steps: tuple[Step, ...], outgoing: Adjacency
) -> tuple[Commutativity, ...]:
    """Unordered same-time consumption of one cost balance cannot commute."""
    conflicts = {}
    after: Adjacency = {}
    for ((position, _), _), members in _cost_cohorts(steps).items():
        if len(members) == 1 or not any(
            step.operation in _CONSUMING for step in members
        ):
            continue
        for step in members:
            if step.identity not in after:
                after[step.identity] = reachable(step.identity, outgoing)
        for before, later in combinations(members, 2):
            if (
                {before.operation, later.operation} & _CONSUMING
                and later.identity not in after[before.identity]
                and before.identity not in after[later.identity]
            ):
                pair = tuple(
                    sorted((before.identity, later.identity), key=lambda k: k.value)
                )
                conflicts[pair, position] = Commutativity(
                    steps=pair,
                    proofs=(),
                    passed=False,
                    unsafe_positions=frozenset({position}),
                )
    return tuple(conflicts.values())
