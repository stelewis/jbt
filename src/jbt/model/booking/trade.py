"""Execution consideration and fee attribution, before any cost policy."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from jbt.domain.identity import child_id
from jbt.domain.ids import RecordKind, SemanticKey
from jbt.domain.inventory import (
    ZERO,
    ComponentBasis,
    ComponentKind,
    FeeMethod,
    Money,
    PostingRole,
)
from jbt.domain.numbers import allocate_residual
from jbt.domain.quantity import LegKind, equal, is_negative, negate, total
from jbt.model.booking.records import FeeAllocation
from jbt.model.findings import FindingCode

if TYPE_CHECKING:
    from jbt.domain.ids import RecordId
    from jbt.domain.inventory import FeeTreatment
    from jbt.domain.numbers import ExactDecimal, RoundingPolicy
    from jbt.model.booking.records import Entry, InventoryIssue
    from jbt.model.events import Event, Leg

_FEES = frozenset({PostingRole.COMMISSION, PostingRole.FEE})
_TRADE_BOUNDARIES = _FEES | {PostingRole.TAX_WITHHELD, PostingRole.ACCRUED_INTEREST}


@dataclass(frozen=True, slots=True)
class Terms:
    """Gross consideration, separable fees, and stated-figure agreement."""

    gross: Money[SemanticKey]
    fee_legs: tuple[Leg, ...]
    disagrees: bool


class FeeTarget(NamedTuple):
    """One stable recipient of an apportioned fee, weighted by units."""

    target: RecordId
    allocation: RecordId
    units: ExactDecimal


def trade_terms(event: Event, principal: Leg) -> Terms | FindingCode:
    """Resolve execution consideration before applying any cost policy."""
    acquisition = not is_negative(principal.amount)
    cash = tuple(
        leg
        for leg in event.legs
        if leg.kind == LegKind.POSITION and leg.role == PostingRole.CASH
    )
    boundary = tuple(leg for leg in event.legs if leg.kind == LegKind.BOUNDARY)
    if (
        not cash
        or len({leg.commodity for leg in cash}) != 1
        or (acquisition and any(leg.amount.rational().numerator > 0 for leg in cash))
        or any(
            leg.commodity != cash[0].commodity
            or (
                leg.amount.rational().numerator < 0
                and (acquisition or leg.role not in _FEES)
            )
            or leg.role not in _TRADE_BOUNDARIES
            for leg in boundary
        )
        or any(
            leg not in cash and leg != principal and leg not in boundary
            for leg in event.legs
        )
        or cash[0].commodity == principal.commodity
    ):
        return FindingCode.BOOKING_SHAPE
    currency = cash[0].commodity
    gross = total(
        (
            *(negate(leg.amount) if acquisition else leg.amount for leg in cash),
            *(negate(leg.amount) if acquisition else leg.amount for leg in boundary),
        )
    )
    stated = tuple(
        component
        for leg in (principal, *cash)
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
        return FindingCode.BOOKING_BALANCE
    price = principal.price
    units = principal.amount if acquisition else negate(principal.amount)
    disagrees = any(
        not equal(item.total(units), gross)
        for item in stated
        if item.basis == ComponentBasis.PER_UNIT
    ) or (
        price is not None
        and price.commodity == currency
        and not equal(
            price.amount.rational().multiply(units.rational()).exact_decimal(), gross
        )
    )
    return Terms(
        Money(gross, currency),
        tuple(leg for leg in boundary if leg.role in _FEES),
        disagrees,
    )


def executed_terms(entry: Entry, event: Event) -> Terms:
    """Require a supported trade shape for this posting."""
    terms = trade_terms(event, entry.cost.leg)
    if isinstance(terms, FindingCode):
        raise entry.blocked(terms)
    return terms


def term_issues(entry: Entry, terms: Terms) -> tuple[InventoryIssue, ...]:
    """Record a non-blocking disagreement with a stated unit price."""
    if not terms.disagrees:
        return ()
    return (entry.issue(FindingCode.STATED_TOTAL, blocking=False),)


def shares(
    amount: ExactDecimal, targets: tuple[FeeTarget, ...], rounding: RoundingPolicy
) -> tuple[ExactDecimal, ...]:
    """Apportion an amount over targets by units."""
    if len(targets) == 1:
        return (amount,)
    return allocate_residual(amount, tuple(t.units for t in targets), rounding)


def _fee_shares(
    entry: Entry, fee: Leg, posting: RecordId, targets: tuple[FeeTarget, ...]
) -> tuple[tuple[FeeTarget, ExactDecimal], ...]:
    policy = entry.cost.fees
    if policy.method == FeeMethod.PRO_RATA_UNITS:
        return tuple(
            zip(targets, shares(fee.amount, targets, policy.rounding), strict=True)
        )
    declared = [item for item in policy.slices if item.source == posting]
    by_target = {t.target: t for t in targets}
    if (
        not declared
        or len({item.target for item in declared}) != len(declared)
        or any(
            item.target not in by_target
            or item.money.commodity != fee.commodity
            or (
                item.money.amount != ZERO
                and is_negative(item.money.amount) != is_negative(fee.amount)
            )
            for item in declared
        )
        or not equal(total(item.money.amount for item in declared), fee.amount)
    ):
        raise entry.blocked(FindingCode.FEE_POLICY)
    return tuple((by_target[item.target], item.money.amount) for item in declared)


def attribute_fees(
    entry: Entry, terms: Terms, targets: tuple[FeeTarget, ...], treatment: FeeTreatment
) -> tuple[FeeAllocation, ...]:
    """Attribute each fee leg once, under the declared method."""
    policy = entry.cost.fees
    if policy.method == FeeMethod.NONE:
        return ()
    return tuple(
        FeeAllocation(
            child_id(
                target.allocation, RecordKind.FEE_ALLOCATION, SemanticKey(posting.value)
            ),
            posting,
            None,
            target.target,
            Money(share, fee.commodity),
            share,
            treatment,
            policy.declaration,
        )
        for fee in terms.fee_legs
        for posting in (child_id(entry.step.event, RecordKind.LEG, fee.key),)
        for target, share in _fee_shares(entry, fee, posting, targets)
    )
