"""Individual lots: openings, acquisitions, selection, and realization."""

from dataclasses import replace
from enum import Enum, auto
from typing import TYPE_CHECKING

from jbt.domain.identity import child_id
from jbt.domain.ids import RecordKind, SemanticKey
from jbt.domain.inventory import (
    ZERO,
    BookingMethod,
    Components,
    FeeMethod,
    FeeTreatment,
    Money,
    OperationKind,
    PostingRole,
)
from jbt.domain.quantity import LegKind, equal, exceeds, negate, total
from jbt.domain.time import DATE_ROLES
from jbt.model.booking.records import (
    CostResult,
    Disposal,
    FeeAllocation,
    FeeChange,
    Holding,
    Lot,
    fee_totals,
    opposite_amount,
    slice_holding,
)
from jbt.model.booking.trade import (
    FeeTarget,
    attribute_fees,
    executed_terms,
    shares,
    term_issues,
)
from jbt.model.events import Leg, event_dates, leg_dates
from jbt.model.findings import FindingCode

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking.policy import OpeningLot, Pool
    from jbt.model.booking.records import (
        BookChange,
        CostLeg,
        Entry,
        LotSelection,
        Selection,
    )
    from jbt.model.booking.trade import Terms
    from jbt.model.events import Event


class ConsumeMode(Enum):
    """Determine when an inventory operation can choose its own lots."""

    POLICY = auto()
    TRANSIT = auto()
    EXPLICIT = auto()


def _initial_fee_changes(fees: tuple[FeeAllocation, ...]) -> tuple[FeeChange, ...]:
    return tuple(FeeChange(fee, fee.money.amount, fee.book_amount) for fee in fees)


def _invalid_opening(entry: Entry, opening: OpeningLot) -> bool:
    cost, currency = entry.cost, opening.currency
    principal = opening.principal
    return (
        currency is None
        or opening.position != cost.position
        or opening.units.rational().numerator <= 0
        or len({fee.key for fee in opening.fees}) != len(opening.fees)
        or (opening.acquired is not None and opening.acquired > entry.step.when)
        or (
            principal is not None
            and (
                principal.commodity != currency
                or principal.amount.rational().numerator < 0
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
    )


def _open_lot(entry: Entry, opening: OpeningLot) -> Holding:
    cost = entry.cost
    if _invalid_opening(entry, opening) or (currency := opening.currency) is None:
        raise entry.blocked(FindingCode.OPENING_LOTS)
    lot = Lot(
        child_id(cost.posting, RecordKind.LOT, opening.origin),
        entry.step.identity,
        cost.posting,
        opening.origin,
        cost.leg.commodity,
        currency,
        opening.acquired,
        opening.broker_lot,
        opening.declaration,
    )
    allocation = entry.allocation(lot)
    fee_changes = _initial_fee_changes(
        tuple(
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
    )
    capitalized, expensed = fee_totals(fee_changes, complete=opening.fees_complete)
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


def open_lots(entry: Entry, openings: tuple[OpeningLot, ...]) -> CostResult:
    """Initialize dated roots from evidence on one opening posting."""
    if (
        not openings
        or len({o.origin for o in openings}) != len(openings)
        or not equal(total(o.units for o in openings), entry.cost.leg.amount)
    ):
        raise entry.blocked(FindingCode.OPENING_LOTS)
    holdings = tuple(_open_lot(entry, opening) for opening in openings)
    changes = tuple(entry.change(holding, reduction=False) for holding in holdings)
    currencies = {holding.asset.currency for holding in holdings}
    if len(currencies) != 1:
        raise entry.blocked(FindingCode.OPENING_LOTS)
    return CostResult(
        changes,
        holdings,
        entry.weights(changes, next(iter(currencies))),
        frozenset({entry.cost.posting}),
        tuple(fee.allocation for holding in holdings for fee in holding.fees),
    )


def _acquisition_date(event: Event, cost: CostLeg) -> date | None:
    index = DATE_ROLES.index(cost.policy.date_role)
    return leg_dates(cost.leg)[index].resolve(event_dates(event)[index])


def acquire(entry: Entry, event: Event) -> CostResult:
    """Establish carrying components without duplicating cash or fees."""
    cost = entry.cost
    terms = executed_terms(entry, event)
    origin = SemanticKey("acquisition")
    lot = Lot(
        child_id(cost.posting, RecordKind.LOT, origin),
        entry.step.identity,
        cost.posting,
        origin,
        cost.leg.commodity,
        terms.gross.commodity,
        _acquisition_date(event, cost),
        cost.leg.broker_lot,
        None,
    )
    treatment = cost.fees.treatment
    fees = attribute_fees(
        entry,
        terms,
        (FeeTarget(lot.identity, entry.allocation(lot), cost.leg.amount),),
        treatment,
    )
    fee_changes = _initial_fee_changes(fees)
    complete = cost.fees.method != FeeMethod.NONE
    capitalized, expensed = fee_totals(fee_changes, complete=True)
    if not complete and treatment == FeeTreatment.CAPITALIZED:
        raise entry.blocked(FindingCode.FEE_POLICY)
    holding = Holding(
        lot,
        cost.leg.amount,
        Components(terms.gross.amount, capitalized, expensed if complete else None),
        fee_changes,
    )
    change = replace(
        entry.change(holding, reduction=False), kind=OperationKind.ACQUISITION
    )
    capitalized_fees = (
        child_id(event.identity, RecordKind.LEG, fee.key)
        for fee in terms.fee_legs
        if treatment == FeeTreatment.CAPITALIZED
    )
    return CostResult(
        (change,),
        (holding,),
        entry.weights((change,), terms.gross.commodity),
        frozenset({cost.posting, *capitalized_fees}),
        fees,
        issues=term_issues(entry, terms),
    )


def _policy_order(entry: Entry, candidates: tuple[Holding, ...]) -> tuple[Holding, ...]:
    """Apply the declared booking method to more than one candidate."""
    if len(candidates) <= 1:
        return candidates
    method = entry.cost.policy.method
    if method == BookingMethod.STRICT:
        raise entry.blocked(FindingCode.AMBIGUOUS_LOT, candidates)
    direction = -1 if method == BookingMethod.LIFO else 1

    def order_key(holding: Holding) -> tuple[int, str, str]:
        if (acquired := holding.asset.acquired) is None:
            raise entry.blocked(FindingCode.ACQUISITION_DATE, candidates)
        return (
            direction * acquired.toordinal(),
            holding.asset.origin.value,
            holding.asset.identity.value,
        )

    return tuple(sorted(candidates, key=order_key))


def _broker_holding(
    entry: Entry, candidates: tuple[Holding, ...], label: str
) -> Holding:
    stated = tuple(h for h in candidates if h.asset.broker_lot == label)
    if len(stated) != 1:
        code = FindingCode.AMBIGUOUS_LOT if stated else FindingCode.BROKER_LOT
        raise entry.blocked(code, candidates)
    return stated[0]


def _matched_units(
    entry: Entry, candidates: tuple[Holding, ...]
) -> tuple[tuple[Holding, ExactDecimal], ...]:
    """Follow source-stated broker matches."""
    leg, matches = entry.cost.leg, entry.cost.leg.matches
    if (
        leg.broker_lot is not None
        or len({match.label for match in matches}) != len(matches)
        or any(match.units.rational().numerator <= 0 for match in matches)
        or not equal(total(match.units for match in matches), entry.cost.requested)
    ):
        raise entry.blocked(FindingCode.BROKER_MATCH, candidates)
    return tuple(
        (_broker_holding(entry, candidates, match.label), match.units)
        for match in matches
    )


def _reviewed_units(
    entry: Entry, candidates: tuple[Holding, ...], selection: LotSelection
) -> tuple[tuple[Holding, ExactDecimal], ...]:
    """Follow a reviewed selection of exact slices."""
    available = {holding.asset.identity: holding for holding in candidates}
    if any(
        item.position != entry.cost.position
        or item.lot not in available
        or exceeds(item.units, available[item.lot].units)
        for item in selection.slices
    ) or not equal(
        total(item.units for item in selection.slices), entry.cost.requested
    ):
        raise entry.blocked(FindingCode.SELECTION_INVALID, candidates)
    return tuple((available[item.lot], item.units) for item in selection.slices)


def _selected_units(
    entry: Entry,
    candidates: tuple[Holding, ...],
    selection: Selection | None,
    mode: ConsumeMode,
) -> tuple[tuple[Holding, ExactDecimal], ...]:
    """Source matches, then broker labels, then review, then policy."""
    leg = entry.cost.leg
    if leg.matches:
        return _matched_units(entry, candidates)
    if leg.broker_lot is not None:
        holding = _broker_holding(entry, candidates, leg.broker_lot)
        return ((holding, entry.cost.requested),)
    if selection is not None:
        return _reviewed_units(entry, candidates, selection.body)
    if mode == ConsumeMode.EXPLICIT:
        raise entry.blocked(FindingCode.SELECTION_REQUIRED, candidates)
    if mode == ConsumeMode.TRANSIT:
        return tuple((holding, holding.units) for holding in candidates)
    return tuple(
        (holding, holding.units) for holding in _policy_order(entry, candidates)
    )


def select_units(
    entry: Entry,
    available: tuple[Holding, ...],
    *,
    selection: Selection | None,
    mode: ConsumeMode,
) -> tuple[tuple[Holding, ExactDecimal], ...]:
    """Choose exact units without changing any candidate carrying balance."""
    remaining = entry.cost.requested
    if exceeds(remaining, total(h.units for h in available)):
        raise entry.blocked(FindingCode.INVENTORY_SHORTAGE, available)
    chosen = []
    for holding, wanted in _selected_units(entry, available, selection, mode):
        if not remaining.rational().numerator:
            break
        if exceeds(wanted, holding.units):
            raise entry.blocked(FindingCode.INVENTORY_SHORTAGE, available)
        if (
            holding.components.principal is None
            or holding.components.capitalized_fee is None
        ):
            raise entry.blocked(FindingCode.BASIS_UNKNOWN, available)
        units = wanted if exceeds(remaining, wanted) else remaining
        chosen.append((holding, units))
        remaining = total((remaining, negate(units)))
    return tuple(chosen)


def _result_leg(
    entry: Entry, event: Event, currency: SemanticKey, result: ExactDecimal
) -> Leg:
    policy = entry.cost.policy
    if policy.result_category is None:
        raise entry.blocked(FindingCode.BOOKING_POLICY)
    key = SemanticKey("book-result")
    if any(leg.key == key for leg in event.legs):
        raise entry.blocked(FindingCode.BOOKING_SHAPE)
    return Leg(
        key,
        LegKind.BOUNDARY,
        currency,
        result,
        category=policy.result_category,
        policy=policy.declaration,
        role=PostingRole.BOOK_RESULT,
    )


def require_book_currency(
    entry: Entry,
    terms: Terms,
    changes: tuple[BookChange, ...],
    held: tuple[Holding, ...],
    *,
    pool: Holding[Pool] | None = None,
) -> None:
    """Proceeds and released cost share one book currency."""
    if any(change.asset.currency != terms.gross.commodity for change in changes):
        raise entry.blocked(FindingCode.BOOKING_SHAPE, held, pool=pool)


def realize(
    entry: Entry, event: Event, terms: Terms, changes: tuple[BookChange, ...]
) -> CostResult:
    """Separate proceeds and fees from the released carrying cost."""
    cost, currency = entry.cost, terms.gross.commodity
    targets = tuple(
        FeeTarget(
            child_id(change.allocation, RecordKind.DISPOSAL, SemanticKey("realized")),
            change.allocation,
            negate(change.units),
        )
        for change in changes
    )
    fees = attribute_fees(entry, terms, targets, FeeTreatment.EXPENSED)
    proceeds = shares(terms.gross.amount, targets, cost.policy.rounding)
    disposals = tuple(
        Disposal(
            target.target,
            change,
            Money(amount, currency),
            total(fee.money.amount for fee in fees if fee.target == target.target)
            if cost.fees.method != FeeMethod.NONE
            else None,
            cost.fees.declaration,
            cost_principal=opposite_amount(change.components.principal),
            cost_fees=opposite_amount(change.components.capitalized_fee),
        )
        for target, change, amount in zip(targets, changes, proceeds, strict=True)
    )
    weights = entry.weights(changes, currency)
    result = negate(total((terms.gross.amount, *(w.amount for w in weights))))
    return CostResult(
        changes,
        (),
        weights,
        frozenset({cost.posting}),
        fees,
        disposals,
        _result_leg(entry, event, currency, result) if result != ZERO else None,
        term_issues(entry, terms),
    )


def reduce_lots(
    entry: Entry,
    event: Event,
    available: tuple[Holding, ...],
    selection: Selection | None,
) -> CostResult:
    """Consume only established lots."""
    terms = executed_terms(entry, event)
    chosen = select_units(
        entry, available, selection=selection, mode=ConsumeMode.POLICY
    )
    rounding = entry.cost.policy.rounding
    slices, updates = zip(
        *(slice_holding(held, units, rounding) for held, units in chosen), strict=True
    )
    changes = tuple(
        replace(
            entry.change(consumed, reduction=True),
            selection=selection.revision if selection else None,
        )
        for consumed in slices
    )
    require_book_currency(entry, terms, changes, available)
    return replace(realize(entry, event, terms, changes), updates=updates)
