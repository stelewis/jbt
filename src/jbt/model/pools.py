"""Replay aggregate cost without selecting constituent lots."""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.identity import child_id, transit_pool_id
from jbt.domain.ids import RecordKind, SemanticKey
from jbt.domain.inventory import (
    ZERO,
    CarryingComponent,
    Components,
    FeeTreatment,
    Money,
    OperationKind,
)
from jbt.domain.quantity import negate, total
from jbt.model.inventory import (
    BookChange,
    Change,
    Conversion,
    CostResult,
    Holding,
    InventoryBlockedError,
    Pool,
    cost_weights,
    inventory_change,
    inventory_issue,
    opposite_holding,
    receive_holding,
    slice_holding,
)
from jbt.model.quantity import FindingCode

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.domain.ids import RecordId
    from jbt.domain.numbers import ExactDecimal, RoundingPolicy
    from jbt.model.inventory import CostLeg
    from jbt.model.ordering import Step
    from jbt.model.quantity import Leg, Validity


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
            raise ValueError("transit_transfer_required")  # noqa: EM101
        return replace(
            self.pool,
            identity=transit_pool_id(
                leg.transfer.entity, self.pool.identity, leg.transfer_key
            ),
            transfer=leg.transfer,
        )


def _converted(
    step: Step,
    cost: CostLeg,
    policy: PoolPolicy,
    root: Holding,
    allocation: RecordId,
) -> tuple[Holding[Pool], tuple[Conversion, ...]]:
    pool = policy.pool
    if root.asset.currency == pool.currency:
        return Holding(pool, root.units, root.components, root.fees), ()
    conversions = []
    source = root.components
    components = {
        CarryingComponent.PRINCIPAL: source.principal,
        CarryingComponent.CAPITALIZED_FEE: source.capitalized_fee,
        CarryingComponent.EXPENSED_FEE: source.expensed_fee,
    }
    running: dict[CarryingComponent, ExactDecimal] = {}
    for kind, amount in components.items():
        if amount is None or not amount.rational().numerator:
            continue
        quote = policy.quotes.get((root.asset.identity, kind))
        if (
            quote is None
            or quote.source != root.asset.currency
            or quote.target != pool.currency
        ):
            raise InventoryBlockedError(
                inventory_issue(step, cost, FindingCode.POOL_CONVERSION, (root,))
            )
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
        fees.append(
            replace(
                fee,
                book_amount=total(
                    (quote.convert(through), negate(quote.convert(prior)))
                ),
            )
        )
    return (
        Holding(
            pool,
            root.units,
            Components(*(components[kind] for kind in CarryingComponent)),
            tuple(fees),
        ),
        tuple(conversions),
    )


def contribute(
    step: Step,
    cost: CostLeg,
    policy: PoolPolicy,
    acquired: CostResult,
    current: Holding[Pool] | None,
) -> CostResult:
    """Enter every root in the pool in the same step as its creation."""
    pool = policy.pool
    require_current(step, cost, current)
    changes, conversions = [], []
    for root in acquired.updates:
        if pool.eligible and root.asset.identity not in pool.eligible:
            raise InventoryBlockedError(
                inventory_issue(step, cost, FindingCode.POOL_ELIGIBILITY, (root,))
            )
        # A second allocation contributes the root without duplicating economic units.
        source = inventory_change(step, cost, opposite_holding(root), reduction=True)
        allocation = child_id(
            source.allocation, RecordKind.ALLOCATION, SemanticKey("pool-entry")
        )
        target, converted = _converted(step, cost, policy, root, allocation)
        changes.extend(
            _allocation_pair(step, source, target, cost, allocation, entry=True)
        )
        conversions.extend(converted)
        current = receive_holding(current, target)
    if current is None:
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.OPENING_LOTS)
        )
    return replace(
        acquired,
        changes=(*acquired.changes, *changes),
        updates=(),
        pool_updates=(current,),
        conversions=tuple(conversions),
    )


def _allocation_pair(  # noqa: PLR0913 - separate source and target identities
    step: Step,
    source: BookChange,
    target: Holding[Pool],
    cost: CostLeg,
    allocation: RecordId,
    *,
    entry: bool,
) -> tuple[BookChange, Change[Pool]]:
    kind = OperationKind.POOL_ENTRY if entry else OperationKind.TRANSFER
    policy = target.asset.declaration if entry else source.policy
    return (
        replace(
            source,
            kind=kind,
            policy=policy,
            allocation=allocation,
            identity=child_id(allocation, RecordKind.CHANGE, SemanticKey("source")),
        ),
        replace(
            inventory_change(step, cost, target, reduction=False),
            kind=kind,
            policy=policy,
            allocation=allocation,
            identity=child_id(allocation, RecordKind.CHANGE, SemanticKey("target")),
            transfer=source.transfer,
        ),
    )


def require_available(
    step: Step, cost: CostLeg, current: Holding[Pool] | None
) -> Holding[Pool]:
    """Reject constituent selection and require an available carrying balance."""
    require_current(step, cost, current)
    units = cost.leg.amount
    requested = negate(units) if int(units.coefficient) < 0 else units
    if cost.leg.broker_lot is not None or cost.leg.matches:
        code = FindingCode.SELECTION_INVALID
    elif (
        current is None
        or current.units.rational().subtract(requested.rational()).numerator < 0
    ):
        code = FindingCode.INVENTORY_SHORTAGE
    elif (
        current.components.principal is None
        or current.components.capitalized_fee is None
    ):
        code = FindingCode.BASIS_UNKNOWN
    else:
        return current
    raise InventoryBlockedError(inventory_issue(step, cost, code, pool=current))


def require_current(step: Step, cost: CostLeg, current: Holding[Pool] | None) -> None:
    """Do not reinterpret an existing balance under a different pool."""
    if current is not None and current.asset != cost.pool:
        raise InventoryBlockedError(
            inventory_issue(step, cost, FindingCode.POOL_POLICY, pool=current)
        )


def move_pool(
    step: Step,
    source: CostLeg,
    target: CostLeg,
    current: Holding[Pool] | None,
    destination: Holding[Pool] | None,
) -> tuple[CostResult, CostResult]:
    """Move a pro-rata aggregate, including its original fee lineage."""
    left, right = source.pool, target.pool
    if (
        left is None
        or right is None
        or left.currency != right.currency
        or left.treatment != right.treatment
        or (
            right.eligible
            and (not left.eligible or not left.eligible <= right.eligible)
        )
        or target.leg.broker_lot is not None
        or target.leg.matches
    ):
        raise InventoryBlockedError(
            inventory_issue(step, source, FindingCode.TRANSFER_INVENTORY, pool=current)
        )
    held = require_available(step, source, current)
    require_current(step, target, destination)
    consumed, retained = slice_holding(held, negate(source.leg.amount), left.rounding)
    outgoing = replace(
        inventory_change(step, source, consumed, reduction=True),
        transfer=source.leg.transfer,
    )
    incoming = opposite_holding(replace(consumed, asset=right))
    prior, next_change = _allocation_pair(
        step, outgoing, incoming, target, outgoing.allocation, entry=False
    )
    return (
        CostResult(
            (prior,),
            (),
            cost_weights(step, source, (prior,), left.currency),
            frozenset({source.posting}),
            pool_updates=(retained,),
        ),
        CostResult(
            (next_change,),
            (),
            cost_weights(step, target, (next_change,), right.currency),
            frozenset({target.posting}),
            pool_updates=(receive_holding(destination, incoming),),
        ),
    )
