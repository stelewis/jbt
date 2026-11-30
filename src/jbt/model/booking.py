"""One pure booking owner for quantity, lots, and pooled cost."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.actions import ActionKind, CashEffect, UnitsEffect
from jbt.domain.errors import ArithmeticDomainError, NumericLimitError
from jbt.domain.identity import action_id, child_id, event_id
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import (
    ZERO,
    BookingMethod,
    CategoryKind,
    InventoryMethod,
    MeasurementKind,
    OperationKind,
    PositionKind,
    PostingRole,
    WeightKind,
)
from jbt.domain.numbers import BoundedRational
from jbt.domain.quantity import EventState, LegKind, equal, negate, total
from jbt.model.actions import (
    ActionError,
    ActionPosition,
    Application,
    ApplicationRole,
    TargetKind,
    action_scope,
    apply_action,
)
from jbt.model.booking_review import BookingReview
from jbt.model.custody import (
    Holdings,
    location,
    movements,
    transfer,
    update,
    update_pool,
)
from jbt.model.inventory import (
    BookingPolicy,
    CostLeg,
    CostResult,
    FeePolicy,
    InventoryBlockedError,
    OpeningLot,
    Weight,
    acquire,
    candidates,
    open_lots,
    reduce,
)
from jbt.model.ordering import (
    BalanceKey,
    ConstraintKind,
    Dependency,
    Order,
    QuantityChange,
    SourceSequence,
    Step,
    order,
)
from jbt.model.pools import contribute, require_available
from jbt.model.quantity import (
    Event,
    EventKind,
    Finding,
    FindingCode,
    Leg,
    LinkKind,
    MemberRole,
    PositionPurpose,
    Resolution,
    ResolutionStatus,
    SupportKind,
    Validity,
    is_exchange,
)

if TYPE_CHECKING:
    from jbt.domain.guards import GuardTarget
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.actions import ActionScope
    from jbt.model.corrections import Decision, Receipt
    from jbt.model.custody import Movement
    from jbt.model.inventory import (
        BookChange,
        Conversion,
        Disposal,
        FeeAllocation,
        Holding,
        InventoryIssue,
        Pool,
    )
    from jbt.model.pools import PoolPolicy
    from jbt.model.quantity import Position


@dataclass(frozen=True, slots=True)
class PositionPolicy:
    """Effective position semantics, independent of source-location policy."""

    position: SemanticKey
    kind: PositionKind
    measurement: MeasurementKind
    validity: Validity
    declaration: RecordId
    inventory: InventoryMethod
    booking: RecordId | None
    purpose: PositionPurpose = PositionPurpose.GENERAL


@dataclass(frozen=True, slots=True)
class Category:
    """Classification used only to distinguish boundary monetary weights."""

    key: SemanticKey
    kind: CategoryKind


@dataclass(frozen=True, slots=True)
class BookInputs:
    """Explicit semantic inputs; no implicit booking policy."""

    positions: tuple[PositionPolicy, ...]
    categories: tuple[Category, ...]
    bookings: tuple[BookingPolicy, ...]
    fees: tuple[FeePolicy, ...]
    openings: tuple[OpeningLot, ...]
    source_sequences: tuple[SourceSequence, ...] = ()
    invalid_sequences: frozenset[RecordId] = frozenset()
    locations: tuple[Position, ...] = ()
    action_scopes: tuple[ActionScope, ...] = ()
    pools: tuple[PoolPolicy, ...] = ()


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


def _action_positions(
    event: Event,
    scope: ActionScope | None,
    locations: dict[SemanticKey, list[Position]],
    policies: dict[SemanticKey, list[PositionPolicy]],
    bookings: dict[RecordId, BookingPolicy],
) -> dict[SemanticKey, ActionPosition]:
    action = event.action
    if action is None or action.kind == ActionKind.SYMBOL_CHANGE:
        return {}
    commodities = {action.commodity} | {
        effect.commodity for effect in action.effects if isinstance(effect, UnitsEffect)
    }
    cash_positions = {
        effect.position for effect in action.effects if isinstance(effect, CashEffect)
    }
    result = {}
    accounts = {
        position.account
        for position in locations.get(action.commodity, ())
        if position.validity.applies(event.when)
        and (scope is None or scope.includes(position))
    }
    for key in commodities:
        for custody in locations.get(key, ()):
            if (
                not custody.validity.applies(event.when)
                or custody.account not in accounts
                or (
                    key == action.commodity
                    and scope is not None
                    and not scope.includes(custody)
                )
            ):
                continue
            applicable = [
                policy
                for policy in policies[custody.key]
                if policy.validity.applies(event.when)
            ]
            if len(applicable) != 1 or custody.key in result:
                raise ActionError(FindingCode.BOOKING_POLICY)
            policy = applicable[0]
            if policy.measurement == MeasurementKind.REFERENCE or (
                policy.measurement == MeasurementKind.COST
                and policy.inventory != InventoryMethod.INDIVIDUAL
            ):
                raise ActionError(FindingCode.BOOKING_POLICY)
            booking = bookings.get(policy.booking) if policy.booking else None
            if policy.measurement == MeasurementKind.COST and not _individual_policy(
                policy, booking, event, []
            ):
                raise ActionError(FindingCode.BOOKING_POLICY)
            result[custody.key] = ActionPosition(
                custody,
                policy,
                booking,
            )
    for key in cash_positions - result.keys():
        candidates = [
            custody
            for custody in locations.get(
                next(
                    effect.commodity
                    for effect in action.effects
                    if isinstance(effect, CashEffect) and effect.position == key
                ),
                (),
            )
            if custody.key == key and custody.validity.applies(event.when)
        ]
        applicable = [
            policy for policy in policies[key] if policy.validity.applies(event.when)
        ]
        if len(candidates) != 1 or len(applicable) != 1:
            raise ActionError(FindingCode.ACTION_SETTLEMENT)
        result[key] = ActionPosition(candidates[0], applicable[0], None)
    return result


def _individual_policy(
    policy: PositionPolicy,
    booking: BookingPolicy | None,
    event: Event,
    legs: list[Leg],
) -> bool:
    if booking is None:
        return False
    transit = policy.purpose == PositionPurpose.IN_TRANSIT
    return (
        policy.inventory == InventoryMethod.INDIVIDUAL
        and (
            policy.kind == PositionKind.PROPERTY
            or (transit and policy.kind == PositionKind.CLAIM)
        )
        and (
            not transit
            or all(
                leg.transfer is not None and leg.source_leg is not None for leg in legs
            )
        )
        and policy.position in booking.positions
        and booking.validity.applies(event.when)
        and booking.method
        in {BookingMethod.STRICT, BookingMethod.FIFO, BookingMethod.LIFO}
    )


def _pool_policy(
    position: PositionPolicy,
    booking: BookingPolicy,
    fee: FeePolicy,
    event: Event,
    policies: list[PoolPolicy],
) -> PoolPolicy | None:
    active = [item for item in policies if item.validity.applies(event.when)]
    if (
        len(active) != 1
        or booking.method != BookingMethod.AVERAGE
        or not booking.validity.applies(event.when)
        or position.position not in booking.positions
        or active[0].booking != booking.declaration
        or active[0].pool.treatment != fee.treatment
    ):
        return None
    return active[0]


def _describe(  # noqa: C901, PLR0912, PLR0915 - collect descriptors and policy failures together
    inputs: BookInputs, events: tuple[Event, ...]
) -> tuple[
    tuple[Step, ...],
    dict[RecordId, tuple[CostLeg, ...]],
    dict[RecordId, tuple[Movement, ...]],
    dict[RecordId, tuple[ActionScope | None, dict[SemanticKey, ActionPosition]]],
    tuple[Finding, ...],
]:
    policies: dict[SemanticKey, list[PositionPolicy]] = defaultdict(list)
    for policy in inputs.positions:
        policies[policy.position].append(policy)
    steps = []
    findings = []
    cost_legs = {}
    transfers = {}
    sequences = {item.record: item for item in inputs.source_sequences}
    bookings = {policy.declaration: policy for policy in inputs.bookings}
    scopes = {scope.revision: scope for scope in inputs.action_scopes}
    fees = {policy.declaration: policy for policy in inputs.fees}
    pools: dict[SemanticKey, list[PoolPolicy]] = defaultdict(list)
    identities: dict[SemanticKey, set[tuple[SemanticKey, SemanticKey]]] = defaultdict(
        set
    )
    for item in inputs.pools:
        identities[item.pool.identity].add((item.position, item.pool.currency))
    for item in inputs.pools:
        if len(identities[item.pool.identity]) == 1:
            pools[item.position].append(item)
    action_positions = {}
    locations: dict[SemanticKey, list[Position]] = defaultdict(list)
    for item in inputs.locations:
        locations[item.commodity].append(item)
    for event in events:
        if event.state != EventState.RECOGNIZED or event.kind == EventKind.NOTE:
            continue
        positions: dict[SemanticKey, list[Leg]] = defaultdict(list)
        for leg in event.legs:
            if leg.position is not None:
                positions[leg.position].append(leg)
        changes, costs = [], []
        has_cost = False
        finding_count = len(findings)
        selected = next(
            (
                item.source_record
                for item in event.support
                if item.kind == SupportKind.SELECTED
            ),
            None,
        )
        if selected in inputs.invalid_sequences:
            findings.append(
                Finding(FindingCode.SEQUENCE_EVIDENCE, event.identity, blocking=True)
            )
        if event.action is not None:
            operation = OperationKind.ACTION
            key = SemanticKey(operation.value)
            companion = event.action_movement_source
            sequence = sequences.get(selected) if selected is not None else None
            alternate = sequences.get(companion) if companion is not None else None
            if companion in inputs.invalid_sequences or (
                sequence is not None
                and alternate is not None
                and (
                    (sequence.scope, sequence.domain, sequence.ascending)
                    != (alternate.scope, alternate.domain, alternate.ascending)
                    or not equal(sequence.ordinal, alternate.ordinal)
                )
            ):
                findings.append(
                    Finding(
                        FindingCode.SEQUENCE_EVIDENCE, event.identity, blocking=True
                    )
                )
            footprint = {}
            try:
                scope = action_scope(event.action, event.when, scopes)
                footprint = _action_positions(
                    event, scope, locations, policies, bookings
                )
            except ActionError as error:
                findings.append(Finding(error.code, event.identity, blocking=True))
            else:
                action_positions[event.identity] = scope, footprint
            steps.append(
                Step(
                    child_id(event.identity, RecordKind.STEP, key),
                    event.identity,
                    key,
                    operation,
                    event.when,
                    dict(event.times).get(event.effective_role),
                    (),
                    frozenset(footprint) | positions.keys(),
                    sequence or alternate,
                )
            )
            continue
        for position, legs in positions.items():
            applicable = [
                p for p in policies[position] if p.validity.applies(event.when)
            ]
            if (
                len(applicable) != 1
                or applicable[0].measurement == MeasurementKind.REFERENCE
                or applicable[0].kind == PositionKind.CONTRACT
            ):
                findings.append(
                    Finding(FindingCode.BOOKING_POLICY, event.identity, blocking=True)
                )
                continue
            policy = applicable[0]
            is_cost = policy.measurement == MeasurementKind.COST
            has_cost |= is_cost
            changes.append(
                QuantityChange(
                    position,
                    policy.kind,
                    total(leg.amount for leg in legs),
                    policy.declaration,
                    is_cost,
                )
            )
            if not is_cost:
                continue
            booking = (
                bookings.get(policy.booking) if policy.booking is not None else None
            )
            pooled = policy.inventory == InventoryMethod.POOLED
            if booking is None or (
                not pooled and not _individual_policy(policy, booking, event, legs)
            ):
                findings.append(
                    Finding(FindingCode.BOOKING_POLICY, event.identity, blocking=True)
                )
                continue
            fee = fees.get(booking.fees)
            if fee is None or not fee.validity.applies(event.when):
                findings.append(
                    Finding(FindingCode.FEE_POLICY, event.identity, blocking=True)
                )
                continue
            pool = (
                _pool_policy(policy, booking, fee, event, pools[position])
                if pooled
                else None
            )
            if pooled and (
                pool is None
                or (
                    policy.purpose == PositionPurpose.IN_TRANSIT
                    and any(
                        leg.transfer is None or leg.source_leg is None for leg in legs
                    )
                )
            ):
                findings.append(
                    Finding(FindingCode.POOL_POLICY, event.identity, blocking=True)
                )
                continue
            costs.extend(
                CostLeg(
                    child_id(event.identity, RecordKind.LEG, leg.key),
                    leg,
                    position,
                    booking,
                    fee,
                    pool.for_leg(leg) if pool is not None else None,
                )
                for leg in legs
            )
        operation = _operation(event, tuple(costs), has_cost=has_cost)
        pairs = movements(tuple(costs)) if operation == OperationKind.TRANSFER else None
        if pairs:
            transfers[event.identity] = pairs
        elif operation == OperationKind.TRANSFER:
            findings.append(
                Finding(FindingCode.TRANSFER_INVENTORY, event.identity, blocking=True)
            )
        if operation is None:
            if len(findings) == finding_count:
                findings.append(
                    Finding(FindingCode.BOOKING_SHAPE, event.identity, blocking=True)
                )
            operation = OperationKind.QUANTITY
        key = SemanticKey(operation.value)
        steps.append(
            Step(
                child_id(event.identity, RecordKind.STEP, key),
                event.identity,
                key,
                operation,
                event.when,
                dict(event.times).get(event.effective_role),
                tuple(changes),
                frozenset(positions.keys() - {change.position for change in changes}),
                sequences.get(selected) if selected is not None else None,
                frozenset(
                    location(cost)
                    for pair in pairs
                    for cost in (pair.source, pair.target)
                    if cost.leg.source_leg is not None
                )
                if pairs
                else frozenset(),
            )
        )
        cost_legs[event.identity] = tuple(costs)
    return tuple(steps), cost_legs, transfers, action_positions, tuple(findings)


def _operation(
    event: Event, costs: tuple[CostLeg, ...], *, has_cost: bool
) -> OperationKind | None:
    if len({leg.key for leg in event.legs}) != len(event.legs) or any(
        leg.role == PostingRole.BOOK_RESULT for leg in event.legs
    ):
        return None
    if event.kind == EventKind.OPENING:
        if any(leg.matches or leg.components for leg in event.legs):
            return None
        return OperationKind.OPENING
    if not has_cost:
        if len({leg.commodity for leg in event.legs}) > 1 or any(
            leg.components or leg.matches for leg in event.legs
        ):
            return None
        return OperationKind.QUANTITY
    if any(cost.leg.transfer is not None for cost in costs):
        return OperationKind.TRANSFER
    if not is_exchange(event.legs) or len(costs) != 1:
        return None
    cost = costs[0].leg
    if cost.role != PostingRole.PRINCIPAL or not cost.amount.rational().numerator:
        return None
    if any(
        leg.matches and (leg != cost or cost.amount.rational().numerator > 0)
        for leg in event.legs
    ):
        return None
    return (
        OperationKind.REDUCTION
        if cost.amount.rational().numerator < 0
        else OperationKind.POOL_ENTRY
        if costs[0].pool is not None
        else OperationKind.ACQUISITION
    )


def _causality(  # noqa: C901, PLR0912 - opening and transfer precedence share one graph owner
    steps: tuple[Step, ...], resolution: Resolution
) -> tuple[Dependency, ...]:
    by_event = {step.event: step for step in steps}
    positions: dict[SemanticKey, list[Step]] = defaultdict(list)
    for step in steps:
        for position in step.footprint:
            positions[position].append(step)
    edges = set()
    for members in positions.values():
        openings = [s for s in members if s.operation == OperationKind.OPENING]
        for opening in openings:
            for step in members:
                if (
                    step.operation != OperationKind.OPENING
                    and step.when == opening.when
                ):
                    edges.add(
                        Dependency(
                            opening.identity, step.identity, ConstraintKind.CAUSALITY
                        )
                    )
    posting_events = {
        child_id(event.identity, RecordKind.LEG, leg.key): event.identity
        for event in resolution.events
        for leg in event.legs
    }
    for link in resolution.links:
        outgoing = set()
        incoming = set()
        for member in link.members:
            if member.role not in {MemberRole.OUTGOING, MemberRole.INCOMING}:
                continue
            if not isinstance(member.identity, RecordId):
                message = "transfer_posting_identity_required"
                raise TypeError(message)
            target = outgoing if member.role == MemberRole.OUTGOING else incoming
            target.add(posting_events[member.identity])
        for before in outgoing:
            for after in incoming:
                if before != after and before in by_event and after in by_event:
                    edges.add(
                        Dependency(
                            by_event[before].identity,
                            by_event[after].identity,
                            ConstraintKind.CAUSALITY,
                        )
                    )
    return tuple(edges)


def _weight_kind(leg: Leg, categories: dict[SemanticKey, CategoryKind]) -> WeightKind:
    if leg.role == PostingRole.BOOK_RESULT:
        return WeightKind.BOOK_RESULT
    if leg.role == PostingRole.ROUNDING:
        return WeightKind.ROUNDING
    if leg.kind == LegKind.BOUNDARY:
        if categories.get(leg.category) == CategoryKind.EXPENSE or leg.role in {
            PostingRole.COMMISSION,
            PostingRole.FEE,
            PostingRole.TAX_WITHHELD,
            PostingRole.ACCRUED_INTEREST,
            PostingRole.BORROW_FEE,
        }:
            return WeightKind.EXPENSE
        return WeightKind.PRINCIPAL
    return (
        WeightKind.PRINCIPAL
        if leg.role == PostingRole.PRINCIPAL
        else WeightKind.CONSIDERATION
    )


def _event_cost(  # noqa: PLR0913 - explicit inputs for each operation
    step: Step,
    event: Event,
    costs: tuple[CostLeg, ...],
    opening: tuple[OpeningLot, ...],
    *,
    positions: dict[BalanceKey, Holdings],
    pools: dict[BalanceKey, Holding[Pool]],
    policies: dict[RecordId, PoolPolicy],
    review: BookingReview,
) -> tuple[tuple[CostLeg, CostResult], ...]:
    if step.operation == OperationKind.OPENING:
        return _open_costs(step, costs, opening, pools, policies)
    if not costs:
        return ()
    (cost,) = costs
    if step.operation in {OperationKind.ACQUISITION, OperationKind.POOL_ENTRY}:
        return (
            (
                cost,
                _contribution(step, cost, acquire(step, event, cost), pools, policies),
            ),
        )
    if cost.pool is not None:
        held = require_available(step, cost, pools.get(location(cost)))
        return ((cost, reduce(step, event, cost, (), None, pool=held)),)
    available = candidates(positions.get(location(cost), {}))
    selected = review.select(step, cost, available, automatic=False)
    return (
        (
            cost,
            reduce(
                step,
                event,
                cost,
                available,
                selected,
            ),
        ),
    )


def _open_costs(
    step: Step,
    costs: tuple[CostLeg, ...],
    opening: tuple[OpeningLot, ...],
    pools: dict[BalanceKey, Holding[Pool]],
    policies: dict[RecordId, PoolPolicy],
) -> tuple[tuple[CostLeg, CostResult], ...]:
    pending = {key: pools[key] for cost in costs if (key := location(cost)) in pools}
    effects = []
    for cost in costs:
        opened = open_lots(
            step,
            cost,
            tuple(item for item in opening if item.posting_key == cost.leg.key),
        )
        effect = _contribution(step, cost, opened, pending, policies)
        for holding in effect.pool_updates:
            update_pool(pending, location(cost), holding)
        effects.append((cost, effect))
    return tuple(effects)


def _contribution(
    step: Step,
    cost: CostLeg,
    acquired: CostResult,
    pools: dict[BalanceKey, Holding[Pool]],
    policies: dict[RecordId, PoolPolicy],
) -> CostResult:
    if cost.pool is None:
        return acquired
    return contribute(
        step, cost, policies[cost.pool.declaration], acquired, pools.get(location(cost))
    )


def _weights(
    event: Event,
    cost: tuple[CostResult, ...],
    categories: dict[SemanticKey, CategoryKind],
) -> tuple[Weight, ...]:
    unweighted = {posting for result in cost for posting in result.unweighted}
    return (
        *(weight for result in cost for weight in result.weights),
        *(
            Weight(
                posting,
                SemanticKey("consideration"),
                _weight_kind(leg, categories),
                leg.amount,
                leg.commodity,
                leg.transfer,
            )
            for leg in event.legs
            for posting in (child_id(event.identity, RecordKind.LEG, leg.key),)
            if posting not in unweighted
        ),
    )


def _balanced(weights: tuple[Weight, ...]) -> bool:
    amounts = defaultdict(list)
    for weight in weights:
        amounts[weight.commodity].append(weight.amount)
    return all(not total(values).rational().numerator for values in amounts.values())


@dataclass(frozen=True, slots=True)
class _SettlementTarget:
    event: RecordId
    posting: RecordId
    decision: RecordId | None


def _action_cash(event: Event) -> CashEffect | None:
    if event.action is None:
        return None
    terms = tuple(
        effect for effect in event.action.effects if isinstance(effect, CashEffect)
    )
    return terms[0] if len(terms) == 1 else None


def _settlement_target(event: Event) -> _SettlementTarget | None:
    action = event.action
    if action is None or action.settlement is None:
        return None
    ref = action.settlement
    identity = event_id(event.identity.entity, ref.event)
    return _SettlementTarget(
        identity, child_id(identity, RecordKind.LEG, ref.posting), None
    )


def _settlement_targets(
    resolution: Resolution, events: dict[RecordId, Event]
) -> tuple[dict[RecordId, _SettlementTarget], frozenset[RecordId]]:
    candidates: dict[RecordId, list[_SettlementTarget]] = defaultdict(list)
    for event in events.values():
        if (
            event.state == EventState.RECOGNIZED
            and (target := _settlement_target(event)) is not None
            and target.event in events
        ):
            candidates[event.identity].append(target)
    reviewed = tuple(
        link for link in resolution.links if link.kind == LinkKind.ACTION_SETTLEMENT
    )
    if reviewed:
        posting_events = {
            child_id(event.identity, RecordKind.LEG, leg.key): event.identity
            for event in events.values()
            for leg in event.legs
        }
        for link in reviewed:
            action, cash = (member.identity for member in link.members)
            if not isinstance(action, RecordId) or not isinstance(cash, RecordId):
                message = "action settlement requires record identities"
                raise TypeError(message)
            if action in events and events[action].state == EventState.RECOGNIZED:
                # The guarded cash leg can subsequently be blocked by another decision.
                candidates[action].append(
                    _SettlementTarget(
                        posting_events.get(cash, action), cash, link.decision
                    )
                )
    claimed: dict[RecordId, int] = defaultdict(int)
    clearings: dict[tuple[RecordId, SemanticKey], int] = defaultdict(int)
    for action, targets in candidates.items():
        cash = _action_cash(events[action])
        for target in targets:
            claimed[target.posting] += 1
            if cash is not None:
                clearings[target.event, cash.position] += 1
    selected = {
        action: targets[0]
        for action, targets in candidates.items()
        if len(targets) == 1
        and events[targets[0].event].state == EventState.RECOGNIZED
        and targets[0].event != action
        and claimed[targets[0].posting] == 1
        and (cash := _action_cash(events[action])) is not None
        and clearings[targets[0].event, cash.position] == 1
    }
    return selected, frozenset(candidates.keys() - selected.keys())


def _normalize_payment(
    inputs: BookInputs, action: Event, target: Event, descriptor: _SettlementTarget
) -> tuple[Event, frozenset[RecordId]]:
    cash = _action_cash(action)
    if cash is None or target.kind != EventKind.TRANSACTION:
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    observed = next(
        (
            leg
            for leg in target.legs
            if child_id(target.identity, RecordKind.LEG, leg.key) == descriptor.posting
        ),
        None,
    )
    if (
        observed is None
        or observed.kind != LegKind.POSITION
        or observed.commodity != cash.commodity
        or observed.position == cash.position
        or observed.amount.rational().numerator <= 0
        or observed.transfer is not None
    ):
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    stated = tuple(leg for leg in target.legs if leg.position == cash.position)
    matched = {observed.key, *(leg.key for leg in stated)}
    boundaries = tuple(leg for leg in target.legs if leg.source_leg in matched)
    if any(leg.kind != LegKind.BOUNDARY or leg.corrections for leg in boundaries):
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    shadowed = frozenset(rule for leg in boundaries for rule in leg.rules)
    if stated:
        if (
            len(stated) != 1
            or stated[0].commodity != cash.commodity
            or not equal(stated[0].amount, negate(observed.amount))
        ):
            raise ActionError(FindingCode.ACTION_SETTLEMENT)
        return (
            replace(
                target, legs=tuple(leg for leg in target.legs if leg not in boundaries)
            ),
            shadowed,
        )
    receivables = tuple(
        position
        for position in inputs.locations
        if position.key == cash.position
        and position.commodity == cash.commodity
        and position.validity.applies(target.when)
    )
    if (
        len(receivables) != 1
        or len(boundaries) != 1
        or not equal(boundaries[0].amount, negate(observed.amount))
    ):
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    (receivable,), (boundary,) = receivables, boundaries
    clearing = replace(
        boundary,
        kind=LegKind.POSITION,
        account=receivable.account,
        position=receivable.key,
        category=None,
        role=PostingRole.CASH,
        policy=receivable.declaration,
        rules=(),
    )
    return (
        replace(
            target,
            legs=tuple(clearing if leg == boundary else leg for leg in target.legs),
        ),
        shadowed,
    )


def _payment_events(
    inputs: BookInputs,
    events: dict[RecordId, Event],
    settlements: dict[RecordId, _SettlementTarget],
) -> tuple[Finding, ...]:
    findings = []
    for action, target in settlements.items():
        try:
            events[target.event], shadowed = _normalize_payment(
                inputs, events[action], events[target.event], target
            )
        except ActionError as error:
            findings.append(Finding(error.code, action, blocking=True))
        else:
            findings.extend(
                Finding(FindingCode.RULE_SHADOWED, revision, blocking=False)
                for revision in sorted(shadowed, key=lambda rule: rule.value)
            )
    return tuple(findings)


def _settlement(
    event: Event,
    target: Event,
    descriptor: _SettlementTarget,
    step: Step,
) -> Application:
    action = event.action
    cash = _action_cash(event)
    if action is None or cash is None:
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    observed = next(
        (
            leg
            for leg in target.legs
            if child_id(target.identity, RecordKind.LEG, leg.key) == descriptor.posting
        ),
        None,
    )
    recognized = next(
        (leg for leg in event.legs if leg.position == cash.position), None
    )
    if (
        target.kind != EventKind.TRANSACTION
        or target.state != EventState.RECOGNIZED
        or target.when < event.when
        or (action.payment is not None and target.when != action.payment)
        or observed is None
        or recognized is None
        or observed.kind != LegKind.POSITION
        or observed.position == recognized.position
        or observed.commodity != recognized.commodity
        or not equal(observed.amount, recognized.amount)
        or not any(
            leg.position == recognized.position
            and leg.commodity == recognized.commodity
            and equal(leg.amount, negate(recognized.amount))
            for leg in target.legs
        )
    ):
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    effect = child_id(action_id(event.identity), RecordKind.EFFECT, cash.key)
    return Application(
        effect,
        descriptor.posting,
        TargetKind.POSTING,
        step.identity,
        ApplicationRole.SETTLEMENT,
        descriptor.decision,
    )


def book(  # noqa: C901, PLR0912, PLR0915 - one atomic commit point per ordered event
    inputs: BookInputs, resolution: Resolution, decisions: tuple[Decision, ...] = ()
) -> Book:
    """Prove order, replay inventory, and publish only complete determinations."""
    events = {event.identity: event for event in resolution.events}
    settlements, invalid_settlements = _settlement_targets(resolution, events)
    payment_findings = _payment_events(inputs, events, settlements)
    steps, costs, transfers, action_positions, findings = _describe(
        inputs, tuple(events.values())
    )
    invalid_events = {f.scope for f in (*findings, *payment_findings) if f.blocking}
    review = BookingReview(decisions)
    edges, rejected = review.precedence(steps, events)
    by_event = {step.event: step for step in steps}
    ordering = order(
        steps,
        (
            *_causality(steps, resolution),
            *edges,
            *(
                Dependency(
                    by_event[identity].identity,
                    by_event[target.event].identity,
                    ConstraintKind.CAUSALITY,
                )
                for identity, target in settlements.items()
                if identity in by_event and target.event in by_event
            ),
        ),
        invalid=rejected | {s.identity for s in steps if s.event in invalid_events},
    )
    categories = {category.key: category.kind for category in inputs.categories}
    openings: dict[RecordId, list[OpeningLot]] = defaultdict(list)
    for opening in inputs.openings:
        openings[opening.event].append(opening)
    parents: dict[RecordId, set[RecordId]] = defaultdict(set)
    for edge in ordering.dependencies:
        parents[edge.after].add(edge.before)
    blocked_steps = set(ordering.blocked)
    positions: dict[BalanceKey, Holdings] = defaultdict(dict)
    pools: dict[BalanceKey, Holding[Pool]] = {}
    pool_policies = {policy.pool.declaration: policy for policy in inputs.pools}
    quantities: dict[SemanticKey, ExactDecimal] = {}
    action_delta: dict[SemanticKey, BoundedRational] = defaultdict(
        lambda: BoundedRational(0, 1, 0)
    )
    unsafe: dict[RecordId, frozenset[SemanticKey]] = {}
    arrivals: dict[SemanticKey, int] = defaultdict(int)
    origins: dict[SemanticKey, set[RecordId]] = defaultdict(set)
    for pairs in transfers.values():
        for pair in pairs:
            if pair.arrival:
                arrivals[pair.link] += 1
    replay_findings, issues = [], []
    sequence, weights, results, changes = [], [], [], []
    actions = []
    settlement_applications = []
    for step in ordering.steps:
        if parents[step.identity] & blocked_steps:
            blocked_steps.add(step.identity)
            continue
        failures = {
            position: code
            for position, bound in ordering.action_dependent.get(
                step.identity, {}
            ).items()
            if (code := bound.failure(action_delta[position])) is not None
        }
        if failures:
            unsafe[step.identity] = frozenset(failures)
            code = (
                FindingCode.PROPERTY_NEGATIVE
                if FindingCode.PROPERTY_NEGATIVE in failures.values()
                else FindingCode.MISSING_ORDER
            )
            replay_findings.append(Finding(code, step.identity, blocking=True))
            blocked_steps.add(step.identity)
            continue
        event = events[step.event]
        if step.operation == OperationKind.ACTION:
            try:
                if event.identity in invalid_settlements:
                    raise ActionError(FindingCode.ACTION_SETTLEMENT)  # noqa: TRY301 - reject before replay
                scope, footprint = action_positions[event.identity]
                applied = apply_action(
                    step,
                    event,
                    footprint,
                    scope,
                    holdings=positions,
                    quantities=quantities,
                )
                if any(
                    leg.role == PostingRole.BOOK_RESULT
                    and leg.category not in categories
                    for leg in applied.event.legs
                ):
                    raise ActionError(FindingCode.BOOKING_POLICY)  # noqa: TRY301 - reject before commit
                if (settlement := settlements.get(event.identity)) is not None:
                    if settlement.event not in by_event:
                        raise ActionError(FindingCode.ACTION_SETTLEMENT)  # noqa: TRY301 - no financial payment step
                    settlement_applications.append(
                        _settlement(
                            applied.event,
                            events[settlement.event],
                            settlement,
                            by_event[settlement.event],
                        )
                    )
            except (ActionError, ArithmeticDomainError, NumericLimitError) as error:
                code = (
                    error.code
                    if isinstance(error, ActionError)
                    else FindingCode.ACTION_UNITS
                )
                replay_findings.append(Finding(code, event.identity, blocking=True))
                blocked_steps.add(step.identity)
                continue
            for position, holding in applied.updates:
                balance = positions[position, None]
                if holding.units.rational().numerator:
                    balance[holding.asset.identity] = holding
                else:
                    del balance[holding.asset.identity]
            for leg in applied.event.legs:
                if (
                    leg.position is not None
                    and footprint[leg.position].policy.measurement
                    == MeasurementKind.QUANTITY
                ):
                    quantities[leg.position] = total(
                        (quantities.get(leg.position, ZERO), leg.amount)
                    )
                    action_delta[leg.position] = action_delta[leg.position].add(
                        leg.amount.rational()
                    )
            events[event.identity] = applied.event
            sequence.append(step)
            weights.extend(applied.weights)
            changes.extend(applied.changes)
            actions.append(applied)
            continue
        active_openings = tuple(
            item for item in openings[step.event] if item.validity.applies(step.when)
        )
        if active_openings and (
            step.operation != OperationKind.OPENING
            or {item.posting_key for item in active_openings}
            - {cost.leg.key for cost in costs[event.identity]}
        ):
            replay_findings.append(
                Finding(FindingCode.OPENING_LOTS, event.identity, blocking=True)
            )
            blocked_steps.add(step.identity)
            continue
        try:
            cost_effects = (
                transfer(
                    step,
                    transfers[step.event],
                    positions,
                    pools=pools,
                    arrivals=arrivals,
                    origins=origins,
                    review=review,
                )
                if step.operation == OperationKind.TRANSFER
                else _event_cost(
                    step,
                    event,
                    costs[event.identity],
                    active_openings,
                    positions=positions,
                    pools=pools,
                    policies=pool_policies,
                    review=review,
                )
            )
        except InventoryBlockedError as error:
            issues.extend(error.issues)
            replay_findings.extend(
                Finding(issue.code, issue.posting, blocking=True)
                for issue in error.issues
            )
            blocked_steps.add(step.identity)
            continue
        effects = tuple(effect for _, effect in cost_effects)
        derived = tuple(
            effect.result for effect in effects if effect.result is not None
        )
        if any(leg.category not in categories for leg in derived):
            replay_findings.append(
                Finding(FindingCode.BOOKING_POLICY, event.identity, blocking=True)
            )
            blocked_steps.add(step.identity)
            continue
        booked_event = (
            replace(event, legs=(*event.legs, *derived)) if derived else event
        )
        event_weights = _weights(booked_event, effects, categories)
        if not _balanced(event_weights):
            replay_findings.append(
                Finding(FindingCode.BOOKING_BALANCE, event.identity, blocking=True)
            )
            blocked_steps.add(step.identity)
            continue
        for cost, effect in cost_effects:
            if cost.pool is None:
                update(positions[location(cost)], effect)
            for holding in effect.pool_updates:
                update_pool(pools, location(cost), holding)
            issues.extend(effect.issues)
            if (
                step.operation == OperationKind.TRANSFER
                and cost.leg.source_leg is None
                and (link := cost.leg.transfer_key) is not None
                and int(cost.leg.amount.coefficient) < 0
                and cost.pool is None
            ):
                origins[link].update(
                    holding.asset.identity for holding in effect.updates
                )
        events[step.event] = booked_event
        if action_positions:
            for change in step.changes:
                if not change.cost_measured:
                    key = change.position
                    quantities[key] = total((quantities.get(key, ZERO), change.amount))
        sequence.append(step)
        weights.extend(event_weights)
        results.extend(effects)
        changes.extend(change for result in effects for change in result.changes)
    blocked = {step.event for step in steps if step.identity in blocked_steps}
    checks = ordering.commutativity
    if unsafe:
        checks = tuple(
            replace(
                check, passed=False, unsafe_positions=check.unsafe_positions | failed
            )
            if (
                failed := frozenset(
                    position for key in check.steps for position in unsafe.get(key, ())
                )
            )
            else check
            for check in checks
        )
    receipts = review.finish()
    booked = replace(
        resolution,
        findings=(
            *(
                finding
                for finding in resolution.findings
                if finding.code != FindingCode.UNCLASSIFIED
                or not isinstance(finding.scope, RecordId)
                or finding.scope not in events
                or any(
                    leg.kind == LegKind.BOUNDARY and leg.category is None
                    for leg in events[finding.scope].legs
                )
            ),
            *payment_findings,
            *findings,
            *ordering.findings,
            *replay_findings,
            *review.findings,
            *(
                Finding(issue.code, issue.posting, blocking=False)
                for issue in issues
                if not issue.blocking
            ),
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
    return Book(
        booked,
        replace(
            ordering,
            steps=tuple(sequence),
            blocked=frozenset(blocked_steps),
            commutativity=checks,
        ),
        tuple(weights),
        tuple(changes),
        tuple(fee for result in results for fee in result.fee_allocations),
        tuple(
            disposal for result in (*results, *actions) for disposal in result.disposals
        ),
        tuple(issues),
        tuple(review.targets),
        receipts,
        (
            *(application for action in actions for application in action.applications),
            *(
                application
                for application in settlement_applications
                if application.step not in blocked_steps
            ),
        ),
        tuple(conversion for result in results for conversion in result.conversions),
    )
