"""Describe each recognized event as one ordered booking step."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from jbt.domain.identity import child_id
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import (
    BookingMethod,
    InventoryMethod,
    MeasurementKind,
    OperationKind,
    PostingRole,
)
from jbt.domain.quantity import EventState, equal, is_negative, total
from jbt.model.booking.action_terms import ActionError, action_footprint, action_scope
from jbt.model.booking.policy import supports_individual
from jbt.model.booking.records import CostLeg
from jbt.model.booking.steps import ConstraintKind, Dependency, QuantityChange, Step
from jbt.model.booking.transfers import movements
from jbt.model.events import EventKind, is_exchange
from jbt.model.findings import Finding, FindingCode
from jbt.model.policy import PositionPurpose
from jbt.model.resolution import MemberRole

if TYPE_CHECKING:
    from jbt.domain.actions import CorporateAction
    from jbt.model.booking.action_terms import ActionPosition
    from jbt.model.booking.policy import (
        ActionScope,
        BookingPolicy,
        FeePolicy,
        PolicyIndex,
        PoolPolicy,
        PositionPolicy,
    )
    from jbt.model.booking.transfers import Movement
    from jbt.model.events import Event, Leg
    from jbt.model.resolution import Resolution


@dataclass(slots=True)
class Description:
    """Steps and the operands each step books, with policy failures."""

    steps: list[Step] = field(default_factory=list)
    costs: dict[RecordId, tuple[CostLeg, ...]] = field(default_factory=dict)
    transfers: dict[RecordId, tuple[Movement, ...]] = field(default_factory=dict)
    actions: dict[
        RecordId, tuple[ActionScope | None, dict[SemanticKey, ActionPosition]]
    ] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)

    def block(self, code: FindingCode, event: Event) -> None:
        """Record a blocking policy failure for an event."""
        self.findings.append(Finding(code, event.identity, blocking=True))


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


def _position_costs(
    index: PolicyIndex,
    description: Description,
    event: Event,
    policy: PositionPolicy,
    legs: list[Leg],
) -> list[CostLeg]:
    """Pair cost-measured postings with their booking and fee policies."""
    booking = index.bookings.get(policy.booking) if policy.booking is not None else None
    pooled = policy.inventory == InventoryMethod.POOLED
    if booking is None or (
        not pooled and not supports_individual(policy, booking, event.when, legs)
    ):
        description.block(FindingCode.BOOKING_POLICY, event)
        return []
    fee = index.fees.get(booking.fees)
    if fee is None or not fee.validity.applies(event.when):
        description.block(FindingCode.FEE_POLICY, event)
        return []
    pool = (
        _pool_policy(policy, booking, fee, event, index.pools[policy.position])
        if pooled
        else None
    )
    if pooled and (
        pool is None
        or (
            policy.purpose == PositionPurpose.IN_TRANSIT
            and any(leg.transfer is None or leg.source_leg is None for leg in legs)
        )
    ):
        description.block(FindingCode.POOL_POLICY, event)
        return []
    return [
        CostLeg(
            child_id(event.identity, RecordKind.LEG, leg.key),
            leg,
            policy.position,
            booking,
            fee,
            pool.for_leg(leg) if pool is not None else None,
        )
        for leg in legs
    ]


def _quantity_shape(legs: tuple[Leg, ...]) -> bool:
    if is_exchange(legs):
        return not any(leg.matches or leg.transfer is not None for leg in legs)
    return len({leg.commodity for leg in legs}) <= 1 and not any(
        leg.components or leg.matches for leg in legs
    )


def _operation(
    event: Event, costs: tuple[CostLeg, ...], *, has_cost: bool
) -> OperationKind | None:
    """Classify the event's one supported booking shape, if any."""
    if len({leg.key for leg in event.legs}) != len(event.legs) or any(
        leg.role == PostingRole.BOOK_RESULT for leg in event.legs
    ):
        return None
    if event.kind == EventKind.OPENING:
        if any(leg.matches or leg.components for leg in event.legs):
            return None
        return OperationKind.OPENING
    if not has_cost:
        return OperationKind.QUANTITY if _quantity_shape(event.legs) else None
    if any(cost.leg.transfer is not None for cost in costs):
        return OperationKind.TRANSFER
    if not is_exchange(event.legs) or len(costs) != 1:
        return None
    cost = costs[0].leg
    if cost.role != PostingRole.PRINCIPAL or not cost.amount.rational().numerator:
        return None
    if any(
        leg.matches and (leg != cost or not is_negative(cost.amount))
        for leg in event.legs
    ):
        return None
    if is_negative(cost.amount):
        return OperationKind.REDUCTION
    return (
        OperationKind.POOL_ENTRY
        if costs[0].pool is not None
        else OperationKind.ACQUISITION
    )


def _step(event: Event, operation: OperationKind) -> Step:
    key = SemanticKey(operation.value)
    return Step(
        child_id(event.identity, RecordKind.STEP, key),
        event.identity,
        key,
        operation,
        event.when,
        dict(event.times).get(event.effective_role),
        (),
        frozenset(),
    )


def _action_step(
    index: PolicyIndex,
    description: Description,
    event: Event,
    action: CorporateAction,
    positions: frozenset[SemanticKey],
) -> None:
    selected = event.selected_source
    companion = event.action_movement_source
    sequence = index.sequences.get(selected) if selected is not None else None
    alternate = index.sequences.get(companion) if companion is not None else None
    if companion in index.inputs.invalid_sequences or (
        sequence is not None
        and alternate is not None
        and (
            (sequence.scope, sequence.domain, sequence.ascending)
            != (alternate.scope, alternate.domain, alternate.ascending)
            or not equal(sequence.ordinal, alternate.ordinal)
        )
    ):
        description.block(FindingCode.SEQUENCE_EVIDENCE, event)
    footprint = {}
    try:
        scope = action_scope(action, event.when, index.scopes)
        footprint = action_footprint(index, event, scope)
    except ActionError as error:
        description.block(error.code, event)
    else:
        description.actions[event.identity] = scope, footprint
    description.steps.append(
        replace(
            _step(event, OperationKind.ACTION),
            unresolved_positions=frozenset(footprint) | positions,
            source_sequence=sequence or alternate,
        )
    )


def _movement_step(
    index: PolicyIndex,
    description: Description,
    event: Event,
    positions: dict[SemanticKey, list[Leg]],
    found: int,
) -> None:
    changes, costs = [], []
    has_cost = False
    for position, legs in positions.items():
        policy = index.position_policy(position, event.when)
        if policy is None:
            description.block(FindingCode.BOOKING_POLICY, event)
            continue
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
        if is_cost:
            costs.extend(_position_costs(index, description, event, policy, legs))
    operation = _operation(event, tuple(costs), has_cost=has_cost)
    pairs = movements(tuple(costs)) if operation == OperationKind.TRANSFER else None
    if pairs:
        description.transfers[event.identity] = pairs
    elif operation == OperationKind.TRANSFER:
        description.block(FindingCode.TRANSFER_INVENTORY, event)
    if operation is None:
        if len(description.findings) == found:
            description.block(FindingCode.BOOKING_SHAPE, event)
        operation = OperationKind.QUANTITY
    selected = event.selected_source
    description.steps.append(
        replace(
            _step(event, operation),
            changes=tuple(changes),
            unresolved_positions=frozenset(
                positions.keys() - {change.position for change in changes}
            ),
            source_sequence=index.sequences.get(selected)
            if selected is not None
            else None,
            transit_balances=frozenset(
                cost.location
                for pair in pairs or ()
                for cost in (pair.source, pair.target)
                if cost.leg.source_leg is not None
            ),
        )
    )
    description.costs[event.identity] = tuple(costs)


def describe(index: PolicyIndex, events: tuple[Event, ...]) -> Description:
    """Collect descriptors and policy failures together."""
    description = Description()
    for event in events:
        if event.state != EventState.RECOGNIZED or event.kind == EventKind.NOTE:
            continue
        positions: dict[SemanticKey, list[Leg]] = defaultdict(list)
        for leg in event.legs:
            if leg.position is not None:
                positions[leg.position].append(leg)
        found = len(description.findings)
        if event.selected_source in index.inputs.invalid_sequences:
            description.block(FindingCode.SEQUENCE_EVIDENCE, event)
        if event.action is not None:
            _action_step(index, description, event, event.action, frozenset(positions))
        else:
            _movement_step(index, description, event, positions, found)
    return description


def causality(
    steps: tuple[Step, ...], resolution: Resolution
) -> tuple[Dependency, ...]:
    """Openings precede same-day use; transfers depart before they arrive."""
    by_event = {step.event: step for step in steps}
    positions: dict[SemanticKey, list[Step]] = defaultdict(list)
    for step in steps:
        for position in step.footprint:
            positions[position].append(step)
    edges = set()
    for members in positions.values():
        openings = [s for s in members if s.operation == OperationKind.OPENING]
        edges.update(
            Dependency(opening.identity, step.identity, ConstraintKind.CAUSALITY)
            for opening in openings
            for step in members
            if step.operation != OperationKind.OPENING and step.when == opening.when
        )
    posting_events = {
        event.leg_id(leg): event.identity
        for event in resolution.events
        for leg in event.legs
    }
    for link in resolution.links:
        sides = {MemberRole.OUTGOING: set(), MemberRole.INCOMING: set()}
        for member in link.members:
            if member.role not in sides:
                continue
            if not isinstance(member.identity, RecordId):
                message = "transfer_posting_identity_required"
                raise TypeError(message)
            sides[member.role].add(posting_events[member.identity])
        edges.update(
            Dependency(
                by_event[before].identity,
                by_event[after].identity,
                ConstraintKind.CAUSALITY,
            )
            for before in sides[MemberRole.OUTGOING]
            for after in sides[MemberRole.INCOMING]
            if before != after and before in by_event and after in by_event
        )
    return tuple(edges)
