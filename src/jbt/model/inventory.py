"""Replay individual cost inventory without reinterpreting source quantities."""

from dataclasses import dataclass, replace
from enum import Enum, auto
from itertools import groupby
from typing import TYPE_CHECKING

from jbt.domain.identity import child_id
from jbt.domain.ids import RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import (
    ZERO,
    BookingMethod,
    CarryingComponent,
    ComponentBasis,
    ComponentKind,
    Components,
    FeeMethod,
    FeeTreatment,
    Money,
    OperationKind,
    PostingRole,
    WeightKind,
    take,
)
from jbt.domain.numbers import (
    RoundingMode,
    RoundingPolicy,
    allocate_residual,
)
from jbt.domain.quantity import LegKind, equal, negate, total
from jbt.model.quantity import (
    DATE_ROLES,
    FindingCode,
    Leg,
    component_total,
    event_dates,
    leg_dates,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date

    from jbt.domain.decisions import LotSelectionBody
    from jbt.domain.numbers import ExactDecimal
    from jbt.domain.time import TimeRole
    from jbt.model.ordering import Step
    from jbt.model.quantity import Event, Validity


FEES = frozenset({PostingRole.COMMISSION, PostingRole.FEE})
TRADE_BOUNDARIES = FEES | {PostingRole.TAX_WITHHELD, PostingRole.ACCRUED_INTEREST}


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
class Conversion:
    """A contribution's exact amounts under an evidenced quote."""

    allocation: RecordId
    declaration: RecordId
    component: CarryingComponent
    source: Money[SemanticKey]
    target: Money[SemanticKey]
    rate: ExactDecimal
    evidence: tuple[RecordId, ...]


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
    """Realized consideration associated with one consumed lot slice."""

    identity: RecordId
    change: BookChange
    proceeds: Money[SemanticKey]
    fees: ExactDecimal | None
    method: RecordId


@dataclass(frozen=True, slots=True)
class CostLeg:
    """A posting paired with both applicable policy revisions."""

    posting: RecordId
    leg: Leg
    position: SemanticKey
    policy: BookingPolicy
    fees: FeePolicy
    pool: Pool | None = None


@dataclass(frozen=True, slots=True)
class Selection:
    """An applicable, reviewed lot selection and its provenance."""

    body: LotSelectionBody
    revision: RecordId


class ConsumeMode(Enum):
    """Determine when an inventory operation can choose its own lots."""

    POLICY = auto()
    TRANSIT = auto()
    EXPLICIT = auto()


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


def inventory_issue(  # noqa: PLR0913 - include the pre-step holding without losing lot diagnostics
    step: Step,
    cost: CostLeg,
    code: FindingCode,
    candidates: tuple[Holding, ...] = (),
    *,
    blocking: bool = True,
    pool: Holding[Pool] | None = None,
) -> InventoryIssue:
    """Capture pre-operation inventory for a located failure."""
    return InventoryIssue(
        code,
        step.event,
        cost.posting,
        cost.position,
        cost.leg.amount,
        cost.pool.declaration if cost.pool is not None else cost.policy.declaration,
        candidates,
        blocking,
        pool,
    )


def _allocation(step: Step, cost: CostLeg, asset: Lot | Pool) -> RecordId:
    return child_id(
        step.identity,
        RecordKind.ALLOCATION,
        SemanticKey(f"{cost.posting.value}:{asset.identity.value}"),
    )


def inventory_change[Asset: Lot | Pool](
    step: Step, cost: CostLeg, amount: Holding[Asset], *, reduction: bool
) -> Change[Asset]:
    """Address a signed source or target under its stable inventory identity."""
    allocation = _allocation(step, cost, amount.asset)
    return Change(
        child_id(
            allocation,
            RecordKind.CHANGE,
            SemanticKey("source" if reduction else "target"),
        ),
        allocation,
        step.identity,
        step.operation,
        cost.policy.declaration,
        cost.posting,
        cost.position,
        amount.asset,
        amount.units,
        amount.components,
        amount.fees,
    )


def cost_weights(
    step: Step, cost: CostLeg, changes: tuple[BookChange, ...], currency: SemanticKey
) -> tuple[Weight, ...]:
    """Weight principal and capitalized fees, not historical expenses."""
    principal = [item.components.principal for item in changes]
    fees = [item.components.capitalized_fee for item in changes]
    if None in principal or None in fees:
        if step.operation == OperationKind.OPENING:
            return ()
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.BASIS_UNKNOWN)
        )
    amounts = (
        (
            WeightKind.PRINCIPAL,
            total(value for value in principal if value is not None),
        ),
        (
            WeightKind.CAPITALIZED_FEE,
            total(value for value in fees if value is not None),
        ),
    )
    return tuple(
        Weight(cost.posting, SemanticKey(kind.value), kind, amount, currency)
        for kind, amount in amounts
        if kind == WeightKind.PRINCIPAL or amount != ZERO
    )


def _fee_totals(
    fees: tuple[FeeChange, ...], *, complete: bool
) -> tuple[ExactDecimal | None, ExactDecimal | None]:
    if not complete:
        return None, None
    capitalized, expensed = [], []
    for item in fees:
        if item.book_amount is None:
            continue
        if item.allocation.treatment == FeeTreatment.CAPITALIZED:
            capitalized.append(item.book_amount)
        elif item.allocation.treatment == FeeTreatment.EXPENSED:
            expensed.append(item.book_amount)
    return total(capitalized), total(expensed)


def open_lots(
    step: Step, cost: CostLeg, openings: tuple[OpeningLot, ...]
) -> CostResult:
    """Initialize dated roots from evidence on one opening posting."""
    if (
        not openings
        or len({o.origin for o in openings}) != len(openings)
        or not equal(total(o.units for o in openings), cost.leg.amount)
    ):
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.OPENING_LOTS)
        )
    holdings = tuple(_open_lot(step, cost, opening) for opening in openings)
    changes = tuple(
        inventory_change(step, cost, amount, reduction=False) for amount in holdings
    )
    currencies = {holding.asset.currency for holding in holdings}
    if len(currencies) != 1:
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.OPENING_LOTS)
        )
    return CostResult(
        changes,
        holdings,
        cost_weights(step, cost, changes, next(iter(currencies))),
        frozenset({cost.posting}),
        tuple(fee.allocation for holding in holdings for fee in holding.fees),
    )


def _open_lot(step: Step, cost: CostLeg, opening: OpeningLot) -> Holding:
    currency = opening.currency
    if (
        currency is None
        or opening.position != cost.position
        or opening.units.rational().numerator <= 0
        or len({fee.key for fee in opening.fees}) != len(opening.fees)
        or (opening.acquired is not None and opening.acquired > step.when)
        or (
            opening.principal is not None
            and (
                opening.principal.commodity != currency
                or opening.principal.amount.rational().numerator < 0
            )
        )
        or any(
            fee.money.amount.rational().numerator < 0
            or (
                fee.money.commodity != currency
                and fee.treatment != FeeTreatment.ATTRIBUTION_ONLY
            )
            for fee in opening.fees
        )
    ):
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.OPENING_LOTS)
        )
    lot = Lot(
        child_id(cost.posting, RecordKind.LOT, opening.origin),
        step.identity,
        cost.posting,
        opening.origin,
        cost.leg.commodity,
        currency,
        opening.acquired,
        opening.broker_lot,
        opening.declaration,
    )
    allocation = _allocation(step, cost, lot)
    fees = tuple(
        FeeAllocation(
            child_id(allocation, RecordKind.FEE_ALLOCATION, fee.key),
            None,
            opening.declaration,
            lot.identity,
            fee.money,
            fee.money.amount if fee.money.commodity == currency else None,
            fee.treatment,
            cost.fees.declaration,
        )
        for fee in opening.fees
    )
    fee_changes = _initial_fee_changes(fees)
    capitalized, expensed = _fee_totals(fee_changes, complete=opening.fees_complete)
    return Holding(
        lot,
        opening.units,
        Components(
            opening.principal.amount if opening.principal else None,
            capitalized,
            expensed,
        ),
        fee_changes,
    )


def _initial_fee_changes(fees: tuple[FeeAllocation, ...]) -> tuple[FeeChange, ...]:
    return tuple(FeeChange(fee, fee.money.amount, fee.book_amount) for fee in fees)


def _trade(
    step: Step, event: Event, cost: CostLeg, *, acquisition: bool
) -> tuple[Money[SemanticKey], tuple[Leg, ...], tuple[InventoryIssue, ...]]:
    cash = tuple(
        leg
        for leg in event.legs
        if leg.kind == LegKind.POSITION and leg.role == PostingRole.CASH
    )
    boundary = tuple(leg for leg in event.legs if leg.kind == LegKind.BOUNDARY)
    if (
        not cash
        or len({leg.commodity for leg in cash}) != 1
        or any(
            (1 if acquisition else -1) * leg.amount.rational().numerator > 0
            for leg in cash
        )
        or any(
            leg.commodity != cash[0].commodity
            or (
                leg.amount.rational().numerator < 0
                and (acquisition or leg.role not in FEES)
            )
            or leg.role not in TRADE_BOUNDARIES
            for leg in boundary
        )
        or any(
            leg not in cash and leg != cost.leg and leg not in boundary
            for leg in event.legs
        )
        or cash[0].commodity == cost.leg.commodity
    ):
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.BOOKING_SHAPE)
        )
    currency = cash[0].commodity
    gross = total(
        (
            *(
                (negate(leg.amount) for leg in cash)
                if acquisition
                else (leg.amount for leg in cash)
            ),
            *(negate(leg.amount) if acquisition else leg.amount for leg in boundary),
        )
    )
    stated = tuple(
        component
        for leg in (cost.leg, *cash)
        for component in leg.components
        if component.kind == ComponentKind.PRINCIPAL
    )
    if (
        gross.rational().numerator < 0
        or any(item.money.commodity != currency for item in stated)
        or any(
            item.basis == ComponentBasis.TOTAL and not equal(item.money.amount, gross)
            for item in stated
        )
    ):
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.BOOKING_BALANCE)
        )
    price = cost.leg.price
    units = cost.leg.amount if acquisition else negate(cost.leg.amount)
    disagrees = any(
        not equal(component_total(item, units), gross)
        for item in stated
        if item.basis == ComponentBasis.PER_UNIT
    ) or (
        price is not None
        and price.commodity == currency
        and not equal(
            price.amount.rational().multiply(units.rational()).exact_decimal(), gross
        )
    )
    issues = (
        (inventory_issue(step, cost, FindingCode.STATED_TOTAL, blocking=False),)
        if disagrees
        else ()
    )
    return (
        Money(gross, currency),
        tuple(leg for leg in boundary if leg.role in FEES),
        issues,
    )


def _acquisition_date(event: Event, cost: CostLeg) -> date | None:
    index = DATE_ROLES.index(cost.policy.date_role.value)
    return leg_dates(cost.leg)[index].resolve(event_dates(event)[index])


def acquire(step: Step, event: Event, cost: CostLeg) -> CostResult:
    """Establish carrying components without duplicating cash or fees."""
    gross, fee_legs, issues = _trade(step, event, cost, acquisition=True)
    origin = SemanticKey("acquisition")
    lot = Lot(
        child_id(cost.posting, RecordKind.LOT, origin),
        step.identity,
        cost.posting,
        origin,
        cost.leg.commodity,
        gross.commodity,
        _acquisition_date(event, cost),
        cost.leg.broker_lot,
        None,
    )
    allocation = _allocation(step, cost, lot)
    treatment = cost.fees.treatment
    fees = _attribute(
        step, cost, fee_legs, ((lot.identity, allocation, cost.leg.amount),), treatment
    )
    fee_changes = _initial_fee_changes(fees)
    complete = cost.fees.method != FeeMethod.NONE
    capitalized, expensed = _fee_totals(fee_changes, complete=True)
    if not complete and treatment == FeeTreatment.CAPITALIZED:
        raise InventoryBlockedError(inventory_issue(step, cost, FindingCode.FEE_POLICY))
    holding = Holding(
        lot,
        cost.leg.amount,
        Components(gross.amount, capitalized, expensed if complete else None),
        fee_changes,
    )
    change = replace(
        inventory_change(step, cost, holding, reduction=False),
        kind=OperationKind.ACQUISITION,
    )
    return CostResult(
        (change,),
        (holding,),
        cost_weights(step, cost, (change,), gross.commodity),
        frozenset(
            {
                cost.posting,
                *(
                    child_id(event.identity, RecordKind.LEG, fee.key)
                    for fee in fee_legs
                    if treatment == FeeTreatment.CAPITALIZED
                ),
            }
        ),
        fees,
        issues=issues,
    )


def _shares(
    amount: ExactDecimal,
    targets: tuple[tuple[RecordId, RecordId, ExactDecimal], ...],
    rounding: RoundingPolicy,
) -> tuple[ExactDecimal, ...]:
    if len(targets) == 1:
        return (amount,)
    return allocate_residual(amount, tuple(units for _, _, units in targets), rounding)


def _fee_shares(
    step: Step,
    cost: CostLeg,
    fee: Leg,
    posting: RecordId,
    targets: tuple[tuple[RecordId, RecordId, ExactDecimal], ...],
) -> tuple[tuple[RecordId, RecordId, ExactDecimal], ...]:
    if cost.fees.method == FeeMethod.PRO_RATA_UNITS:
        return tuple(
            (target, allocation, share)
            for (target, allocation, _), share in zip(
                targets, _shares(fee.amount, targets, cost.fees.rounding), strict=True
            )
        )
    declared = [item for item in cost.fees.slices if item.source == posting]
    by_target = {target: allocation for target, allocation, _ in targets}
    if (
        not declared
        or len({item.target for item in declared}) != len(declared)
        or any(
            item.target not in by_target
            or item.money.commodity != fee.commodity
            or (
                item.money.amount != ZERO
                and item.money.amount.coefficient.startswith("-")
                != fee.amount.coefficient.startswith("-")
            )
            for item in declared
        )
        or not equal(total(item.money.amount for item in declared), fee.amount)
    ):
        raise InventoryBlockedError(inventory_issue(step, cost, FindingCode.FEE_POLICY))
    return tuple(
        (item.target, by_target[item.target], item.money.amount) for item in declared
    )


def _attribute(
    step: Step,
    cost: CostLeg,
    fee_legs: tuple[Leg, ...],
    targets: tuple[tuple[RecordId, RecordId, ExactDecimal], ...],
    treatment: FeeTreatment,
) -> tuple[FeeAllocation, ...]:
    if cost.fees.method == FeeMethod.NONE:
        return ()
    return tuple(
        FeeAllocation(
            child_id(allocation, RecordKind.FEE_ALLOCATION, SemanticKey(posting.value)),
            posting,
            None,
            target,
            Money(share, fee.commodity),
            share,
            treatment,
            cost.fees.declaration,
        )
        for fee in fee_legs
        for posting in (child_id(step.event, RecordKind.LEG, fee.key),)
        for target, allocation, share in _fee_shares(step, cost, fee, posting, targets)
    )


def _select(
    step: Step,
    cost: CostLeg,
    candidates: tuple[Holding, ...],
) -> tuple[Holding, ...]:
    if len(candidates) <= 1:
        return candidates
    if cost.policy.method == BookingMethod.STRICT:
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.AMBIGUOUS_LOT, candidates)
        )
    direction = -1 if cost.policy.method == BookingMethod.LIFO else 1

    def order_key(holding: Holding) -> tuple[int, str, str]:
        if (acquired := holding.asset.acquired) is None:
            raise InventoryBlockedError(
                inventory_issue(step, cost, FindingCode.ACQUISITION_DATE, candidates)
            )
        return (
            direction * acquired.toordinal(),
            holding.asset.origin.value,
            holding.asset.identity.value,
        )

    return tuple(sorted(candidates, key=order_key))


def _broker_holding(
    step: Step, cost: CostLeg, candidates: tuple[Holding, ...], label: str
) -> Holding:
    stated = tuple(
        holding for holding in candidates if holding.asset.broker_lot == label
    )
    if len(stated) != 1:
        code = FindingCode.AMBIGUOUS_LOT if stated else FindingCode.BROKER_LOT
        raise InventoryBlockedError(inventory_issue(step, cost, code, candidates))
    return stated[0]


def _selected_units(
    step: Step,
    cost: CostLeg,
    candidates: tuple[Holding, ...],
    selection: LotSelectionBody | None,
    mode: ConsumeMode,
) -> tuple[tuple[Holding, ExactDecimal], ...]:
    matches = cost.leg.matches
    requested = _requested(cost)
    if matches:
        if (
            cost.leg.broker_lot is not None
            or len({match.label for match in matches}) != len(matches)
            or any(match.units.rational().numerator <= 0 for match in matches)
            or not equal(total(match.units for match in matches), requested)
        ):
            raise InventoryBlockedError(
                inventory_issue(step, cost, FindingCode.BROKER_MATCH, candidates)
            )
        return tuple(
            (_broker_holding(step, cost, candidates, match.label), match.units)
            for match in matches
        )
    if cost.leg.broker_lot is not None:
        return (
            (_broker_holding(step, cost, candidates, cost.leg.broker_lot), requested),
        )
    if selection is not None:
        available = {holding.asset.identity: holding for holding in candidates}
        if any(
            item.position != cost.position
            or item.lot not in available
            or item.units.rational()
            .subtract(available[item.lot].units.rational())
            .numerator
            > 0
            for item in selection.slices
        ) or not equal(total(item.units for item in selection.slices), requested):
            raise InventoryBlockedError(
                inventory_issue(step, cost, FindingCode.SELECTION_INVALID, candidates)
            )
        return tuple((available[item.lot], item.units) for item in selection.slices)
    if mode == ConsumeMode.EXPLICIT:
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.SELECTION_REQUIRED, candidates)
        )
    if mode == ConsumeMode.TRANSIT:
        return tuple((holding, holding.units) for holding in candidates)
    selected = _select(step, cost, candidates)
    return tuple((holding, holding.units) for holding in selected)


def _requested(cost: CostLeg) -> ExactDecimal:
    amount = cost.leg.amount
    return negate(amount) if int(amount.coefficient) < 0 else amount


def slice_holding[Asset: Lot | Pool](
    holding: Holding[Asset],
    units: ExactDecimal,
    rounding: RoundingPolicy,
    *,
    prior_units: ExactDecimal = ZERO,
) -> tuple[Holding[Asset], Holding[Asset]]:
    """Split at rounded cumulative boundaries of the original holding."""
    through = total((prior_units, units))

    def split(value: ExactDecimal) -> tuple[ExactDecimal, ExactDecimal]:
        prior = (
            take(value, prior_units, holding.units, rounding)
            if prior_units != ZERO
            else ZERO
        )
        consumed = take(value, through, holding.units, rounding)
        return total((prior, negate(consumed))), total((value, negate(consumed)))

    def optional(
        value: ExactDecimal | None,
    ) -> tuple[ExactDecimal | None, ExactDecimal | None]:
        return (None, None) if value is None else split(value)

    principal, remaining_principal = optional(holding.components.principal)
    taken_fees, remaining_fees = [], []
    for fee in holding.fees:
        amount, remaining_amount = split(fee.amount)
        book_amount, remaining_book = optional(fee.book_amount)
        taken_fees.append(FeeChange(fee.allocation, amount, book_amount))
        remaining_fees.append(
            FeeChange(fee.allocation, remaining_amount, remaining_book)
        )
    if isinstance(holding.asset, Pool):
        for treatment in (FeeTreatment.CAPITALIZED, FeeTreatment.EXPENSED):
            indexed = [
                (index, fee.book_amount)
                for index, fee in enumerate(holding.fees)
                if fee.allocation.treatment == treatment and fee.book_amount is not None
            ]
            book_total = total(value for _, value in indexed)
            removed, _ = split(book_total)
            consumed = negate(removed)
            # Apportion the rounded aggregate without overdrawing any fee lineage.
            through_book, allocated = ZERO, ZERO
            grid = RoundingPolicy(
                max((consumed.scale, *(value.scale for _, value in indexed))),
                RoundingMode.TOWARD_ZERO,
            )
            for index, value in sorted(
                indexed,
                key=lambda member: holding.fees[member[0]].allocation.identity.value,
            ):
                through_book = total((through_book, value))
                boundary = take(consumed, through_book, book_total, grid)
                share = total((boundary, negate(allocated)))
                allocated = boundary
                taken_fees[index] = replace(
                    taken_fees[index], book_amount=negate(share)
                )
                remaining_fees[index] = replace(
                    remaining_fees[index], book_amount=total((value, negate(share)))
                )
    return (
        Holding(
            holding.asset,
            negate(units),
            _slice_components(holding.components, principal, taken_fees),
            tuple(taken_fees),
        ),
        Holding(
            holding.asset,
            total((holding.units, negate(through))),
            _slice_components(holding.components, remaining_principal, remaining_fees),
            tuple(remaining_fees),
        ),
    )


def _slice_components(
    original: Components,
    principal: ExactDecimal | None,
    fees: list[FeeChange],
) -> Components:
    capitalized, expensed = _fee_totals(tuple(fees), complete=True)
    return Components(
        principal,
        capitalized if original.capitalized_fee is not None else None,
        expensed if original.expensed_fee is not None else None,
    )


def candidates(holdings: Mapping[RecordId, Holding]) -> tuple[Holding, ...]:
    """Order candidates by identity for review, not for policy matching."""
    return tuple(sorted(holdings.values(), key=lambda h: h.asset.identity.value))


def select_units(
    step: Step,
    cost: CostLeg,
    available: tuple[Holding, ...],
    *,
    selection: Selection | None,
    mode: ConsumeMode,
) -> tuple[tuple[Holding, ExactDecimal], ...]:
    """Choose exact units without changing any candidate carrying balance."""
    remaining = _requested(cost)
    available_units = total(h.units for h in available)
    if available_units.rational().subtract(remaining.rational()).numerator < 0:
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.INVENTORY_SHORTAGE, available)
        )
    selected = _selected_units(
        step,
        cost,
        available,
        selection.body if selection else None,
        mode,
    )
    units_by_holding = []
    for holding, wanted in selected:
        if not remaining.rational().numerator:
            break
        if wanted.rational().subtract(holding.units.rational()).numerator > 0:
            raise InventoryBlockedError(
                inventory_issue(step, cost, FindingCode.INVENTORY_SHORTAGE, available)
            )
        if (
            holding.components.principal is None
            or holding.components.capitalized_fee is None
        ):
            raise InventoryBlockedError(
                inventory_issue(step, cost, FindingCode.BASIS_UNKNOWN, available)
            )
        units = (
            wanted
            if remaining.rational().subtract(wanted.rational()).numerator > 0
            else remaining
        )
        units_by_holding.append((holding, units))
        remaining = total((remaining, negate(units)))
    return tuple(units_by_holding)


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


def opposite_holding[Asset: Lot | Pool](holding: Holding[Asset]) -> Holding[Asset]:
    """Reverse a slice's units and all exact component changes."""

    def opposite(value: ExactDecimal | None) -> ExactDecimal | None:
        return negate(value) if value is not None else None

    return Holding(
        holding.asset,
        negate(holding.units),
        Components(
            opposite(holding.components.principal),
            opposite(holding.components.capitalized_fee),
            opposite(holding.components.expensed_fee),
        ),
        tuple(
            FeeChange(fee.allocation, negate(fee.amount), opposite(fee.book_amount))
            for fee in holding.fees
        ),
    )


def _transfer_weights(
    step: Step, cost: CostLeg, changes: tuple[Change, ...]
) -> tuple[Weight, ...]:
    groups = [
        (currency, tuple(group))
        for currency, group in groupby(
            sorted(changes, key=lambda change: change.asset.currency.value),
            key=lambda change: change.asset.currency,
        )
    ]
    return tuple(
        replace(weight, component=SemanticKey(f"{weight.kind.value}:{currency.value}"))
        if len(groups) > 1
        else weight
        for currency, group in groups
        for weight in cost_weights(step, cost, group, currency)
    )


def move(  # noqa: PLR0913 - one exact transfer between two custody balances
    step: Step,
    source: CostLeg,
    target: CostLeg,
    *,
    slices: tuple[Holding, ...],
    retained: tuple[Holding, ...],
    destination: Mapping[RecordId, Holding],
    selection: Selection | None,
) -> tuple[CostResult, CostResult]:
    """Move signed slices and their original fee lineage without realization."""
    selection_revision = selection.revision if selection else None
    outgoing, incoming, received = [], [], []
    for consumed in slices:
        prior = inventory_change(step, source, consumed, reduction=True)
        augmented = opposite_holding(consumed)
        outgoing.append(
            replace(prior, selection=selection_revision, transfer=source.leg.transfer)
        )
        incoming.append(
            replace(
                prior,
                identity=child_id(
                    prior.allocation, RecordKind.CHANGE, SemanticKey("target")
                ),
                posting=target.posting,
                position=target.position,
                units=augmented.units,
                components=augmented.components,
                fees=augmented.fees,
                selection=selection_revision,
                transfer=source.leg.transfer,
            )
        )
        received.append(
            receive_holding(destination.get(consumed.asset.identity), augmented)
        )
    return (
        CostResult(
            tuple(outgoing),
            retained,
            _transfer_weights(step, source, tuple(outgoing)),
            frozenset({source.posting}),
        ),
        CostResult(
            tuple(incoming),
            tuple(received),
            _transfer_weights(step, target, tuple(incoming)),
            frozenset({target.posting}),
        ),
    )


def reduce(  # noqa: PLR0913 - individual selection and aggregate balance are distinct inputs
    step: Step,
    event: Event,
    cost: CostLeg,
    available: tuple[Holding, ...],
    selection: Selection | None,
    *,
    pool: Holding[Pool] | None = None,
) -> CostResult:
    """Consume only established lots; separate proceeds from released cost."""
    gross, fee_legs, issues = _trade(step, event, cost, acquisition=False)
    updates: tuple[Holding, ...] = ()
    pool_updates: tuple[Holding[Pool], ...] = ()
    if pool is None:
        chosen = select_units(
            step, cost, available, selection=selection, mode=ConsumeMode.POLICY
        )
        slices, updates = zip(
            *(
                slice_holding(held, units, cost.policy.rounding)
                for held, units in chosen
            ),
            strict=True,
        )
        changes: tuple[BookChange, ...] = tuple(
            replace(
                inventory_change(step, cost, consumed, reduction=True),
                selection=selection.revision if selection else None,
            )
            for consumed in slices
        )
    else:
        consumed, remaining = slice_holding(pool, _requested(cost), pool.asset.rounding)
        changes = (inventory_change(step, cost, consumed, reduction=True),)
        pool_updates = (remaining,)
    if any(change.asset.currency != gross.commodity for change in changes):
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.BOOKING_SHAPE, available, pool=pool)
        )
    targets = tuple(
        (
            child_id(change.allocation, RecordKind.DISPOSAL, SemanticKey("realized")),
            change.allocation,
            negate(change.units),
        )
        for change in changes
    )
    fees = _attribute(step, cost, fee_legs, targets, FeeTreatment.EXPENSED)
    proceeds = _shares(gross.amount, targets, cost.policy.rounding)
    disposals = tuple(
        Disposal(
            target,
            change,
            Money(amount, gross.commodity),
            total(fee.money.amount for fee in fees if fee.target == target)
            if cost.fees.method != FeeMethod.NONE
            else None,
            cost.fees.declaration,
        )
        for (target, _, _), change, amount in zip(
            targets, changes, proceeds, strict=True
        )
    )
    weights = cost_weights(step, cost, changes, gross.commodity)
    result = negate(total((gross.amount, *(weight.amount for weight in weights))))
    result_leg = None
    if result != ZERO:
        result_leg = _result_leg(step, event, cost, gross.commodity, result)
    return CostResult(
        changes,
        updates,
        weights,
        frozenset({cost.posting}),
        fees,
        disposals,
        result_leg,
        issues,
        pool_updates=pool_updates,
    )


def _result_leg(
    step: Step, event: Event, cost: CostLeg, currency: SemanticKey, result: ExactDecimal
) -> Leg:
    if cost.policy.result_category is None:
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.BOOKING_POLICY)
        )
    key = SemanticKey("book-result")
    if any(leg.key == key for leg in event.legs):
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.BOOKING_SHAPE)
        )
    return Leg(
        key,
        LegKind.BOUNDARY,
        currency,
        result,
        None,
        None,
        cost.policy.result_category,
        None,
        cost.policy.declaration,
        role=PostingRole.BOOK_RESULT,
    )
