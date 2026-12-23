"""Aggregate cost pools, without selecting constituent lots."""

from dataclasses import replace
from typing import TYPE_CHECKING

from jbt.domain.identity import child_id
from jbt.domain.ids import RecordKind, SemanticKey
from jbt.domain.inventory import (
    ZERO,
    CarryingComponent,
    Components,
    FeeTreatment,
    Money,
    OperationKind,
)
from jbt.domain.quantity import exceeds, negate, total
from jbt.model.booking.lots import realize, require_book_currency
from jbt.model.booking.records import (
    Conversion,
    CostResult,
    Holding,
    opposite_holding,
    receive_holding,
    slice_holding,
)
from jbt.model.booking.trade import executed_terms
from jbt.model.findings import FindingCode

if TYPE_CHECKING:
    from jbt.domain.ids import RecordId
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking.policy import Pool, PoolPolicy
    from jbt.model.booking.records import BookChange, Change, Entry, FeeChange
    from jbt.model.events import Event


def require_current(entry: Entry, current: Holding[Pool] | None) -> None:
    """Do not reinterpret an existing balance under a different pool."""
    if current is not None and current.asset != entry.cost.pool:
        raise entry.blocked(FindingCode.POOL_POLICY, pool=current)


def require_available(entry: Entry, current: Holding[Pool] | None) -> Holding[Pool]:
    """Reject constituent selection and require an available carrying balance."""
    require_current(entry, current)
    leg = entry.cost.leg
    if leg.broker_lot is not None or leg.matches:
        code = FindingCode.SELECTION_INVALID
    elif current is None or exceeds(entry.cost.requested, current.units):
        code = FindingCode.INVENTORY_SHORTAGE
    elif (
        current.components.principal is None
        or current.components.capitalized_fee is None
    ):
        code = FindingCode.BASIS_UNKNOWN
    else:
        return current
    raise entry.blocked(code, pool=current)


def _quote_total(
    entry: Entry, policy: PoolPolicy, root: Holding, allocation: RecordId
) -> tuple[dict[CarryingComponent, ExactDecimal | None], list[Conversion]]:
    """Convert each nonzero carrying component under its own quote."""
    source, pool = root.components, policy.pool
    components = {
        CarryingComponent.PRINCIPAL: source.principal,
        CarryingComponent.CAPITALIZED_FEE: source.capitalized_fee,
        CarryingComponent.EXPENSED_FEE: source.expensed_fee,
    }
    conversions = []
    for kind, amount in components.items():
        if amount is None or not amount.rational().numerator:
            continue
        quote = policy.quotes.get((root.asset.identity, kind))
        if (
            quote is None
            or quote.source != root.asset.currency
            or quote.target != pool.currency
        ):
            raise entry.blocked(FindingCode.POOL_CONVERSION, (root,))
        converted = quote.convert(amount)
        components[kind] = converted
        conversions.append(
            Conversion(
                allocation,
                pool.declaration,
                kind,
                Money(amount, quote.source),
                Money(converted, quote.target),
                quote.rate,
                quote.evidence,
            )
        )
    return components, conversions


def _converted_fees(
    policy: PoolPolicy,
    root: Holding,
    components: dict[CarryingComponent, ExactDecimal | None],
) -> list[FeeChange]:
    """Convert fee lineage so rounded slices sum to the component rate."""
    running: dict[CarryingComponent, ExactDecimal] = {}
    fees = []
    for fee in root.fees:
        if fee.book_amount is None or not fee.book_amount.rational().numerator:
            fees.append(fee)
            continue
        if fee.allocation.treatment == FeeTreatment.ATTRIBUTION_ONLY:
            fees.append(replace(fee, book_amount=None))
            continue
        kind = (
            CarryingComponent.CAPITALIZED_FEE
            if fee.allocation.treatment == FeeTreatment.CAPITALIZED
            else CarryingComponent.EXPENSED_FEE
        )
        if components[kind] is None:
            fees.append(replace(fee, book_amount=None))
            continue
        quote = policy.quotes[root.asset.identity, kind]
        prior = running.get(kind, ZERO)
        through = total((prior, fee.book_amount))
        running[kind] = through
        converted = total((quote.convert(through), negate(quote.convert(prior))))
        fees.append(replace(fee, book_amount=converted))
    return fees


def _converted(
    entry: Entry, policy: PoolPolicy, root: Holding, allocation: RecordId
) -> tuple[Holding[Pool], list[Conversion]]:
    """Restate one root in the pool's currency."""
    pool = policy.pool
    if root.asset.currency == pool.currency:
        return Holding(pool, root.units, root.components, root.fees), []
    components, conversions = _quote_total(entry, policy, root, allocation)
    fees = _converted_fees(policy, root, components)
    return (
        Holding(
            pool,
            root.units,
            Components(*(components[kind] for kind in CarryingComponent)),
            tuple(fees),
        ),
        conversions,
    )


def _pool_pair(
    entry: Entry,
    source: BookChange,
    target: Holding[Pool],
    *,
    allocation: RecordId,
    contribution: bool,
) -> tuple[BookChange, Change[Pool]]:
    """Pair a source slice and its pool target under one allocation."""
    kind = OperationKind.POOL_ENTRY if contribution else OperationKind.TRANSFER
    policy = target.asset.declaration if contribution else source.policy
    received = entry.change(target, reduction=False)
    return (
        replace(
            source,
            kind=kind,
            policy=policy,
            allocation=allocation,
            identity=child_id(allocation, RecordKind.CHANGE, SemanticKey("source")),
        ),
        replace(
            received,
            kind=kind,
            policy=policy,
            allocation=allocation,
            identity=child_id(allocation, RecordKind.CHANGE, SemanticKey("target")),
            transfer=source.transfer,
        ),
    )


def contribute(
    entry: Entry,
    policy: PoolPolicy,
    acquired: CostResult,
    current: Holding[Pool] | None,
) -> CostResult:
    """Enter every root in the pool in the same step as its creation."""
    pool = policy.pool
    require_current(entry, current)
    changes, conversions = [], []
    for root in acquired.updates:
        if pool.eligible and root.asset.identity not in pool.eligible:
            raise entry.blocked(FindingCode.POOL_ELIGIBILITY, (root,))
        # A second allocation contributes the root without duplicating units.
        source = entry.change(opposite_holding(root), reduction=True)
        allocation = child_id(
            source.allocation, RecordKind.ALLOCATION, SemanticKey("pool-entry")
        )
        target, converted = _converted(entry, policy, root, allocation)
        changes.extend(
            _pool_pair(entry, source, target, allocation=allocation, contribution=True)
        )
        conversions.extend(converted)
        current = receive_holding(current, target)
    if current is None:
        raise entry.blocked(FindingCode.OPENING_LOTS)
    return replace(
        acquired,
        changes=(*acquired.changes, *changes),
        updates=(),
        pool_updates=(current,),
        conversions=tuple(conversions),
    )


def reduce_pool(entry: Entry, event: Event, held: Holding[Pool]) -> CostResult:
    """Release a pro-rata share of an aggregate balance."""
    terms = executed_terms(entry, event)
    consumed, remaining = slice_holding(held, entry.cost.requested, held.asset.rounding)
    changes = (entry.change(consumed, reduction=True),)
    require_book_currency(entry, terms, changes, (), pool=held)
    return replace(realize(entry, event, terms, changes), pool_updates=(remaining,))


def move_pool(
    source: Entry,
    target: Entry,
    current: Holding[Pool] | None,
    destination: Holding[Pool] | None,
) -> tuple[CostResult, CostResult]:
    """Move a pro-rata aggregate, including its original fee lineage."""
    left, right = source.cost.pool, target.cost.pool
    if (
        left is None
        or right is None
        or left.currency != right.currency
        or left.treatment != right.treatment
        or (
            right.eligible
            and (not left.eligible or not left.eligible <= right.eligible)
        )
        or target.cost.leg.broker_lot is not None
        or target.cost.leg.matches
    ):
        raise source.blocked(FindingCode.TRANSFER_INVENTORY, pool=current)
    held = require_available(source, current)
    require_current(target, destination)
    consumed, retained = slice_holding(
        held, negate(source.cost.leg.amount), left.rounding
    )
    outgoing = replace(
        source.change(consumed, reduction=True), transfer=source.cost.leg.transfer
    )
    incoming = opposite_holding(replace(consumed, asset=right))
    prior, moved = _pool_pair(
        target, outgoing, incoming, allocation=outgoing.allocation, contribution=False
    )
    return (
        CostResult(
            (prior,),
            (),
            source.weights((prior,), left.currency),
            frozenset({source.cost.posting}),
            pool_updates=(retained,),
        ),
        CostResult(
            (moved,),
            (),
            target.weights((moved,), right.currency),
            frozenset({target.cost.posting}),
            pool_updates=(receive_holding(destination, incoming),),
        ),
    )
