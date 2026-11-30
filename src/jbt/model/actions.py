"""Determine corporate-action deltas against the state before an ordered step."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.domain.actions import (
    ActionKind,
    BasisEffect,
    CashEffect,
    SymbolEffect,
    UnitsEffect,
)
from jbt.domain.identity import action_id, child_id, successor_lot_id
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
from jbt.domain.numbers import RoundingMode, RoundingPolicy
from jbt.domain.quantity import LegKind, equal, negate, total
from jbt.model.inventory import (
    Change,
    Disposal,
    Holding,
    Weight,
    opposite_holding,
    receive_holding,
    slice_holding,
)
from jbt.model.quantity import FindingCode, Leg, PositionPurpose

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date

    from jbt.domain.actions import CorporateAction, Effect
    from jbt.domain.ids import RecordId
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking import PositionPolicy
    from jbt.model.custody import Holdings
    from jbt.model.inventory import BookingPolicy, Lot
    from jbt.model.ordering import BalanceKey, Step
    from jbt.model.quantity import Event, Position, Validity


class ActionError(ValueError):
    """Block an action without mutating any pre-action state."""

    def __init__(self, code: FindingCode) -> None:
        """Retain the failing action invariant for review."""
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True, slots=True)
class ActionScope:
    """Intersection of nonempty selectors, evaluated against existing holdings."""

    revision: RecordId
    commodity: SemanticKey
    validity: Validity
    accounts: frozenset[SemanticKey]
    positions: frozenset[SemanticKey]
    lots: frozenset[RecordId]
    pools: frozenset[SemanticKey]

    def includes(self, location: Position) -> bool:
        """Check static selectors without consulting pre-step holdings."""
        return (not self.accounts or location.account in self.accounts) and (
            not self.positions or location.key in self.positions
        )


@dataclass(frozen=True, slots=True)
class ActionPosition:
    """The location and measurement selected at the action's effective date."""

    location: Position
    policy: PositionPolicy
    booking: BookingPolicy | None


class TargetKind(StrEnum):
    """Address space for one applied term."""

    ALLOCATION = "inventory_allocation"
    CHANGE = "inventory_change"
    DISPOSAL = "disposal"
    POSTING = "posting"


class ApplicationRole(StrEnum):
    """Distinguish recognition and settlement of the same cash term."""

    INVENTORY = "inventory"
    CONSIDERATION = "consideration"
    SETTLEMENT = "settlement"


@dataclass(frozen=True, slots=True)
class Application:
    """Exactly what a term determined, at the step that applied it."""

    effect: RecordId
    target: RecordId
    kind: TargetKind
    step: RecordId
    role: ApplicationRole
    declaration: RecordId | None = None


@dataclass(frozen=True, slots=True)
class ActionResult:
    """One validated, atomic action replay delta."""

    event: Event
    weights: tuple[Weight, ...]
    changes: tuple[Change[Lot], ...]
    updates: tuple[tuple[SemanticKey, Holding], ...]
    disposals: tuple[Disposal, ...]
    applications: tuple[Application, ...]


@dataclass(frozen=True, slots=True)
class _Slice:
    position: ActionPosition
    units: ExactDecimal
    holding: Holding | None


@dataclass(frozen=True, slots=True)
class _Output:
    effect: UnitsEffect | None
    position: ActionPosition
    units: ExactDecimal
    principal: ExactDecimal | None
    basis: BasisEffect | None


def _require(condition: object, code: FindingCode) -> None:
    if not condition:
        raise ActionError(code)


def _positive(value: ExactDecimal) -> bool:
    return value.rational().numerator > 0


def _product(left: ExactDecimal, right: ExactDecimal) -> ExactDecimal:
    return left.rational().multiply(right.rational()).exact_decimal()


def _difference(left: ExactDecimal, right: ExactDecimal) -> ExactDecimal:
    return left.rational().subtract(right.rational()).exact_decimal()


def _posting_key(position: SemanticKey) -> SemanticKey:
    return SemanticKey(f"action:{position.value}")


def action_scope(
    action: CorporateAction, step_date: date, scopes: Mapping[RecordId, ActionScope]
) -> ActionScope | None:
    """Resolve the single perimeter shared by the action's effects."""
    if action.kind == ActionKind.SYMBOL_CHANGE:
        return None
    # This operation transforms one perimeter atomically. Distinct perimeters
    # require distinct actions rather than applying overlapping ratios twice.
    references = {
        effect.scope
        for effect in action.effects
        if not isinstance(effect, SymbolEffect)
    }
    _require(len(references) == 1, FindingCode.ACTION_SCOPE)
    reference = next(iter(references))
    scope = scopes.get(reference) if reference is not None else None
    if reference is not None and (
        scope is None
        or scope.commodity != action.commodity
        or not scope.validity.applies(step_date)
        or scope.pools
    ):
        raise ActionError(FindingCode.ACTION_SCOPE)
    return scope


def _eligible(
    action: CorporateAction,
    positions: Mapping[SemanticKey, ActionPosition],
    scope: ActionScope | None,
    *,
    holdings: Mapping[BalanceKey, Holdings],
    quantities: Mapping[SemanticKey, ExactDecimal],
) -> tuple[_Slice, ...]:
    slices = []
    for key, position in sorted(positions.items(), key=lambda item: item[0].value):
        location, policy = position.location, position.policy
        if location.commodity != action.commodity or (
            scope is not None and not scope.includes(location)
        ):
            continue
        if location.purpose == PositionPurpose.IN_TRANSIT:
            _require(
                not any(
                    balance[0] == key and value for balance, value in holdings.items()
                ),
                FindingCode.ACTION_SCOPE,
            )
            continue
        if policy.measurement == MeasurementKind.COST:
            for identity, holding in sorted(
                holdings.get((key, None), {}).items(), key=lambda item: item[0].value
            ):
                if scope is None or not scope.lots or identity in scope.lots:
                    slices.append(_Slice(position, holding.units, holding))
        elif (
            not (scope and scope.lots)
            and (units := quantities.get(key, ZERO)).rational().numerator
        ):
            _require(
                _positive(units)
                or (
                    action.kind == ActionKind.REDENOMINATION
                    and policy.kind == PositionKind.CLAIM
                ),
                FindingCode.ACTION_UNITS,
            )
            slices.append(_Slice(position, units, None))
    if scope is not None:
        _require(
            scope.accounts <= {item.position.location.account for item in slices}
            and scope.positions <= {item.position.location.key for item in slices}
            and scope.lots
            <= {item.holding.asset.identity for item in slices if item.holding},
            FindingCode.ACTION_SCOPE,
        )
    return tuple(slices)


def _destination(
    source: _Slice, effect: UnitsEffect, positions: Mapping[SemanticKey, ActionPosition]
) -> ActionPosition:
    origin = source.position.location
    candidates = (
        [
            position
            for position in positions.values()
            if position.location.commodity == effect.commodity
            and position.location.account == origin.account
            and position.location.purpose != PositionPurpose.IN_TRANSIT
        ]
        if effect.commodity != origin.commodity
        else [source.position]
    )
    if (
        len(candidates) != 1
        or candidates[0].policy.measurement != source.position.policy.measurement
    ):
        raise ActionError(FindingCode.ACTION_SCOPE)
    return candidates[0]


def _units(item: _Slice, effect: UnitsEffect) -> tuple[ExactDecimal, ExactDecimal]:
    _require(
        _positive(effect.numerator) and _positive(effect.denominator),
        FindingCode.ACTION_TERMS,
    )
    entitlement = (
        item.units.rational()
        .multiply(effect.numerator.rational())
        .divide(effect.denominator.rational())
    )
    if effect.increment is None:
        return entitlement.exact_decimal(), ZERO
    _require(_positive(effect.increment), FindingCode.ACTION_TERMS)
    multiples = entitlement.divide(effect.increment.rational()).round(
        RoundingPolicy(0, RoundingMode.TOWARD_ZERO)
    )
    units = _product(multiples, effect.increment)
    return units, entitlement.subtract(units.rational()).exact_decimal()


def _amounts(
    effect: CashEffect, units: tuple[ExactDecimal, ...]
) -> tuple[ExactDecimal, ...]:
    if effect.per_unit is not None:
        amounts = tuple(_product(effect.per_unit, value) for value in units)
        _require(
            effect.total is None or equal(total(amounts), effect.total),
            FindingCode.ACTION_SETTLEMENT,
        )
    elif effect.total is not None and len(units) == 1:
        amounts = (effect.total,)
    elif effect.total is not None and equal(effect.total, ZERO):
        amounts = (ZERO,) * len(units)
    else:
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    _require(
        all(amount.rational().numerator >= 0 for amount in amounts),
        FindingCode.ACTION_SETTLEMENT,
    )
    return amounts


def _assigned_basis(
    effect: BasisEffect,
    principal: ExactDecimal,
    units: ExactDecimal,
    *,
    single: bool,
) -> ExactDecimal:
    amounts = [
        _product(rate, value)
        for rate, value in ((effect.per_unit, units), (effect.fraction, principal))
        if rate is not None
    ]
    if single and effect.total is not None:
        amounts.append(effect.total)
    _require(
        amounts and all(equal(amount, amounts[0]) for amount in amounts),
        FindingCode.ACTION_BASIS,
    )
    _require(amounts[0].rational().numerator >= 0, FindingCode.ACTION_BASIS)
    return amounts[0]


def _outputs(  # noqa: C901, PLR0913 - per-origin economic inputs
    item: _Slice,
    units: tuple[tuple[UnitsEffect, ExactDecimal, ExactDecimal], ...],
    basis: Mapping[SemanticKey | None, BasisEffect],
    positions: Mapping[SemanticKey, ActionPosition],
    cash: ExactDecimal,
    *,
    single: bool,
) -> tuple[_Output, ...]:
    holding = item.holding
    principal = holding.components.principal if holding else None
    if not units:
        if holding is None or principal is None:
            raise ActionError(FindingCode.ACTION_BASIS)
        remaining = _difference(principal, cash)
        if remaining.rational().numerator < 0:
            remaining = ZERO
        effect = basis.get(None)
        if effect is not None:
            _require(
                equal(
                    remaining,
                    _assigned_basis(effect, principal, item.units, single=single),
                ),
                FindingCode.ACTION_BASIS,
            )
        return (_Output(None, item.position, item.units, remaining, effect),)
    result = []
    for effect, delivered, fraction in units:
        assigned = basis.get(effect.key)
        output = _destination(item, effect, positions)
        if assigned is not None:
            if principal is None:
                raise ActionError(FindingCode.ACTION_BASIS)
            amount = _assigned_basis(assigned, principal, delivered, single=single)
        elif basis or len(units) != 1:
            raise ActionError(FindingCode.ACTION_BASIS)
        elif _positive(fraction) and holding is not None:
            booking = item.position.booking
            if booking is None:
                raise ActionError(FindingCode.ACTION_BASIS)
            amount = (
                _retained_split(
                    holding, delivered, fraction, booking
                ).components.principal
                if _positive(delivered)
                else ZERO
            )
        else:
            amount = principal
        result.append(_Output(effect, output, delivered, amount, assigned))
    return tuple(result)


def _terms(
    action: CorporateAction,
) -> tuple[
    tuple[UnitsEffect, ...], dict[SemanticKey | None, BasisEffect], CashEffect | None
]:
    units = tuple(
        effect for effect in action.effects if isinstance(effect, UnitsEffect)
    )
    cash = tuple(effect for effect in action.effects if isinstance(effect, CashEffect))
    basis = {
        effect.output: effect
        for effect in action.effects
        if isinstance(effect, BasisEffect)
    }
    _require(
        len(cash) <= 1 and len(basis) + len(units) + len(cash) == len(action.effects),
        FindingCode.ACTION_TERMS,
    )
    _require(
        all(
            (term.total is None or term.scope is not None)
            and (
                term.per_unit is not None
                or term.total is not None
                or (isinstance(term, BasisEffect) and term.fraction is not None)
            )
            for term in (*basis.values(), *cash)
        ),
        FindingCode.ACTION_TERMS,
    )
    kind = action.kind
    if kind == ActionKind.RETURN_OF_CAPITAL:
        valid = not units and bool(cash) and set(basis) <= {None}
    elif kind in {
        ActionKind.SPLIT,
        ActionKind.REVERSE_SPLIT,
        ActionKind.REDENOMINATION,
    }:
        valid = (
            len(units) == 1
            and not basis
            and (
                (
                    units[0].commodity != action.commodity
                    and not cash
                    and units[0].increment is None
                )
                if kind == ActionKind.REDENOMINATION
                else (
                    units[0].commodity == action.commodity
                    and bool(cash) == (units[0].increment is not None)
                )
            )
        )
    elif kind in {ActionKind.SPINOFF, ActionKind.STOCK_DIVIDEND}:
        valid = (
            len(units) > 1
            and not cash
            and any(term.commodity == action.commodity for term in units)
        )
    else:
        valid = (
            kind == ActionKind.MERGER
            and bool(units)
            and all(term.commodity != action.commodity for term in units)
        )
    if kind not in {
        ActionKind.RETURN_OF_CAPITAL,
        ActionKind.SPLIT,
        ActionKind.REVERSE_SPLIT,
        ActionKind.REDENOMINATION,
    }:
        valid = (
            valid
            and set(basis) == {term.key for term in units}
            and all(term.increment is None for term in units)
        )
    _require(valid and (action.settlement is None or cash), FindingCode.ACTION_TERMS)
    return units, basis, cash[0] if cash else None


def _retained_split(
    holding: Holding,
    delivered: ExactDecimal,
    fraction: ExactDecimal,
    booking: BookingPolicy,
) -> Holding:
    if not _positive(fraction):
        return holding
    _, retained = slice_holding(
        replace(holding, units=total((delivered, fraction))),
        fraction,
        booking.rounding,
    )
    return retained


def _retained(
    event: Event,
    item: _Slice,
    outputs: tuple[_Output, ...],
    fraction: ExactDecimal,
    *,
    releases_basis: bool,
) -> tuple[Holding | None, ...]:
    holding, booking = item.holding, item.position.booking
    if holding is None or booking is None:
        raise ActionError(FindingCode.ACTION_BASIS)
    principal = holding.components.principal
    branched = (
        len(outputs) > 1
        or outputs[0].position.location.commodity != holding.asset.commodity
    )
    values = tuple(output.principal for output in outputs)
    if principal is not None:
        residual = _difference(
            principal, total(value for value in values if value is not None)
        )
        _require(
            residual.rational().numerator >= 0
            and (releases_basis or _positive(fraction) or equal(residual, ZERO)),
            FindingCode.ACTION_RESIDUAL,
        )
    elif branched:
        raise ActionError(FindingCode.ACTION_BASIS)
    retained = []
    prior = ZERO
    for output in outputs:
        if not _positive(output.units):
            retained.append(None)
            continue
        if branched:
            effect, amount = output.effect, output.principal
            if effect is None or amount is None or principal is None:
                raise ActionError(FindingCode.ACTION_BASIS)
            if _positive(principal):
                consumed, _ = slice_holding(
                    replace(holding, units=principal),
                    amount,
                    booking.rounding,
                    prior_units=prior,
                )
                share = opposite_holding(consumed)
                prior = total((prior, amount))
            else:
                # With no principal, directed fee allocation needs separate evidence.
                _require(
                    not holding.fees
                    and holding.components.capitalized_fee is not None
                    and holding.components.expensed_fee is not None,
                    FindingCode.ACTION_BASIS,
                )
                share = holding
            lot = holding.asset
            share = replace(
                share,
                asset=replace(
                    lot,
                    identity=successor_lot_id(lot.identity, event.identity, effect.key),
                    origin=effect.key,
                    commodity=effect.commodity,
                    parent=lot.identity,
                    opening=None,
                    broker_lot=None,
                ),
            )
        else:
            share = _retained_split(holding, output.units, fraction, booking)
        retained.append(
            replace(
                share,
                units=output.units,
                components=replace(share.components, principal=output.principal),
            )
        )
    return tuple(retained)


class _Replay:
    def __init__(self, step: Step, event: Event) -> None:
        self.step = step
        self.event = event
        self.action = action_id(event.identity)
        self.legs: dict[SemanticKey, Leg] = {}
        self.deltas: dict[SemanticKey, list[ExactDecimal]] = defaultdict(list)
        self.weights: dict[
            tuple[RecordId, WeightKind, SemanticKey], list[ExactDecimal]
        ] = defaultdict(list)
        self.changes: list[Change[Lot]] = []
        self.updates: dict[tuple[SemanticKey, RecordId], Holding] = {}
        self.disposals: list[Disposal] = []
        self.applications: set[Application] = set()
        self.basis: dict[SemanticKey, list[ExactDecimal]] = defaultdict(list)
        self.categories: set[tuple[SemanticKey | None, RecordId]] = set()
        self.observed: dict[SemanticKey, Leg] = {}
        for leg in event.legs:
            _require(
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
                _posting_key(key),
                LegKind.POSITION,
                position.location.commodity,
                ZERO,
                position.location.account,
                key,
                None,
                None,
                position.policy.declaration,
                role=role,
            )
            self.legs[key] = leg
        _require(
            leg.role == role and leg.commodity == position.location.commodity,
            FindingCode.ACTION_UNITS,
        )
        self.deltas[key].append(amount)
        return child_id(self.event.identity, RecordKind.LEG, leg.key)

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

    def change(  # noqa: PLR0913 - explicit signed allocation leg
        self,
        allocation: RecordId,
        position: ActionPosition,
        holding: Holding,
        key: SemanticKey,
        policy: BookingPolicy,
        *,
        new_lot: bool = False,
    ) -> Change[Lot]:
        if new_lot:
            holding = replace(
                holding, asset=replace(holding.asset, step=self.step.identity)
            )
        posting = self.posting(position, holding.units, PostingRole.PRINCIPAL)
        change = Change(
            child_id(allocation, RecordKind.CHANGE, key),
            allocation,
            self.step.identity,
            OperationKind.ACTION,
            policy.declaration,
            posting,
            position.location.key,
            holding.asset,
            holding.units,
            holding.components,
            holding.fees,
            action=self.action,
        )
        self.changes.append(change)
        components = holding.components
        for kind, amount in (
            (WeightKind.PRINCIPAL, components.principal),
            (WeightKind.CAPITALIZED_FEE, components.capitalized_fee),
        ):
            if amount is not None:
                self.weights[posting, kind, holding.asset.currency].append(amount)
        return change

    def transform(  # noqa: PLR0913 - explicit predecessor, outputs and consideration
        self,
        action: CorporateAction,
        item: _Slice,
        outputs: tuple[_Output, ...],
        *,
        fraction: ExactDecimal,
        cash: CashEffect | None,
        amount: ExactDecimal,
    ) -> None:
        holding, booking = item.holding, item.position.booking
        if holding is None or booking is None:
            raise ActionError(FindingCode.ACTION_BASIS)
        self.categories.add((booking.result_category, booking.declaration))
        _require(
            cash is None or cash.commodity == holding.asset.currency,
            FindingCode.ACTION_BASIS,
        )
        position = item.position.location.key
        allocation = child_id(
            self.step.identity,
            RecordKind.ALLOCATION,
            SemanticKey(f"{position.value}:{holding.asset.identity.value}"),
        )
        source = self.change(
            allocation,
            item.position,
            opposite_holding(holding),
            SemanticKey("source"),
            booking,
        )
        self.updates[position, holding.asset.identity] = replace(holding, units=ZERO)
        retained = _retained(
            self.event,
            item,
            outputs,
            fraction,
            releases_basis=action.kind == ActionKind.RETURN_OF_CAPITAL
            or (action.kind == ActionKind.MERGER and _positive(amount)),
        )
        for output, target in zip(outputs, retained, strict=True):
            if output.effect is not None:
                self.apply(
                    output.effect,
                    allocation,
                    TargetKind.ALLOCATION,
                    ApplicationRole.INVENTORY,
                )
            if target is None:
                continue
            new_lot = target.asset.identity != holding.asset.identity
            change = self.change(
                allocation,
                output.position,
                target,
                SemanticKey(
                    f"output:{output.effect.key.value}" if output.effect else "retained"
                ),
                booking,
                new_lot=new_lot,
            )
            address = output.position.location.key, change.asset.identity
            current = self.updates.get(address)
            self.updates[address] = receive_holding(
                current if current is not None and _positive(current.units) else None,
                replace(target, asset=change.asset),
            )
            if output.basis is not None:
                basis = output.basis
                _require(
                    basis.commodity == target.asset.currency
                    and output.principal is not None,
                    FindingCode.ACTION_BASIS,
                )
                if output.principal is not None:
                    self.basis[basis.key].append(output.principal)
                self.apply(
                    basis, change.identity, TargetKind.CHANGE, ApplicationRole.INVENTORY
                )
        if cash is not None and _positive(amount):
            _require(
                all(
                    item is None or item.components.principal is not None
                    for item in retained
                ),
                FindingCode.ACTION_BASIS,
            )
            released = _released_principal(holding, retained)
            capital_return = action.kind == ActionKind.RETURN_OF_CAPITAL
            if not capital_return or not equal(amount, released):
                _require(
                    holding.components.capitalized_fee is not None
                    and all(
                        item is None or item.components.capitalized_fee is not None
                        for item in retained
                    ),
                    FindingCode.ACTION_BASIS,
                )
                disposal = Disposal(
                    child_id(
                        allocation, RecordKind.DISPOSAL, SemanticKey("consideration")
                    ),
                    source,
                    Money(amount, cash.commodity),
                    ZERO,
                    booking.fees,
                )
                self.disposals.append(disposal)
                self.apply(
                    cash,
                    disposal.identity,
                    TargetKind.DISPOSAL,
                    ApplicationRole.CONSIDERATION,
                )

    def finish(self, *, realized: bool) -> ActionResult:
        _require(self.observed.keys() <= self.legs.keys(), FindingCode.ACTION_UNITS)
        legs = []
        for position, leg in self.legs.items():
            amount = total(self.deltas[position])
            if position in self.observed:
                _require(equal(leg.amount, amount), FindingCode.ACTION_UNITS)
                legs.append(leg)
            else:
                legs.append(replace(leg, amount=amount))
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
            _require(
                realized and len(categories) == 1 and None not in categories,
                FindingCode.ACTION_RESIDUAL,
            )
            category, policy = min(self.categories, key=lambda pair: pair[1].value)
            key = SemanticKey(f"book-result:{commodity.value}")
            legs.append(
                Leg(
                    key,
                    LegKind.BOUNDARY,
                    commodity,
                    result,
                    None,
                    None,
                    category,
                    None,
                    policy,
                    role=PostingRole.BOOK_RESULT,
                )
            )
            weights.append(
                Weight(
                    child_id(self.event.identity, RecordKind.LEG, key),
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


def _released_principal(
    holding: Holding, retained: tuple[Holding | None, ...]
) -> ExactDecimal:
    principal = holding.components.principal
    if principal is None:
        raise ActionError(FindingCode.ACTION_BASIS)
    return _difference(
        principal,
        total(
            item.components.principal
            for item in retained
            if item is not None and item.components.principal is not None
        ),
    )


def apply_action(  # noqa: PLR0913 - action inputs and pre-step state are distinct
    step: Step,
    event: Event,
    positions: Mapping[SemanticKey, ActionPosition],
    scope: ActionScope | None,
    *,
    holdings: Mapping[BalanceKey, Holdings],
    quantities: Mapping[SemanticKey, ExactDecimal],
) -> ActionResult:
    """Validate all per-origin and aggregate effects before committing any."""
    action = event.action
    if action is None:
        raise ActionError(FindingCode.ACTION_TERMS)
    replay = _Replay(step, event)
    if action.kind == ActionKind.SYMBOL_CHANGE:
        _require(
            action.effects
            and all(isinstance(effect, SymbolEffect) for effect in action.effects)
            and not event.legs
            and action.settlement is None,
            FindingCode.ACTION_TERMS,
        )
        return replay.finish(realized=False)
    unit_terms, basis, cash = _terms(action)
    eligible = _eligible(
        action, positions, scope, holdings=holdings, quantities=quantities
    )
    plans = tuple(
        tuple((term, *_units(item, term)) for term in unit_terms) for item in eligible
    )
    fractions = tuple(total(fraction for _, _, fraction in plan) for plan in plans)
    fractional = any(term.increment is not None for term in unit_terms)
    cash_units = fractions if fractional else tuple(item.units for item in eligible)
    amounts = (
        _amounts(cash, cash_units) if cash is not None else (ZERO,) * len(eligible)
    )
    for item, plan, fraction, amount in zip(
        eligible, plans, fractions, amounts, strict=True
    ):
        _require(
            not fractional or _positive(fraction) == _positive(amount),
            FindingCode.ACTION_RESIDUAL,
        )
        outputs = _outputs(
            item, plan, basis, positions, amount, single=len(eligible) == 1
        )
        if item.holding is not None:
            replay.transform(
                action, item, outputs, fraction=fraction, cash=cash, amount=amount
            )
        else:
            _require(
                cash is None
                and action.kind
                in {
                    ActionKind.REDENOMINATION,
                    ActionKind.SPLIT,
                    ActionKind.REVERSE_SPLIT,
                }
                and (
                    action.kind == ActionKind.REDENOMINATION
                    or item.position.policy.kind == PositionKind.PROPERTY
                ),
                FindingCode.ACTION_TERMS,
            )
            (output,) = outputs
            source = replay.posting(
                item.position, negate(item.units), PostingRole.PRINCIPAL
            )
            target = replay.posting(
                output.position, output.units, PostingRole.PRINCIPAL
            )
            if action.kind == ActionKind.REDENOMINATION:
                replay.weights[source, WeightKind.PRINCIPAL, action.commodity].append(
                    negate(item.units)
                )
                replay.weights[target, WeightKind.PRINCIPAL, action.commodity].append(
                    item.units
                )
            if output.effect is not None:
                replay.apply(
                    output.effect, target, TargetKind.POSTING, ApplicationRole.INVENTORY
                )
    for effect in basis.values():
        _require(
            effect.total is None
            or equal(total(replay.basis[effect.key]), effect.total),
            FindingCode.ACTION_BASIS,
        )
    if cash is not None and _positive(payment := total(amounts)):
        position = positions.get(cash.position)
        if (
            position is None
            or position.location.commodity != cash.commodity
            or position.policy.measurement != MeasurementKind.QUANTITY
        ):
            raise ActionError(FindingCode.ACTION_SETTLEMENT)
        posting = replay.posting(position, payment, PostingRole.CASH)
        replay.weights[posting, WeightKind.CONSIDERATION, cash.commodity].append(
            payment
        )
        replay.apply(cash, posting, TargetKind.POSTING, ApplicationRole.CONSIDERATION)
    return replay.finish(realized=bool(replay.disposals))
