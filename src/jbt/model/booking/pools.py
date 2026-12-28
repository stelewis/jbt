"""Aggregate cost pools, without selecting constituent lots."""

from dataclasses import replace
from typing import TYPE_CHECKING

from jbt.domain.identity import child_id
from jbt.domain.ids import RecordKind, SemanticKey
from jbt.domain.inventory import (
    OperationKind,
)
from jbt.domain.quantity import exceeds, negate
from jbt.model.booking.lots import realize, require_book_currency
from jbt.model.booking.records import (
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
    from jbt.model.booking.policy import Pool
    from jbt.model.booking.records import BookChange, Change, Entry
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
    pool: Pool,
    acquired: CostResult,
    current: Holding[Pool] | None,
) -> CostResult:
    """Enter every root in the pool in the same step as its creation."""
    require_current(entry, current)
    changes = []
    for root in acquired.updates:
        if root.asset.currency != pool.currency:
            raise entry.blocked(FindingCode.POOL_CONVERSION, (root,))
        # A second allocation contributes the root without duplicating units.
        source = entry.change(opposite_holding(root), reduction=True)
        allocation = child_id(
            source.allocation, RecordKind.ALLOCATION, SemanticKey("pool-entry")
        )
        target = Holding(pool, root.units, root.components, root.fees)
        changes.extend(
            _pool_pair(entry, source, target, allocation=allocation, contribution=True)
        )
        current = receive_holding(current, target)
    if current is None:
        raise entry.blocked(FindingCode.OPENING_LOTS)
    return replace(
        acquired,
        changes=(*acquired.changes, *changes),
        updates=(),
        pool_updates=(current,),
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
