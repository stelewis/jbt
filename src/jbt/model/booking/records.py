"""Booked inventory records, slice arithmetic, and replay balances."""

from collections import defaultdict
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.domain.identity import child_id
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import (
    ZERO,
    CarryingComponent,
    Components,
    FeeTreatment,
    Money,
    OperationKind,
    WeightKind,
    take,
)
from jbt.domain.numbers import RoundingMode, RoundingPolicy
from jbt.domain.quantity import absolute, negate, total
from jbt.model.booking.policy import BookingPolicy, FeePolicy, Pool
from jbt.model.booking.steps import ConstraintKind, Dependency
from jbt.model.findings import Finding, FindingCode

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import date

    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking.steps import BalanceKey, Step
    from jbt.model.events import Leg


@dataclass(frozen=True, slots=True)
class Weight:
    """Signed monetary determination, independent of signed units."""

    posting: RecordId
    component: SemanticKey
    kind: WeightKind
    amount: ExactDecimal
    commodity: SemanticKey
    transfer: RecordId | None = None


@dataclass(frozen=True, slots=True)
class Lot:
    """An acquisition root or a successor with unchanged acquisition lineage."""

    identity: RecordId
    step: RecordId
    posting: RecordId
    origin: SemanticKey
    commodity: SemanticKey
    currency: SemanticKey
    acquired: date | None
    broker_lot: str | None
    opening: RecordId | None
    parent: RecordId | None = None


@dataclass(frozen=True, slots=True)
class FeeAllocation:
    """Original fee attributed once, before subsequent holding movements."""

    identity: RecordId
    posting: RecordId | None
    opening: RecordId | None
    target: RecordId
    money: Money[SemanticKey]
    book_amount: ExactDecimal | None
    treatment: FeeTreatment
    method: RecordId


@dataclass(frozen=True, slots=True)
class FeeChange:
    """The remaining or moving slice of a single original fee."""

    allocation: FeeAllocation
    amount: ExactDecimal
    book_amount: ExactDecimal | None


@dataclass(frozen=True, slots=True)
class Holding[Asset: Lot | Pool = Lot]:
    """Available units and exact remaining totals at one position."""

    asset: Asset
    units: ExactDecimal
    components: Components
    fees: tuple[FeeChange, ...]


type Holdings = dict[RecordId, Holding]


@dataclass(frozen=True, slots=True)
class Change[Asset: Lot | Pool = Lot]:
    """A signed change to one inventory slice."""

    identity: RecordId
    allocation: RecordId
    step: RecordId
    kind: OperationKind
    policy: RecordId
    posting: RecordId
    position: SemanticKey
    asset: Asset
    units: ExactDecimal
    components: Components
    fees: tuple[FeeChange, ...]
    selection: RecordId | None = None
    transfer: RecordId | None = None
    action: RecordId | None = None


type BookChange = Change[Lot] | Change[Pool]


@dataclass(frozen=True, slots=True)
class Disposal:
    """Released basis excludes cost carried into successor holdings."""

    identity: RecordId
    change: BookChange
    proceeds: Money[SemanticKey]
    fees: ExactDecimal | None
    method: RecordId
    cost_principal: ExactDecimal | None
    cost_fees: ExactDecimal | None

    def cost_and_gain(self) -> tuple[ExactDecimal | None, ExactDecimal | None]:
        """Return book cost and net gain without inferring an FX rate."""
        cost = _sum_optional(self.cost_principal, self.cost_fees)
        if (
            cost is None
            or self.fees is None
            or self.proceeds.commodity != self.change.asset.currency
        ):
            return cost, None
        return cost, total((self.proceeds.amount, negate(cost), negate(self.fees)))


@dataclass(frozen=True, slots=True)
class Conversion:
    """A contribution's exact amounts under an evidenced quote."""

    allocation: RecordId
    declaration: RecordId
    component: CarryingComponent
    source: Money[SemanticKey]
    target: Money[SemanticKey]
    rate: ExactDecimal
    evidence: tuple[RecordId, ...]


class TargetKind(StrEnum):
    """Address space for one applied action term."""

    ALLOCATION = "inventory_allocation"
    CHANGE = "inventory_change"
    DISPOSAL = "disposal"
    POSTING = "posting"


class ApplicationRole(StrEnum):
    """Distinguish recognition and settlement of the same cash term."""

    INVENTORY = "inventory"
    CONSIDERATION = "consideration"
    SETTLEMENT = "settlement"


@dataclass(frozen=True, slots=True)
class Application:
    """Exactly what a term determined, at the step that applied it."""

    effect: RecordId
    target: RecordId
    kind: TargetKind
    step: RecordId
    role: ApplicationRole
    declaration: RecordId | None = None


@dataclass(frozen=True, slots=True)
class CostLeg:
    """A posting paired with both applicable policy revisions."""

    posting: RecordId
    leg: Leg
    position: SemanticKey
    policy: BookingPolicy
    fees: FeePolicy
    pool: Pool | None = None

    @property
    def location(self) -> BalanceKey:
        """Keep independently matched transfers separate in transit."""
        leg = self.leg
        return self.position, leg.transfer_key if leg.source_leg is not None else None

    @property
    def requested(self) -> ExactDecimal:
        """The unsigned units this posting moves."""
        return absolute(self.leg.amount)


@dataclass(frozen=True, slots=True)
class InventoryIssue:
    """Operator evidence from the state before a booking step."""

    code: FindingCode
    event: RecordId
    posting: RecordId
    position: SemanticKey
    requested: ExactDecimal
    policy: RecordId
    candidates: tuple[Holding, ...]
    blocking: bool
    pool: Holding[Pool] | None = None


class InventoryBlockedError(Exception):
    """Abort one atomic inventory operation without committing any slice."""

    def __init__(self, issue: InventoryIssue, *other_issues: InventoryIssue) -> None:
        """Retain the typed issues for the booking owner."""
        self.issues = (issue, *other_issues)
        super().__init__(issue.code.value, issue.posting.value)


@dataclass(frozen=True, slots=True)
class LotSlice:
    """One selected lot slice within an explicit lot selection."""

    position: SemanticKey
    lot: RecordId
    units: ExactDecimal


@dataclass(frozen=True, slots=True)
class LotSelection:
    """An explicit lot selection targeting one reduction or transfer posting."""

    target: RecordId
    slices: tuple[LotSlice, ...]
    declaration: RecordId


@dataclass(frozen=True, slots=True)
class OrderConstraint:
    """An explicit precedence edge between two booking steps."""

    before: RecordId
    after: RecordId
    declaration: RecordId


@dataclass(frozen=True, slots=True)
class Selection:
    """An applicable lot selection and its provenance."""

    body: LotSelection
    revision: RecordId


class BookingOverrides:
    """Direct typed ordering and lot-selection overrides for one booking run."""

    def __init__(
        self,
        lot_selections: tuple[LotSelection, ...] = (),
        order_constraints: tuple[OrderConstraint, ...] = (),
    ) -> None:
        """Index lot selections by target posting and keep order constraints."""
        self.lot_selections = lot_selections
        self.order_constraints = order_constraints
        self.by_posting: dict[RecordId, list[LotSelection]] = defaultdict(list)
        for item in lot_selections:
            self.by_posting[item.target].append(item)
        self.consumed: set[RecordId] = set()
        self.findings: list[Finding] = []

    def precedence(
        self, steps: tuple[Step, ...]
    ) -> tuple[tuple[Dependency, ...], frozenset[RecordId]]:
        """Validate explicit order edges against the described steps."""
        valid_steps = {step.identity for step in steps}
        blocked: set[RecordId] = set()
        edges: dict[tuple[RecordId, RecordId], Dependency] = {}
        for item in self.order_constraints:
            endpoints = (item.before, item.after)
            if item.before not in valid_steps or item.after not in valid_steps:
                self.findings.append(
                    Finding(
                        FindingCode.SELECTION_UNUSED, item.declaration, blocking=True
                    )
                )
                blocked.update(ep for ep in endpoints if ep in valid_steps)
            elif endpoints in edges:
                self.findings.append(
                    Finding(FindingCode.CONFLICT, item.declaration, blocking=True)
                )
                blocked.update(endpoints)
            else:
                edges[endpoints] = Dependency(
                    item.before, item.after, ConstraintKind.DECISION, item.declaration
                )
        return tuple(edges.values()), frozenset(blocked)

    def select(
        self,
        entry: Entry,
        available: tuple[Holding, ...],
        *,
        automatic: bool,
    ) -> Selection | None:
        """Resolve any explicit lot selection targeting this posting."""
        items = self.by_posting.get(entry.cost.posting, ())
        if not items:
            return None
        for item in items:
            self.consumed.add(item.declaration)
        if len(items) != 1:
            code = FindingCode.CONFLICT
        elif (
            automatic or entry.cost.leg.matches or entry.cost.leg.broker_lot is not None
        ):
            code = FindingCode.SELECTION_UNUSED
        else:
            (chosen,) = items
            return Selection(chosen, chosen.declaration)
        raise entry.blocked(code, available)

    def finish(self) -> tuple[Finding, ...]:
        """Report any explicit lot selections that were never reached."""
        unused = [
            Finding(FindingCode.SELECTION_UNUSED, item.declaration, blocking=True)
            for item in self.lot_selections
            if item.declaration not in self.consumed
        ]
        return (*self.findings, *unused)


@dataclass(frozen=True, slots=True)
class CostResult:
    """All effects of a cost leg, staged before the event commits."""

    changes: tuple[BookChange, ...]
    updates: tuple[Holding, ...]
    weights: tuple[Weight, ...]
    unweighted: frozenset[RecordId]
    fee_allocations: tuple[FeeAllocation, ...] = ()
    disposals: tuple[Disposal, ...] = ()
    result: Leg | None = None
    issues: tuple[InventoryIssue, ...] = ()
    pool_updates: tuple[Holding[Pool], ...] = ()
    conversions: tuple[Conversion, ...] = ()


@dataclass(frozen=True, slots=True)
class Entry:
    """One cost posting within the ordered step that books it."""

    step: Step
    cost: CostLeg

    def issue(
        self,
        code: FindingCode,
        candidates: tuple[Holding, ...] = (),
        *,
        pool: Holding[Pool] | None = None,
        blocking: bool = True,
    ) -> InventoryIssue:
        """Capture pre-operation inventory for a located concern."""
        cost = self.cost
        policy = cost.pool or cost.policy
        return InventoryIssue(
            code,
            self.step.event,
            cost.posting,
            cost.position,
            cost.leg.amount,
            policy.declaration,
            candidates,
            blocking,
            pool,
        )

    def blocked(
        self,
        code: FindingCode,
        candidates: tuple[Holding, ...] = (),
        *,
        pool: Holding[Pool] | None = None,
    ) -> InventoryBlockedError:
        """A blocking failure of this posting."""
        return InventoryBlockedError(self.issue(code, candidates, pool=pool))

    def allocation(self, asset: Lot | Pool) -> RecordId:
        """Address this posting's slice of one asset."""
        return child_id(
            self.step.identity,
            RecordKind.ALLOCATION,
            SemanticKey(f"{self.cost.posting.value}:{asset.identity.value}"),
        )

    def change[Asset: Lot | Pool](
        self, amount: Holding[Asset], *, reduction: bool
    ) -> Change[Asset]:
        """Address a signed source or target under its inventory identity."""
        allocation = self.allocation(amount.asset)
        return Change(
            child_id(
                allocation,
                RecordKind.CHANGE,
                SemanticKey("source" if reduction else "target"),
            ),
            allocation,
            self.step.identity,
            self.step.operation,
            self.cost.policy.declaration,
            self.cost.posting,
            self.cost.position,
            amount.asset,
            amount.units,
            amount.components,
            amount.fees,
        )

    def weights(
        self, changes: tuple[BookChange, ...], currency: SemanticKey
    ) -> tuple[Weight, ...]:
        """Weight principal and capitalized fees, not historical expenses."""
        principal = [item.components.principal for item in changes]
        fees = [item.components.capitalized_fee for item in changes]
        if None in principal or None in fees:
            if self.step.operation == OperationKind.OPENING:
                return ()
            raise self.blocked(FindingCode.BASIS_UNKNOWN)
        amounts = (
            (WeightKind.PRINCIPAL, total(v for v in principal if v is not None)),
            (WeightKind.CAPITALIZED_FEE, total(v for v in fees if v is not None)),
        )
        return tuple(
            Weight(self.cost.posting, SemanticKey(kind.value), kind, amount, currency)
            for kind, amount in amounts
            if kind == WeightKind.PRINCIPAL or amount != ZERO
        )

    def held_weights(self, changes: tuple[BookChange, ...]) -> tuple[Weight, ...]:
        """Weight a move per carried currency, naming components if mixed."""
        currencies = sorted(
            {change.asset.currency for change in changes}, key=lambda c: c.value
        )
        return tuple(
            replace(
                weight, component=SemanticKey(f"{weight.kind.value}:{currency.value}")
            )
            if len(currencies) > 1
            else weight
            for currency in currencies
            for weight in self.weights(
                tuple(c for c in changes if c.asset.currency == currency), currency
            )
        )


class Inventory:
    """Lots and pools per balance; effects commit only after a whole step."""

    def __init__(self) -> None:
        """Start empty; openings establish every initial balance."""
        self.lots: dict[BalanceKey, Holdings] = defaultdict(dict)
        self.pools: dict[BalanceKey, Holding[Pool]] = {}

    def staged(self, keys: Iterable[BalanceKey]) -> Inventory:
        """Copy the balances one step may change."""
        staged = Inventory()
        for key in set(keys):
            staged.lots[key] = dict(self.lots.get(key, {}))
            if key in self.pools:
                staged.pools[key] = self.pools[key]
        return staged

    def lots_at(self, key: BalanceKey) -> tuple[Holding, ...]:
        """Order candidates by identity for review, not for policy matching."""
        holdings = self.lots.get(key, {}).values()
        return tuple(sorted(holdings, key=lambda h: h.asset.identity.value))

    def commit(self, key: BalanceKey, effect: CostResult) -> None:
        """Replace affected balances and remove fully consumed ones."""
        for holding in effect.updates:
            self.set_lot(key, holding)
        for holding in effect.pool_updates:
            if holding.units.rational().numerator:
                self.pools[key] = holding
            else:
                del self.pools[key]

    def set_lot(self, key: BalanceKey, holding: Holding) -> None:
        """Keep only lots with remaining units."""
        if holding.units.rational().numerator:
            self.lots[key][holding.asset.identity] = holding
        else:
            del self.lots[key][holding.asset.identity]


def fee_totals(
    fees: tuple[FeeChange, ...], *, complete: bool
) -> tuple[ExactDecimal | None, ExactDecimal | None]:
    """Sum book amounts by treatment; incomplete evidence stays unknown."""
    if not complete:
        return None, None
    capitalized, expensed = (
        total(
            item.book_amount
            for item in fees
            if item.book_amount is not None and item.allocation.treatment == treatment
        )
        for treatment in (FeeTreatment.CAPITALIZED, FeeTreatment.EXPENSED)
    )
    return capitalized, expensed


def _components(
    original: Components, principal: ExactDecimal | None, fees: list[FeeChange]
) -> Components:
    capitalized, expensed = fee_totals(tuple(fees), complete=True)
    return Components(
        principal,
        capitalized if original.capitalized_fee is not None else None,
        expensed if original.expensed_fee is not None else None,
    )


class _Split:
    """Take rounded cumulative shares of a holding's carried values."""

    def __init__(
        self,
        available: ExactDecimal,
        units: ExactDecimal,
        rounding: RoundingPolicy,
        prior_units: ExactDecimal,
    ) -> None:
        self.available = available
        self.prior_units = prior_units
        self.through = total((prior_units, units))
        self.rounding = rounding

    def __call__(self, value: ExactDecimal) -> tuple[ExactDecimal, ExactDecimal]:
        """Return the negative change and the remaining value."""
        prior = (
            take(value, self.prior_units, self.available, self.rounding)
            if self.prior_units != ZERO
            else ZERO
        )
        consumed = take(value, self.through, self.available, self.rounding)
        return total((prior, negate(consumed))), total((value, negate(consumed)))

    def optional(
        self, value: ExactDecimal | None
    ) -> tuple[ExactDecimal | None, ExactDecimal | None]:
        """Unknown values stay unknown on both sides."""
        return (None, None) if value is None else self(value)


def _apportion_pool_fees(
    fees: tuple[FeeChange, ...],
    split: _Split,
    taken: list[FeeChange],
    remaining: list[FeeChange],
) -> None:
    """Apportion each rounded aggregate without overdrawing any lineage."""
    for treatment in (FeeTreatment.CAPITALIZED, FeeTreatment.EXPENSED):
        indexed = [
            (index, fee.book_amount)
            for index, fee in enumerate(fees)
            if fee.allocation.treatment == treatment and fee.book_amount is not None
        ]
        book_total = total(value for _, value in indexed)
        removed, _ = split(book_total)
        consumed = negate(removed)
        through_book, allocated = ZERO, ZERO
        grid = RoundingPolicy(
            max((consumed.scale, *(value.scale for _, value in indexed))),
            RoundingMode.TOWARD_ZERO,
        )
        for index, value in sorted(
            indexed, key=lambda member: fees[member[0]].allocation.identity.value
        ):
            through_book = total((through_book, value))
            boundary = take(consumed, through_book, book_total, grid)
            share = total((boundary, negate(allocated)))
            allocated = boundary
            taken[index] = replace(taken[index], book_amount=negate(share))
            remaining[index] = replace(
                remaining[index], book_amount=total((value, negate(share)))
            )


def slice_holding[Asset: Lot | Pool](
    holding: Holding[Asset],
    units: ExactDecimal,
    rounding: RoundingPolicy,
    *,
    prior_units: ExactDecimal = ZERO,
) -> tuple[Holding[Asset], Holding[Asset]]:
    """Split at rounded cumulative boundaries of the original holding."""
    split = _Split(holding.units, units, rounding, prior_units)
    principal, remaining_principal = split.optional(holding.components.principal)
    taken, remaining = [], []
    for fee in holding.fees:
        amount, remaining_amount = split(fee.amount)
        book_amount, remaining_book = split.optional(fee.book_amount)
        taken.append(FeeChange(fee.allocation, amount, book_amount))
        remaining.append(FeeChange(fee.allocation, remaining_amount, remaining_book))
    if isinstance(holding.asset, Pool):
        _apportion_pool_fees(holding.fees, split, taken, remaining)
    return (
        Holding(
            holding.asset,
            negate(units),
            _components(holding.components, principal, taken),
            tuple(taken),
        ),
        Holding(
            holding.asset,
            total((holding.units, negate(split.through))),
            _components(holding.components, remaining_principal, remaining),
            tuple(remaining),
        ),
    )


def _sum_optional(
    left: ExactDecimal | None, right: ExactDecimal | None
) -> ExactDecimal | None:
    return total((left, right)) if left is not None and right is not None else None


def receive_holding[Asset: Lot | Pool](
    current: Holding[Asset] | None, incoming: Holding[Asset]
) -> Holding[Asset]:
    """Combine carrying balances and keep their original fee lineage."""
    if current is None:
        return incoming
    fees = {fee.allocation.identity: fee for fee in current.fees}
    for fee in incoming.fees:
        previous = fees.get(fee.allocation.identity)
        fees[fee.allocation.identity] = (
            fee
            if previous is None
            else FeeChange(
                fee.allocation,
                total((previous.amount, fee.amount)),
                _sum_optional(previous.book_amount, fee.book_amount),
            )
        )
    left, right = current.components, incoming.components
    return Holding(
        incoming.asset,
        total((current.units, incoming.units)),
        Components(
            _sum_optional(left.principal, right.principal),
            _sum_optional(left.capitalized_fee, right.capitalized_fee),
            _sum_optional(left.expensed_fee, right.expensed_fee),
        ),
        tuple(fees.values()),
    )


def opposite_amount(value: ExactDecimal | None) -> ExactDecimal | None:
    """Reverse a signed component without treating unknown as zero."""
    return negate(value) if value is not None else None


def opposite_holding[Asset: Lot | Pool](holding: Holding[Asset]) -> Holding[Asset]:
    """Reverse a slice's units and all exact component changes."""
    components = holding.components
    return Holding(
        holding.asset,
        negate(holding.units),
        Components(
            opposite_amount(components.principal),
            opposite_amount(components.capitalized_fee),
            opposite_amount(components.expensed_fee),
        ),
        tuple(
            FeeChange(
                fee.allocation, negate(fee.amount), opposite_amount(fee.book_amount)
            )
            for fee in holding.fees
        ),
    )
