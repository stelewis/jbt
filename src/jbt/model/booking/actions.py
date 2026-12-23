"""Determine corporate-action deltas against the state before an ordered step."""

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.actions import ActionKind, SymbolEffect
from jbt.domain.identity import action_id, child_id
from jbt.domain.ids import RecordKind, SemanticKey
from jbt.domain.inventory import (
    ZERO,
    MeasurementKind,
    Money,
    OperationKind,
    PositionKind,
    PostingRole,
    WeightKind,
)
from jbt.domain.quantity import LegKind, equal, negate, total
from jbt.model.booking.action_outputs import (
    assign_outputs,
    output_holdings,
    plan_slices,
    released_principal,
)
from jbt.model.booking.action_terms import (
    RESTATEMENTS,
    ActionError,
    action_terms,
    eligible_slices,
    positive,
    require,
)
from jbt.model.booking.records import (
    Application,
    ApplicationRole,
    Change,
    Disposal,
    TargetKind,
    Weight,
    opposite_holding,
    receive_holding,
)
from jbt.model.events import Leg
from jbt.model.findings import FindingCode

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.domain.actions import CashEffect, CorporateAction, Effect
    from jbt.domain.ids import RecordId
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking.action_outputs import Output, Plan
    from jbt.model.booking.action_terms import ActionPosition, PriorBalances
    from jbt.model.booking.policy import ActionScope, BookingPolicy
    from jbt.model.booking.records import Holding
    from jbt.model.booking.steps import Step
    from jbt.model.events import Event


@dataclass(frozen=True, slots=True)
class ActionResult:
    """One validated, atomic action replay delta."""

    event: Event
    weights: tuple[Weight, ...]
    changes: tuple[Change, ...]
    updates: tuple[tuple[SemanticKey, Holding], ...]
    disposals: tuple[Disposal, ...]
    applications: tuple[Application, ...]


@dataclass(frozen=True, slots=True)
class _Origin:
    """The allocation and booking policy of one consumed lot."""

    allocation: RecordId
    booking: BookingPolicy


class _Replay:
    """Accumulate one action's postings, changes, and weights."""

    def __init__(self, step: Step, event: Event) -> None:
        self.step = step
        self.event = event
        self.action = action_id(event.identity)
        self.legs: dict[SemanticKey, Leg] = {}
        self.deltas: dict[SemanticKey, list[ExactDecimal]] = defaultdict(list)
        self.weights: dict[
            tuple[RecordId, WeightKind, SemanticKey], list[ExactDecimal]
        ] = defaultdict(list)
        self.changes: list[Change] = []
        self.updates: dict[tuple[SemanticKey, RecordId], Holding] = {}
        self.disposals: list[Disposal] = []
        self.applications: set[Application] = set()
        self.basis: dict[SemanticKey, list[ExactDecimal]] = defaultdict(list)
        self.categories: set[tuple[SemanticKey | None, RecordId]] = set()
        self.observed: dict[SemanticKey, Leg] = {}
        for leg in event.legs:
            require(
                leg.position is not None
                and leg.position not in self.observed
                and leg.kind == LegKind.POSITION
                and leg.source_leg is None
                and not leg.components
                and leg.transfer is None,
                FindingCode.ACTION_UNITS,
            )
            if leg.position is not None:
                self.observed[leg.position] = leg

    def posting(
        self, position: ActionPosition, amount: ExactDecimal, role: PostingRole
    ) -> RecordId:
        key = position.location.key
        leg = self.legs.get(key)
        if leg is None:
            leg = self.observed.get(key) or Leg(
                SemanticKey(f"action:{key.value}"),
                LegKind.POSITION,
                position.location.commodity,
                ZERO,
                position.location.account,
                key,
                policy=position.policy.declaration,
                role=role,
            )
            self.legs[key] = leg
        require(
            leg.role == role and leg.commodity == position.location.commodity,
            FindingCode.ACTION_UNITS,
        )
        self.deltas[key].append(amount)
        return self.event.leg_id(leg)

    def apply(
        self, effect: Effect, target: RecordId, kind: TargetKind, role: ApplicationRole
    ) -> None:
        self.applications.add(
            Application(
                child_id(self.action, RecordKind.EFFECT, effect.key),
                target,
                kind,
                self.step.identity,
                role,
            )
        )

    def change(
        self,
        origin: _Origin,
        position: ActionPosition,
        holding: Holding,
        key: SemanticKey,
    ) -> Change:
        posting = self.posting(position, holding.units, PostingRole.PRINCIPAL)
        change = Change(
            child_id(origin.allocation, RecordKind.CHANGE, key),
            origin.allocation,
            self.step.identity,
            OperationKind.ACTION,
            origin.booking.declaration,
            posting,
            position.location.key,
            holding.asset,
            holding.units,
            holding.components,
            holding.fees,
            action=self.action,
        )
        self.changes.append(change)
        for kind, amount in (
            (WeightKind.PRINCIPAL, holding.components.principal),
            (WeightKind.CAPITALIZED_FEE, holding.components.capitalized_fee),
        ):
            if amount is not None:
                self.weights[posting, kind, holding.asset.currency].append(amount)
        return change

    def transform(
        self,
        action: CorporateAction,
        plan: Plan,
        outputs: tuple[Output, ...],
        cash: CashEffect | None,
    ) -> None:
        """Replace one lot with its outputs and realize released principal."""
        holding, booking = plan.item.holding, plan.item.position.booking
        if holding is None or booking is None:
            raise ActionError(FindingCode.ACTION_BASIS)
        self.categories.add((booking.result_category, booking.declaration))
        require(
            cash is None or cash.commodity == holding.asset.currency,
            FindingCode.ACTION_BASIS,
        )
        position = plan.item.position.location.key
        origin = _Origin(
            child_id(
                self.step.identity,
                RecordKind.ALLOCATION,
                SemanticKey(f"{position.value}:{holding.asset.identity.value}"),
            ),
            booking,
        )
        source = self.change(
            origin, plan.item.position, opposite_holding(holding), SemanticKey("source")
        )
        self.updates[position, holding.asset.identity] = replace(holding, units=ZERO)
        retained = output_holdings(
            self.event,
            plan,
            outputs,
            releases_basis=action.kind == ActionKind.RETURN_OF_CAPITAL
            or (action.kind == ActionKind.MERGER and positive(plan.cash)),
        )
        for output, target in zip(outputs, retained, strict=True):
            self._deliver(origin, holding, output, target)
        if cash is not None and positive(plan.cash):
            self._consideration(action, cash, plan, source, retained)

    def _deliver(
        self, origin: _Origin, holding: Holding, output: Output, target: Holding | None
    ) -> None:
        if output.effect is not None:
            self.apply(
                output.effect,
                origin.allocation,
                TargetKind.ALLOCATION,
                ApplicationRole.INVENTORY,
            )
        if target is None:
            return
        if target.asset.identity != holding.asset.identity:
            target = replace(
                target, asset=replace(target.asset, step=self.step.identity)
            )
        change = self.change(
            origin,
            output.position,
            target,
            SemanticKey(
                f"output:{output.effect.key.value}" if output.effect else "retained"
            ),
        )
        address = output.position.location.key, change.asset.identity
        current = self.updates.get(address)
        self.updates[address] = receive_holding(
            current if current is not None and positive(current.units) else None, target
        )
        if (basis := output.basis) is not None:
            require(
                basis.commodity == target.asset.currency
                and output.principal is not None,
                FindingCode.ACTION_BASIS,
            )
            if output.principal is not None:
                self.basis[basis.key].append(output.principal)
            self.apply(
                basis, change.identity, TargetKind.CHANGE, ApplicationRole.INVENTORY
            )

    def _consideration(
        self,
        action: CorporateAction,
        cash: CashEffect,
        plan: Plan,
        source: Change,
        retained: tuple[Holding | None, ...],
    ) -> None:
        """Dispose of the principal the stated cash released."""
        holding, booking = plan.item.holding, plan.item.position.booking
        if holding is None or booking is None:
            raise ActionError(FindingCode.ACTION_BASIS)
        require(
            all(
                item is None or item.components.principal is not None
                for item in retained
            ),
            FindingCode.ACTION_BASIS,
        )
        released = released_principal(holding, retained)
        if action.kind == ActionKind.RETURN_OF_CAPITAL and equal(plan.cash, released):
            return
        require(
            holding.components.capitalized_fee is not None
            and all(
                item is None or item.components.capitalized_fee is not None
                for item in retained
            ),
            FindingCode.ACTION_BASIS,
        )
        disposal = Disposal(
            child_id(
                source.allocation, RecordKind.DISPOSAL, SemanticKey("consideration")
            ),
            source,
            Money(plan.cash, cash.commodity),
            ZERO,
            booking.fees,
        )
        self.disposals.append(disposal)
        self.apply(
            cash, disposal.identity, TargetKind.DISPOSAL, ApplicationRole.CONSIDERATION
        )

    def convert_quantity(
        self,
        action: CorporateAction,
        plan: Plan,
        outputs: tuple[Output, ...],
        cash: CashEffect | None,
    ) -> None:
        """Restate a quantity-only balance, which carries no lot basis."""
        item = plan.item
        require(
            cash is None
            and action.kind in RESTATEMENTS
            and (
                action.kind == ActionKind.REDENOMINATION
                or item.position.policy.kind == PositionKind.PROPERTY
            ),
            FindingCode.ACTION_TERMS,
        )
        (output,) = outputs
        source = self.posting(item.position, negate(item.units), PostingRole.PRINCIPAL)
        target = self.posting(output.position, output.units, PostingRole.PRINCIPAL)
        if action.kind == ActionKind.REDENOMINATION:
            for posting, amount in ((source, negate(item.units)), (target, item.units)):
                self.weights[posting, WeightKind.PRINCIPAL, action.commodity].append(
                    amount
                )
        if output.effect is not None:
            self.apply(
                output.effect, target, TargetKind.POSTING, ApplicationRole.INVENTORY
            )

    def pay(
        self,
        cash: CashEffect,
        payment: ExactDecimal,
        positions: Mapping[SemanticKey, ActionPosition],
    ) -> None:
        """Recognize total consideration in its quantity settlement position."""
        position = positions.get(cash.position)
        if (
            position is None
            or position.location.commodity != cash.commodity
            or position.policy.measurement != MeasurementKind.QUANTITY
        ):
            raise ActionError(FindingCode.ACTION_SETTLEMENT)
        posting = self.posting(position, payment, PostingRole.CASH)
        self.weights[posting, WeightKind.CONSIDERATION, cash.commodity].append(payment)
        self.apply(cash, posting, TargetKind.POSTING, ApplicationRole.CONSIDERATION)

    def _legs(self) -> list[Leg]:
        require(self.observed.keys() <= self.legs.keys(), FindingCode.ACTION_UNITS)
        legs = []
        for position, leg in self.legs.items():
            amount = total(self.deltas[position])
            if position in self.observed:
                require(equal(leg.amount, amount), FindingCode.ACTION_UNITS)
                legs.append(leg)
            else:
                legs.append(replace(leg, amount=amount))
        return legs

    def finish(self) -> ActionResult:
        """Balance weights, booking any realized residual as a book result."""
        legs = self._legs()
        weights = [
            Weight(
                posting,
                SemanticKey(f"{kind.value}:{currency.value}"),
                kind,
                total(amounts),
                currency,
            )
            for (posting, kind, currency), amounts in self.weights.items()
            if not equal(total(amounts), ZERO)
        ]
        by_currency: dict[SemanticKey, list[ExactDecimal]] = defaultdict(list)
        for weight in weights:
            by_currency[weight.commodity].append(weight.amount)
        categories = {key for key, _ in self.categories}
        for commodity, amounts in by_currency.items():
            result = negate(total(amounts))
            if equal(result, ZERO):
                continue
            require(
                bool(self.disposals)
                and len(categories) == 1
                and None not in categories,
                FindingCode.ACTION_RESIDUAL,
            )
            category, policy = min(self.categories, key=lambda pair: pair[1].value)
            leg = Leg(
                SemanticKey(f"book-result:{commodity.value}"),
                LegKind.BOUNDARY,
                commodity,
                result,
                category=category,
                policy=policy,
                role=PostingRole.BOOK_RESULT,
            )
            legs.append(leg)
            weights.append(
                Weight(
                    self.event.leg_id(leg),
                    SemanticKey("book_result"),
                    WeightKind.BOOK_RESULT,
                    result,
                    commodity,
                )
            )
        return ActionResult(
            replace(self.event, legs=tuple(legs)),
            tuple(weights),
            tuple(self.changes),
            tuple(
                (position, holding) for (position, _), holding in self.updates.items()
            ),
            tuple(self.disposals),
            tuple(
                sorted(
                    self.applications,
                    key=lambda row: (row.effect.value, row.target.value),
                )
            ),
        )


def apply_action(
    step: Step,
    event: Event,
    positions: Mapping[SemanticKey, ActionPosition],
    scope: ActionScope | None,
    prior: PriorBalances,
) -> ActionResult:
    """Validate all per-origin and aggregate effects before committing any."""
    action = event.action
    if action is None:
        raise ActionError(FindingCode.ACTION_TERMS)
    replay = _Replay(step, event)
    if action.kind == ActionKind.SYMBOL_CHANGE:
        require(
            action.effects
            and all(isinstance(effect, SymbolEffect) for effect in action.effects)
            and not event.legs
            and action.settlement is None,
            FindingCode.ACTION_TERMS,
        )
        return replay.finish()
    terms = action_terms(action)
    eligible = eligible_slices(action, positions, scope, prior)
    plans = plan_slices(terms, eligible)
    fractional = any(term.increment is not None for term in terms.units)
    for plan in plans:
        require(
            not fractional or positive(plan.fraction) == positive(plan.cash),
            FindingCode.ACTION_RESIDUAL,
        )
        outputs = assign_outputs(plan, terms, positions, single=len(eligible) == 1)
        if plan.item.holding is not None:
            replay.transform(action, plan, outputs, terms.cash)
        else:
            replay.convert_quantity(action, plan, outputs, terms.cash)
    for effect in terms.basis.values():
        require(
            effect.total is None
            or equal(total(replay.basis[effect.key]), effect.total),
            FindingCode.ACTION_BASIS,
        )
    if terms.cash is not None:
        payment = total(plan.cash for plan in plans)
        if positive(payment):
            replay.pay(terms.cash, payment, positions)
    return replay.finish()
