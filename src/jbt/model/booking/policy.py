"""Declared booking operands: position, lot, fee, pool, and action policy."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.identity import transit_pool_id
from jbt.domain.inventory import (
    BookingMethod,
    CarryingComponent,
    CategoryKind,
    FeeMethod,
    FeeTreatment,
    InventoryMethod,
    MeasurementKind,
    Money,
    PositionKind,
)
from jbt.model.policy import Position, PositionPurpose, Validity

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from datetime import date

    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.domain.numbers import ExactDecimal, RoundingPolicy
    from jbt.domain.time import TimeRole
    from jbt.model.events import Leg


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
class BookingPolicy:
    """An exact policy revision governing dated replay."""

    declaration: RecordId
    positions: frozenset[SemanticKey]
    method: BookingMethod
    date_role: TimeRole
    rounding: RoundingPolicy
    fees: RecordId
    result_category: SemanticKey | None
    validity: Validity


@dataclass(frozen=True, slots=True)
class StatedFeeSlice:
    """Explicit attribution keyed by source and stable target identities."""

    source: RecordId
    target: RecordId
    money: Money[SemanticKey]


@dataclass(frozen=True, slots=True)
class FeePolicy:
    """Policy for fee attribution, separate from lot selection."""

    declaration: RecordId
    method: FeeMethod
    treatment: FeeTreatment
    rounding: RoundingPolicy
    slices: tuple[StatedFeeSlice, ...]
    validity: Validity


@dataclass(frozen=True, slots=True)
class OpeningFee:
    """One historical fee retained as its own lineage."""

    key: SemanticKey
    money: Money[SemanticKey]
    treatment: FeeTreatment


@dataclass(frozen=True, slots=True)
class OpeningLot:
    """Prior acquisition evidence, not an inventory movement."""

    declaration: RecordId
    event: RecordId
    posting_key: SemanticKey
    position: SemanticKey
    origin: SemanticKey
    units: ExactDecimal
    acquired: date | None
    currency: SemanticKey | None
    principal: Money[SemanticKey] | None
    fees: tuple[OpeningFee, ...]
    fees_complete: bool
    broker_lot: str | None
    validity: Validity


@dataclass(frozen=True, slots=True)
class Pool:
    """A declared balance, partitioned by reviewed transfer in transit."""

    identity: SemanticKey
    currency: SemanticKey
    declaration: RecordId
    transfer: RecordId | None
    rounding: RoundingPolicy
    treatment: FeeTreatment
    eligible: frozenset[RecordId]


@dataclass(frozen=True, slots=True)
class Quote:
    """Component-specific rate in target units per source unit."""

    source: SemanticKey
    target: SemanticKey
    rate: ExactDecimal
    rounding: RoundingPolicy
    evidence: tuple[RecordId, ...]

    def convert(self, amount: ExactDecimal) -> ExactDecimal:
        """Round once in the target component's denomination."""
        return amount.rational().multiply(self.rate.rational()).round(self.rounding)


@dataclass(frozen=True, slots=True)
class PoolPolicy:
    """A dated declaration with explicit contribution eligibility."""

    pool: Pool
    position: SemanticKey
    booking: RecordId
    validity: Validity
    quotes: Mapping[tuple[RecordId, CarryingComponent], Quote]

    def for_leg(self, leg: Leg) -> Pool:
        """Transit gets a distinct published balance per stable transfer key."""
        if leg.source_leg is None:
            return self.pool
        if leg.transfer_key is None or leg.transfer is None:
            message = "transit_transfer_required"
            raise ValueError(message)
        return replace(
            self.pool,
            identity=transit_pool_id(
                leg.transfer.entity, self.pool.identity, leg.transfer_key
            ),
            transfer=leg.transfer,
        )


@dataclass(frozen=True, slots=True)
class ActionScope:
    """Intersection of nonempty selectors, evaluated against existing holdings."""

    revision: RecordId
    commodity: SemanticKey
    validity: Validity
    accounts: frozenset[SemanticKey]
    positions: frozenset[SemanticKey]
    lots: frozenset[RecordId]
    pools: frozenset[SemanticKey]

    def includes(self, location: Position) -> bool:
        """Check static selectors without consulting pre-step holdings."""
        return (not self.accounts or location.account in self.accounts) and (
            not self.positions or location.key in self.positions
        )


@dataclass(frozen=True, slots=True)
class SourceSequence:
    """An ordinal comparable only within one registered source domain."""

    record: RecordId
    scope: SemanticKey
    domain: SemanticKey
    ordinal: ExactDecimal
    ascending: bool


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
    unseeded_cost_positions: frozenset[SemanticKey] = frozenset()


def supports_individual(
    policy: PositionPolicy,
    booking: BookingPolicy | None,
    when: date,
    legs: Iterable[Leg],
) -> bool:
    """Lot-level booking of property, or of linked claims while in transit."""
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
        and booking.validity.applies(when)
        and booking.method
        in {BookingMethod.STRICT, BookingMethod.FIFO, BookingMethod.LIFO}
    )


class PolicyIndex:
    """Dated lookups over one set of booking inputs."""

    def __init__(self, inputs: BookInputs) -> None:
        """Index declarations by the keys that replay resolves."""
        self.inputs = inputs
        self.categories = {c.key: c.kind for c in inputs.categories}
        self.bookings = {p.declaration: p for p in inputs.bookings}
        self.fees = {p.declaration: p for p in inputs.fees}
        self.scopes = {s.revision: s for s in inputs.action_scopes}
        self.sequences = {s.record: s for s in inputs.source_sequences}
        self.pool_declarations = {p.pool.declaration: p for p in inputs.pools}
        self.positions: dict[SemanticKey, list[PositionPolicy]] = defaultdict(list)
        for policy in inputs.positions:
            self.positions[policy.position].append(policy)
        self.locations: dict[SemanticKey, list[Position]] = defaultdict(list)
        for location in inputs.locations:
            self.locations[location.commodity].append(location)
        # A pool identity cannot span positions or currencies.
        identities = defaultdict(set)
        for item in inputs.pools:
            identities[item.pool.identity].add((item.position, item.pool.currency))
        self.pools: dict[SemanticKey, list[PoolPolicy]] = defaultdict(list)
        for item in inputs.pools:
            if len(identities[item.pool.identity]) == 1:
                self.pools[item.position].append(item)

    def position_policy(
        self, position: SemanticKey, when: date
    ) -> PositionPolicy | None:
        """The single effective policy for a position, if exactly one."""
        active = [
            p for p in self.positions.get(position, ()) if p.validity.applies(when)
        ]
        return active[0] if len(active) == 1 else None
