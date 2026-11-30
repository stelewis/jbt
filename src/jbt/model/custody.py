"""Replay linked cost transfers without sharing inventory between links."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.inventory import ZERO
from jbt.domain.quantity import equal, negate, total
from jbt.model.inventory import (
    ConsumeMode,
    InventoryBlockedError,
    candidates,
    inventory_issue,
    move,
    select_units,
    slice_holding,
)
from jbt.model.pools import move_pool
from jbt.model.quantity import FindingCode

if TYPE_CHECKING:
    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking_review import BookingReview
    from jbt.model.inventory import CostLeg, CostResult, Holding, Pool, Selection
    from jbt.model.ordering import BalanceKey, Step


type Holdings = dict[RecordId, Holding]


def location(cost: CostLeg) -> BalanceKey:
    """Keep independently matched transfers separate in the transit holding."""
    leg = cost.leg
    return cost.position, leg.transfer_key if leg.source_leg is not None else None


@dataclass(frozen=True, slots=True)
class Movement:
    """A source leg and its own transit counterpart, oriented by units."""

    source: CostLeg
    target: CostLeg
    arrival: bool
    link: SemanticKey

    @property
    def operand(self) -> CostLeg:
        """Address the observed posting, using the policy of consumed custody."""
        if not self.arrival:
            return self.source
        return replace(
            self.target,
            position=self.source.position,
            policy=self.source.policy,
            fees=self.source.fees,
        )


def movements(costs: tuple[CostLeg, ...]) -> tuple[Movement, ...] | None:
    """Require one compatible cost pair for every linked cost posting."""
    native = {item.leg.key: item for item in costs if item.leg.source_leg is None}
    result = []
    for transit in costs:
        if (key := transit.leg.source_leg) is None:
            continue
        member = native.get(key)
        if (
            member is None
            or (link := member.leg.transfer_key) is None
            or transit.leg.transfer_key != link
            or member.leg.commodity != transit.leg.commodity
            or not equal(member.leg.amount, negate(transit.leg.amount))
            or member.leg.components
            or (member.pool is None) != (transit.pool is None)
        ):
            return None
        arrival = int(member.leg.amount.coefficient) > 0
        source, target = (transit, member) if arrival else (member, transit)
        result.append(Movement(source, target, arrival, link))
    if len(costs) != 2 * len(result) or len(
        {movement.operand.posting for movement in result}
    ) != len(result):
        return None
    return tuple(
        sorted(
            result,
            key=lambda movement: movement.operand.leg.key.value,
        )
    )


def update(holdings: Holdings, effect: CostResult) -> None:
    """Replace affected balances and remove fully consumed slices."""
    for holding in effect.updates:
        if holding.units.rational().numerator:
            holdings[holding.asset.identity] = holding
        else:
            del holdings[holding.asset.identity]


def transfer(  # noqa: PLR0913 - explicit event-local state and review boundary
    step: Step,
    pairs: tuple[Movement, ...],
    positions: dict[BalanceKey, Holdings],
    *,
    pools: dict[BalanceKey, Holding[Pool]],
    arrivals: dict[SemanticKey, int],
    origins: dict[SemanticKey, set[RecordId]],
    review: BookingReview,
) -> tuple[tuple[CostLeg, CostResult], ...]:
    """Stage every pair before the booking owner can commit the step."""
    pooled = tuple(pair for pair in pairs if pair.source.pool is not None)
    aggregate = _pool_movements(step, pooled, pools)
    pairs = tuple(pair for pair in pairs if pair.source.pool is None)
    pending = {
        key: dict(positions.get(key, {}))
        for key in {
            location(cost) for pair in pairs for cost in (pair.source, pair.target)
        }
    }
    departures = tuple(pair for pair in pairs if not pair.arrival)
    outgoing = _phase(step, departures, pending, review, explicit=frozenset())
    departed: dict[SemanticKey, set[RecordId]] = defaultdict(set)
    for cost, effect in outgoing:
        if cost.leg.source_leg is not None and cost.leg.transfer_key is not None:
            departed[cost.leg.transfer_key].update(
                holding.asset.identity for holding in effect.updates
            )
    incoming = tuple(pair for pair in pairs if pair.arrival)
    explicit = frozenset(
        pair.link
        for pair in incoming
        if arrivals[pair.link] > 1
        and len(origins.get(pair.link, set()) | departed.get(pair.link, set())) > 1
    )
    return (
        *aggregate,
        *outgoing,
        *_phase(step, incoming, pending, review, explicit=explicit),
    )


def _pool_movements(
    step: Step,
    pairs: tuple[Movement, ...],
    pools: dict[BalanceKey, Holding[Pool]],
) -> tuple[tuple[CostLeg, CostResult], ...]:
    pending = {
        key: pools[key]
        for pair in pairs
        for cost in (pair.source, pair.target)
        if (key := location(cost)) in pools
    }
    results = []
    for pair in sorted(pairs, key=lambda member: member.arrival):
        source, target = pair.source, pair.target
        outgoing, incoming = move_pool(
            step,
            source,
            target,
            pending.get(location(source)),
            pending.get(location(target)),
        )
        for cost, effect in ((source, outgoing), (target, incoming)):
            (holding,) = effect.pool_updates
            update_pool(pending, location(cost), holding)
            results.append((cost, effect))
    return tuple(results)


def update_pool(
    pools: dict[BalanceKey, Holding[Pool]], key: BalanceKey, holding: Holding[Pool]
) -> None:
    """Commit a pool's new balance or remove it on a full close."""
    if holding.units.rational().numerator:
        pools[key] = holding
    else:
        del pools[key]


def _phase(
    step: Step,
    pairs: tuple[Movement, ...],
    pending: dict[BalanceKey, Holdings],
    review: BookingReview,
    *,
    explicit: frozenset[SemanticKey],
) -> tuple[tuple[CostLeg, CostResult], ...]:
    available = {
        key: candidates(pending[key])
        for key in {location(pair.source) for pair in pairs}
    }
    plans: list[
        tuple[Movement, Selection | None, tuple[tuple[Holding, ExactDecimal], ...]]
    ] = []
    issues = []
    for pair in pairs:
        source, target = pair.source, pair.target
        held = available[location(source)]
        operand = pair.operand
        mode = ConsumeMode.POLICY
        if pair.arrival:
            mode = (
                ConsumeMode.EXPLICIT if pair.link in explicit else ConsumeMode.TRANSIT
            )
        try:
            selected = review.select(
                step,
                operand,
                held,
                custody=(source, target),
                automatic=mode == ConsumeMode.TRANSIT,
            )
            chosen = select_units(step, operand, held, selection=selected, mode=mode)
        except InventoryBlockedError as error:
            issues.extend(error.issues)
        else:
            plans.append((pair, selected, chosen))
    if issues:
        raise InventoryBlockedError(issues[0], *issues[1:])

    effects = []
    withdrawn: dict[tuple[BalanceKey, RecordId], ExactDecimal] = {}
    for pair, selected, chosen in plans:
        source, target = pair.source, pair.target
        source_key = location(source)
        slices, retained = [], []
        for holding, units in chosen:
            key = source_key, holding.asset.identity
            prior = withdrawn.get(key, ZERO)
            through = total((prior, units))
            if through.rational().subtract(holding.units.rational()).numerator > 0:
                raise InventoryBlockedError(
                    inventory_issue(
                        step,
                        pair.operand,
                        FindingCode.INVENTORY_SHORTAGE,
                        available[source_key],
                    )
                )
            taken, remaining = slice_holding(
                holding, units, source.policy.rounding, prior_units=prior
            )
            slices.append(taken)
            retained.append(remaining)
            withdrawn[key] = through
        outgoing, incoming = move(
            step,
            source,
            target,
            slices=tuple(slices),
            retained=tuple(retained),
            destination=pending[location(target)],
            selection=selected,
        )
        update(pending[source_key], outgoing)
        update(pending[location(target)], incoming)
        effects.extend(((source, outgoing), (target, incoming)))
    return tuple(effects)
