"""Commit ordered steps against the balances that precede them."""

from collections import defaultdict
from dataclasses import replace
from typing import TYPE_CHECKING

from jbt.domain.errors import ArithmeticDomainError, NumericLimitError
from jbt.domain.ids import SemanticKey
from jbt.domain.inventory import (
    ZERO,
    CategoryKind,
    ComponentBasis,
    ComponentKind,
    MeasurementKind,
    OperationKind,
    PostingRole,
    WeightKind,
)
from jbt.domain.numbers import BoundedRational
from jbt.domain.quantity import LegKind, negate, total
from jbt.model.booking.action_terms import ActionError, PriorBalances
from jbt.model.booking.actions import apply_action
from jbt.model.booking.lots import acquire, open_lots, reduce_lots
from jbt.model.booking.pools import contribute, reduce_pool, require_available
from jbt.model.booking.records import (
    CostResult,
    Entry,
    Inventory,
    InventoryBlockedError,
    Weight,
)
from jbt.model.booking.settlement import settlement_application
from jbt.model.booking.steps import shortage_code
from jbt.model.booking.trade import trade_terms
from jbt.model.booking.transfers import TransitLedger, transfer
from jbt.model.events import Leg, is_exchange
from jbt.model.findings import Finding, FindingCode

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.domain.ids import RecordId
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking.actions import ActionResult
    from jbt.model.booking.describe import Description
    from jbt.model.booking.ordering import Order
    from jbt.model.booking.policy import OpeningLot, PolicyIndex
    from jbt.model.booking.records import (
        Application,
        BookChange,
        CostLeg,
        InventoryIssue,
    )
    from jbt.model.booking.review import BookingReview
    from jbt.model.booking.settlement import Settlements
    from jbt.model.booking.steps import Step
    from jbt.model.events import Event

type CostEffects = tuple[tuple[CostLeg, CostResult], ...]

_EXPENSE_ROLES = frozenset(
    {
        PostingRole.COMMISSION,
        PostingRole.FEE,
        PostingRole.TAX_WITHHELD,
        PostingRole.ACCRUED_INTEREST,
        PostingRole.BORROW_FEE,
    }
)


def _weight_kind(
    leg: Leg, categories: Mapping[SemanticKey, CategoryKind]
) -> WeightKind:
    if leg.role == PostingRole.BOOK_RESULT:
        return WeightKind.BOOK_RESULT
    if leg.role == PostingRole.ROUNDING:
        return WeightKind.ROUNDING
    if leg.kind == LegKind.BOUNDARY:
        if (
            categories.get(leg.category) == CategoryKind.EXPENSE
            or leg.role in _EXPENSE_ROLES
        ):
            return WeightKind.EXPENSE
        return WeightKind.PRINCIPAL
    return (
        WeightKind.PRINCIPAL
        if leg.role == PostingRole.PRINCIPAL
        else WeightKind.CONSIDERATION
    )


def _event_weights(
    event: Event,
    effects: tuple[CostResult, ...],
    categories: Mapping[SemanticKey, CategoryKind],
    *,
    trade: Weight | None,
) -> tuple[Weight, ...]:
    """Cost weights, then every other posting's own signed amount."""
    unweighted = {posting for effect in effects for posting in effect.unweighted}
    if trade is not None:
        unweighted.add(trade.posting)
    return (
        *(weight for effect in effects for weight in effect.weights),
        *((trade,) if trade is not None else ()),
        *(
            Weight(
                posting,
                SemanticKey("consideration"),
                _weight_kind(leg, categories),
                leg.amount,
                leg.commodity,
                leg.transfer,
            )
            for leg in event.legs
            if (posting := event.leg_id(leg)) not in unweighted
        ),
    )


def _quantity_trade(event: Event) -> tuple[Weight, bool] | FindingCode:
    """Weight a quantity-measured exchange at its stated consideration."""
    principal = [
        leg
        for leg in event.legs
        if leg.kind == LegKind.POSITION and leg.role == PostingRole.PRINCIPAL
    ]
    if len(principal) != 1:
        return FindingCode.BOOKING_SHAPE
    (leg,) = principal
    if not leg.amount.rational().numerator or not any(
        component.kind == ComponentKind.PRINCIPAL
        and component.basis == ComponentBasis.TOTAL
        for component in leg.components
    ):
        return FindingCode.BOOKING_SHAPE
    terms = trade_terms(event, leg)
    if isinstance(terms, FindingCode):
        return terms
    amount = terms.gross.amount
    return (
        Weight(
            event.leg_id(leg),
            SemanticKey("principal"),
            WeightKind.PRINCIPAL,
            negate(amount) if leg.amount.coefficient.startswith("-") else amount,
            terms.gross.commodity,
        ),
        terms.disagrees,
    )


def _by_commodity(weights: tuple[Weight, ...]) -> dict[SemanticKey, list[ExactDecimal]]:
    amounts = defaultdict(list)
    for weight in weights:
        amounts[weight.commodity].append(weight.amount)
    return amounts


def _opening_offsets(event: Event, weights: tuple[Weight, ...]) -> tuple[Leg, ...]:
    """Balance an adoption against its opening equity boundary."""
    amounts = _by_commodity(weights)
    occupied = {leg.key for leg in event.legs}
    offsets = []
    for index, commodity in enumerate(sorted(amounts, key=lambda key: key.value)):
        amount = negate(total(amounts[commodity]))
        if not amount.rational().numerator:
            continue
        key = SemanticKey(f"opening-offset:{index}")
        while key in occupied:
            key = SemanticKey(f"{key.value}:offset")
        offsets.append(
            Leg(
                key,
                LegKind.BOUNDARY,
                commodity,
                amount,
                category=event.opening_offset,
                policy=event.declaration,
                role=PostingRole.PRINCIPAL,
            )
        )
    return tuple(offsets)


class _StepRejectedError(Exception):
    """A step failed before committing anything."""

    def __init__(self, *findings: Finding) -> None:
        self.findings = findings
        super().__init__(*(finding.code.value for finding in findings))


def _reject(code: FindingCode, scope: RecordId) -> _StepRejectedError:
    return _StepRejectedError(Finding(code, scope, blocking=True))


class Replay:
    """Book steps in order; a blocked step blocks everything after it."""

    def __init__(
        self,
        index: PolicyIndex,
        description: Description,
        events: dict[RecordId, Event],
        settlements: Settlements,
        review: BookingReview,
    ) -> None:
        """Start from empty balances and the descriptors to book."""
        self.index = index
        self.description = description
        self.events = events
        self.settlements = settlements
        self.review = review
        self.by_event = {step.event: step for step in description.steps}
        self.inventory = Inventory()
        self.transit = TransitLedger(description.transfers.values())
        self.openings: dict[RecordId, list[OpeningLot]] = defaultdict(list)
        for opening in index.inputs.openings:
            self.openings[opening.event].append(opening)
        self.unknown_openings = set(index.inputs.unseeded_cost_positions)
        self.quantities: dict[SemanticKey, ExactDecimal] = {}
        self.action_delta: dict[SemanticKey, BoundedRational] = defaultdict(
            lambda: BoundedRational(0, 1, 0)
        )
        self.unsafe: dict[RecordId, frozenset[SemanticKey]] = {}
        self.blocked: set[RecordId] = set()
        self.sequence: list[Step] = []
        self.findings: list[Finding] = []
        self.issues: list[InventoryIssue] = []
        self.weights: list[Weight] = []
        self.changes: list[BookChange] = []
        self.results: list[CostResult] = []
        self.actions: list[ActionResult] = []
        self.settled: list[Application] = []

    def run(self, ordering: Order) -> None:
        """Replay every step the ordering could serialize."""
        self.blocked = set(ordering.blocked)
        parents: dict[RecordId, set[RecordId]] = defaultdict(set)
        for edge in ordering.dependencies:
            parents[edge.after].add(edge.before)
        for step in ordering.steps:
            if parents[step.identity] & self.blocked:
                self.blocked.add(step.identity)
                continue
            try:
                self._require_property_bounds(step, ordering)
                self._book(step, self.events[step.event])
            except _StepRejectedError as rejected:
                self.findings.extend(rejected.findings)
                self.blocked.add(step.identity)

    def _require_property_bounds(self, step: Step, ordering: Order) -> None:
        failures = {
            position: code
            for position, bound in ordering.action_dependent.get(
                step.identity, {}
            ).items()
            if (code := bound.failure(self.action_delta[position])) is not None
        }
        if failures:
            self.unsafe[step.identity] = frozenset(failures)
            raise _reject(shortage_code(failures.values()), step.identity)

    def _book(self, step: Step, event: Event) -> None:
        if (
            step.operation in {OperationKind.REDUCTION, OperationKind.TRANSFER}
            and self.unknown_openings & step.footprint
        ):
            raise _reject(FindingCode.BASIS_UNKNOWN, event.identity)
        if step.operation == OperationKind.ACTION:
            self._book_action(step, event)
        else:
            self._book_costs(step, event)

    def _book_action(self, step: Step, event: Event) -> None:
        try:
            applied = self._determine_action(step, event)
        except (ActionError, ArithmeticDomainError, NumericLimitError) as error:
            code = (
                error.code
                if isinstance(error, ActionError)
                else FindingCode.ACTION_UNITS
            )
            raise _reject(code, event.identity) from error
        _, footprint = self.description.actions[event.identity]
        for position, holding in applied.updates:
            self.inventory.set_lot((position, None), holding)
        for leg in applied.event.legs:
            if (
                leg.position is not None
                and footprint[leg.position].policy.measurement
                == MeasurementKind.QUANTITY
            ):
                self._move_quantity(leg.position, leg.amount)
                self.action_delta[leg.position] = self.action_delta[leg.position].add(
                    leg.amount.rational()
                )
        self.events[event.identity] = applied.event
        self.sequence.append(step)
        self.weights.extend(applied.weights)
        self.changes.extend(applied.changes)
        self.actions.append(applied)

    def _determine_action(self, step: Step, event: Event) -> ActionResult:
        if event.identity in self.settlements.invalid:
            raise ActionError(FindingCode.ACTION_SETTLEMENT)
        scope, footprint = self.description.actions[event.identity]
        if event.action is not None and any(
            key in self.unknown_openings
            and item.location.commodity == event.action.commodity
            for key, item in footprint.items()
        ):
            # A successor receives a new lot; only predecessor basis is read.
            raise ActionError(FindingCode.BASIS_UNKNOWN)
        prior = PriorBalances(self.inventory.lots, self.quantities)
        applied = apply_action(step, event, footprint, scope, prior)
        if any(
            leg.role == PostingRole.BOOK_RESULT
            and leg.category not in self.index.categories
            for leg in applied.event.legs
        ):
            raise ActionError(FindingCode.BOOKING_POLICY)
        if (settlement := self.settlements.targets.get(event.identity)) is not None:
            if settlement.event not in self.by_event:
                # A settlement needs a financial payment step.
                raise ActionError(FindingCode.ACTION_SETTLEMENT)
            self.settled.append(
                settlement_application(
                    applied.event,
                    self.events[settlement.event],
                    settlement,
                    self.by_event[settlement.event],
                )
            )
        return applied

    def _move_quantity(self, position: SemanticKey, amount: ExactDecimal) -> None:
        self.quantities[position] = total((self.quantities.get(position, ZERO), amount))

    def _book_costs(self, step: Step, event: Event) -> None:
        openings = tuple(
            item
            for item in self.openings[step.event]
            if item.validity.applies(step.when)
        )
        if openings and (
            step.operation != OperationKind.OPENING
            or {item.posting_key for item in openings}
            - {cost.leg.key for cost in self.description.costs[event.identity]}
        ):
            raise _reject(FindingCode.OPENING_LOTS, event.identity)
        try:
            cost_effects = self._cost_effects(step, event, openings)
        except InventoryBlockedError as error:
            self.issues.extend(error.issues)
            raise _StepRejectedError(
                *(
                    Finding(issue.code, issue.posting, blocking=True)
                    for issue in error.issues
                )
            ) from error
        booked, weights = self._weigh(step, event, cost_effects)
        for cost, effect in cost_effects:
            if any(
                issue.code == FindingCode.OPENING_BASIS_UNKNOWN
                for issue in effect.issues
            ):
                self.unknown_openings.add(cost.position)
            self.inventory.commit(cost.location, effect)
            self.issues.extend(effect.issues)
            if step.operation == OperationKind.TRANSFER:
                self.transit.record(cost, effect)
        self.events[step.event] = booked
        if self.description.actions:
            for change in step.changes:
                if not change.cost_measured:
                    self._move_quantity(change.position, change.amount)
        self.sequence.append(step)
        self.weights.extend(weights)
        self.results.extend(effect for _, effect in cost_effects)
        self.changes.extend(c for _, effect in cost_effects for c in effect.changes)

    def _weigh(
        self, step: Step, event: Event, cost_effects: CostEffects
    ) -> tuple[Event, tuple[Weight, ...]]:
        """Add derived legs and require the event to balance."""
        effects = tuple(effect for _, effect in cost_effects)
        categories = self.index.categories
        derived = tuple(e.result for e in effects if e.result is not None)
        if any(leg.category not in categories for leg in derived):
            raise _reject(FindingCode.BOOKING_POLICY, event.identity)
        booked = replace(event, legs=(*event.legs, *derived)) if derived else event
        trade = None
        if step.operation == OperationKind.QUANTITY and is_exchange(event.legs):
            consideration = _quantity_trade(event)
            if isinstance(consideration, FindingCode):
                raise _reject(consideration, event.identity)
            trade, disagrees = consideration
            if disagrees:
                self.findings.append(
                    Finding(FindingCode.STATED_TOTAL, event.identity, blocking=False)
                )
        weights = _event_weights(booked, effects, categories, trade=trade)
        if booked.opening_offset is not None:
            offsets = _opening_offsets(booked, weights)
            booked = replace(booked, legs=(*booked.legs, *offsets))
            weights = _event_weights(booked, effects, categories, trade=None)
        if any(
            total(amounts).rational().numerator
            for amounts in _by_commodity(weights).values()
        ):
            raise _reject(FindingCode.BOOKING_BALANCE, event.identity)
        return booked, weights

    def _cost_effects(
        self, step: Step, event: Event, openings: tuple[OpeningLot, ...]
    ) -> CostEffects:
        if step.operation == OperationKind.TRANSFER:
            return transfer(
                step,
                self.description.transfers[step.event],
                self.inventory,
                self.transit,
                self.review,
            )
        costs = self.description.costs[event.identity]
        if step.operation == OperationKind.OPENING:
            return self._open(
                step, costs, openings, adoption=event.opening_offset is not None
            )
        if not costs:
            return ()
        (cost,) = costs
        entry = Entry(step, cost)
        if step.operation in {OperationKind.ACQUISITION, OperationKind.POOL_ENTRY}:
            acquired = acquire(entry, event)
            return ((cost, self._contribution(entry, acquired, self.inventory)),)
        if cost.pool is not None:
            held = require_available(entry, self.inventory.pools.get(cost.location))
            return ((cost, reduce_pool(entry, event, held)),)
        available = self.inventory.lots_at(cost.location)
        selected = self.review.select(entry, available, automatic=False)
        return ((cost, reduce_lots(entry, event, available, selected)),)

    def _open(
        self,
        step: Step,
        costs: tuple[CostLeg, ...],
        openings: tuple[OpeningLot, ...],
        *,
        adoption: bool,
    ) -> CostEffects:
        """Initialize balances; adopted positions may lack basis evidence."""
        staged = self.inventory.staged(cost.location for cost in costs)
        effects = []
        for cost in costs:
            entry = Entry(step, cost)
            lots = tuple(o for o in openings if o.posting_key == cost.leg.key)
            if adoption and not lots:
                issues = (
                    (entry.issue(FindingCode.OPENING_BASIS_UNKNOWN, blocking=False),)
                    if cost.leg.amount.rational().numerator
                    else ()
                )
                unknown = CostResult(
                    (), (), (), frozenset({cost.posting}), issues=issues
                )
                effects.append((cost, unknown))
                continue
            effect = self._contribution(entry, open_lots(entry, lots), staged)
            staged.commit(cost.location, effect)
            effects.append((cost, effect))
        return tuple(effects)

    def _contribution(
        self, entry: Entry, acquired: CostResult, balances: Inventory
    ) -> CostResult:
        """Pooled positions move new roots straight into their pool."""
        cost = entry.cost
        if cost.pool is None:
            return acquired
        return contribute(
            entry,
            self.index.pool_declarations[cost.pool.declaration],
            acquired,
            balances.pools.get(cost.location),
        )
