"""Replay linked cost transfers without sharing inventory between links."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.identity import child_id
from jbt.domain.ids import RecordKind, SemanticKey
from jbt.domain.inventory import ZERO
from jbt.domain.quantity import equal, exceeds, is_negative, is_positive, negate, total
from jbt.model.booking.lots import ConsumeMode, select_units
from jbt.model.booking.pools import move_pool
from jbt.model.booking.records import (
    CostResult,
    Entry,
    InventoryBlockedError,
    opposite_holding,
    receive_holding,
    slice_holding,
)
from jbt.model.findings import FindingCode

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from jbt.domain.ids import RecordId
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking.records import CostLeg, Holding, Inventory, Selection
    from jbt.model.booking.review import BookingReview
    from jbt.model.booking.steps import BalanceKey, Step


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
        arrival = is_positive(member.leg.amount)
        source, target = (transit, member) if arrival else (member, transit)
        result.append(Movement(source, target, arrival, link))
    if len(costs) != 2 * len(result) or len(
        {movement.operand.posting for movement in result}
    ) != len(result):
        return None
    return tuple(sorted(result, key=lambda movement: movement.operand.leg.key.value))


class TransitLedger:
    """Which origins each link has carried into transit."""

    def __init__(self, transfers: Iterable[tuple[Movement, ...]]) -> None:
        """Count arrivals per link across all transfer events."""
        self.arrivals: dict[SemanticKey, int] = defaultdict(int)
        self.origins: dict[SemanticKey, set[RecordId]] = defaultdict(set)
        for pairs in transfers:
            for pair in pairs:
                if pair.arrival:
                    self.arrivals[pair.link] += 1

    def record(self, cost: CostLeg, effect: CostResult) -> None:
        """Remember the lots a committed departure moved out."""
        link = cost.leg.transfer_key
        if (
            cost.leg.source_leg is None
            and link is not None
            and is_negative(cost.leg.amount)
            and cost.pool is None
        ):
            self.origins[link].update(h.asset.identity for h in effect.updates)

    def ambiguous(
        self,
        incoming: tuple[Movement, ...],
        departed: Mapping[SemanticKey, set[RecordId]],
    ) -> frozenset[SemanticKey]:
        """Links whose split arrivals need an explicit lot mapping."""
        return frozenset(
            pair.link
            for pair in incoming
            if self.arrivals[pair.link] > 1
            and len(self.origins.get(pair.link, set()) | departed.get(pair.link, set()))
            > 1
        )


def transfer(
    step: Step,
    pairs: tuple[Movement, ...],
    inventory: Inventory,
    transit: TransitLedger,
    review: BookingReview,
) -> tuple[tuple[CostLeg, CostResult], ...]:
    """Stage every pair before the booking owner can commit the step."""
    staged = inventory.staged(
        cost.location for pair in pairs for cost in (pair.source, pair.target)
    )
    aggregate = _pool_transfers(
        step, tuple(p for p in pairs if p.source.pool is not None), staged
    )
    individual = tuple(pair for pair in pairs if pair.source.pool is None)
    departures = tuple(pair for pair in individual if not pair.arrival)
    phase = _Phase(step, staged, review)
    outgoing = phase.apply(departures, explicit=frozenset())
    departed: dict[SemanticKey, set[RecordId]] = defaultdict(set)
    for cost, effect in outgoing:
        if cost.leg.source_leg is not None and cost.leg.transfer_key is not None:
            departed[cost.leg.transfer_key].update(
                holding.asset.identity for holding in effect.updates
            )
    incoming = tuple(pair for pair in individual if pair.arrival)
    explicit = transit.ambiguous(incoming, departed)
    return (*aggregate, *outgoing, *phase.apply(incoming, explicit=explicit))


def _pool_transfers(
    step: Step, pairs: tuple[Movement, ...], staged: Inventory
) -> tuple[tuple[CostLeg, CostResult], ...]:
    results = []
    for pair in sorted(pairs, key=lambda member: member.arrival):
        source, target = pair.source, pair.target
        effects = move_pool(
            Entry(step, source),
            Entry(step, target),
            staged.pools.get(source.location),
            staged.pools.get(target.location),
        )
        for cost, effect in zip((source, target), effects, strict=True):
            staged.commit(cost.location, effect)
            results.append((cost, effect))
    return tuple(results)


type _Plan = tuple[Movement, Selection | None, tuple[tuple[Holding, ExactDecimal], ...]]


class _Phase:
    """Select every pair against the pre-phase balances, then apply."""

    def __init__(self, step: Step, staged: Inventory, review: BookingReview) -> None:
        self.step = step
        self.staged = staged
        self.review = review

    def apply(
        self, pairs: tuple[Movement, ...], *, explicit: frozenset[SemanticKey]
    ) -> tuple[tuple[CostLeg, CostResult], ...]:
        available = {
            key: self.staged.lots_at(key)
            for key in {pair.source.location for pair in pairs}
        }
        plans = self._select(pairs, available, explicit)
        effects = []
        withdrawn: dict[tuple[BalanceKey, RecordId], ExactDecimal] = {}
        for pair, selected, chosen in plans:
            source, target = pair.source, pair.target
            source_key = source.location
            slices, retained = [], []
            for holding, units in chosen:
                key = source_key, holding.asset.identity
                prior = withdrawn.get(key, ZERO)
                through = total((prior, units))
                if exceeds(through, holding.units):
                    raise Entry(self.step, pair.operand).blocked(
                        FindingCode.INVENTORY_SHORTAGE, available[source_key]
                    )
                taken, remaining = slice_holding(
                    holding, units, source.policy.rounding, prior_units=prior
                )
                slices.append(taken)
                retained.append(remaining)
                withdrawn[key] = through
            outgoing, incoming = self._move(pair, tuple(slices), selected)
            outgoing = replace(outgoing, updates=tuple(retained))
            self.staged.commit(source_key, outgoing)
            self.staged.commit(target.location, incoming)
            effects.extend(((source, outgoing), (target, incoming)))
        return tuple(effects)

    def _select(
        self,
        pairs: tuple[Movement, ...],
        available: dict[BalanceKey, tuple[Holding, ...]],
        explicit: frozenset[SemanticKey],
    ) -> tuple[_Plan, ...]:
        """Report every failing pair together before moving any."""
        plans = []
        issues = []
        for pair in pairs:
            held = available[pair.source.location]
            entry = Entry(self.step, pair.operand)
            mode = ConsumeMode.POLICY
            if pair.arrival:
                mode = (
                    ConsumeMode.EXPLICIT
                    if pair.link in explicit
                    else ConsumeMode.TRANSIT
                )
            try:
                selected = self.review.select(
                    entry,
                    held,
                    custody=(pair.source, pair.target),
                    automatic=mode == ConsumeMode.TRANSIT,
                )
                chosen = select_units(entry, held, selection=selected, mode=mode)
            except InventoryBlockedError as error:
                issues.extend(error.issues)
            else:
                plans.append((pair, selected, chosen))
        if issues:
            raise InventoryBlockedError(issues[0], *issues[1:])
        return tuple(plans)

    def _move(
        self, pair: Movement, slices: tuple[Holding, ...], selection: Selection | None
    ) -> tuple[CostResult, CostResult]:
        """Move signed slices and their fee lineage without realization."""
        source, target = Entry(self.step, pair.source), Entry(self.step, pair.target)
        revision = selection.revision if selection else None
        transfer = pair.source.leg.transfer
        destination = self.staged.lots.get(pair.target.location, {})
        outgoing, incoming, received = [], [], []
        for consumed in slices:
            prior = source.change(consumed, reduction=True)
            augmented = opposite_holding(consumed)
            outgoing.append(replace(prior, selection=revision, transfer=transfer))
            incoming.append(
                replace(
                    prior,
                    identity=child_id(
                        prior.allocation, RecordKind.CHANGE, SemanticKey("target")
                    ),
                    posting=pair.target.posting,
                    position=pair.target.position,
                    units=augmented.units,
                    components=augmented.components,
                    fees=augmented.fees,
                    selection=revision,
                    transfer=transfer,
                )
            )
            received.append(
                receive_holding(destination.get(consumed.asset.identity), augmented)
            )
        return (
            CostResult(
                tuple(outgoing),
                (),
                source.held_weights(tuple(outgoing)),
                frozenset({pair.source.posting}),
            ),
            CostResult(
                tuple(incoming),
                tuple(received),
                target.held_weights(tuple(incoming)),
                frozenset({pair.target.posting}),
            ),
        )
