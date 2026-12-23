"""Stated corporate-action terms and the balances they act on."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.domain.actions import (
    ActionKind,
    BasisEffect,
    CashEffect,
    SymbolEffect,
    UnitsEffect,
)
from jbt.domain.inventory import ZERO, InventoryMethod, MeasurementKind, PositionKind
from jbt.domain.numbers import RoundingMode, RoundingPolicy
from jbt.domain.quantity import equal, total
from jbt.model.booking.policy import supports_individual
from jbt.model.findings import FindingCode
from jbt.model.policy import PositionPurpose

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date

    from jbt.domain.actions import CorporateAction
    from jbt.domain.ids import RecordId, SemanticKey
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking.policy import (
        ActionScope,
        BookingPolicy,
        PolicyIndex,
        PositionPolicy,
    )
    from jbt.model.booking.records import Holding, Holdings
    from jbt.model.booking.steps import BalanceKey
    from jbt.model.events import Event
    from jbt.model.policy import Position

# Kinds whose outputs restate the same holding, so basis follows implicitly.
RESTATEMENTS = frozenset(
    {ActionKind.SPLIT, ActionKind.REVERSE_SPLIT, ActionKind.REDENOMINATION}
)


class ActionError(ValueError):
    """Block an action without mutating any pre-action state."""

    def __init__(self, code: FindingCode) -> None:
        """Retain the failing action invariant for review."""
        self.code = code
        super().__init__(code.value)


def require(condition: object, code: FindingCode) -> None:
    """Fail an action invariant."""
    if not condition:
        raise ActionError(code)


def positive(value: ExactDecimal) -> bool:
    """Read the sign of an exact amount."""
    return value.rational().numerator > 0


def product(left: ExactDecimal, right: ExactDecimal) -> ExactDecimal:
    """Multiply without rounding."""
    return left.rational().multiply(right.rational()).exact_decimal()


@dataclass(frozen=True, slots=True)
class Terms:
    """One action's validated unit, basis, and cash effects."""

    units: tuple[UnitsEffect, ...]
    basis: dict[SemanticKey | None, BasisEffect]
    cash: CashEffect | None


def _valid_shape(action: CorporateAction, terms: Terms) -> bool:
    units, basis, cash = terms.units, terms.basis, terms.cash
    kind = action.kind
    if kind == ActionKind.RETURN_OF_CAPITAL:
        return not units and cash is not None and set(basis) <= {None}
    if kind in RESTATEMENTS:
        if len(units) != 1 or basis:
            return False
        (term,) = units
        if kind == ActionKind.REDENOMINATION:
            return (
                term.commodity != action.commodity
                and cash is None
                and term.increment is None
            )
        return term.commodity == action.commodity and (cash is not None) == (
            term.increment is not None
        )
    if kind in {ActionKind.SPINOFF, ActionKind.STOCK_DIVIDEND}:
        shaped = (
            len(units) > 1
            and cash is None
            and any(term.commodity == action.commodity for term in units)
        )
    else:
        shaped = (
            kind == ActionKind.MERGER
            and bool(units)
            and all(term.commodity != action.commodity for term in units)
        )
    return (
        shaped
        and set(basis) == {term.key for term in units}
        and all(term.increment is None for term in units)
    )


def action_terms(action: CorporateAction) -> Terms:
    """Group effects and require the shape this action family supports."""
    units = tuple(e for e in action.effects if isinstance(e, UnitsEffect))
    cash = tuple(e for e in action.effects if isinstance(e, CashEffect))
    basis = {e.output: e for e in action.effects if isinstance(e, BasisEffect)}
    require(
        len(cash) <= 1 and len(basis) + len(units) + len(cash) == len(action.effects),
        FindingCode.ACTION_TERMS,
    )
    require(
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
    terms = Terms(units, basis, cash[0] if cash else None)
    require(
        _valid_shape(action, terms) and (action.settlement is None or cash),
        FindingCode.ACTION_TERMS,
    )
    return terms


def delivered_units(
    prior: ExactDecimal, effect: UnitsEffect
) -> tuple[ExactDecimal, ExactDecimal]:
    """Apply a ratio, separating whole increments from the fraction."""
    require(
        positive(effect.numerator) and positive(effect.denominator),
        FindingCode.ACTION_TERMS,
    )
    entitlement = (
        prior.rational()
        .multiply(effect.numerator.rational())
        .divide(effect.denominator.rational())
    )
    if effect.increment is None:
        return entitlement.exact_decimal(), ZERO
    require(positive(effect.increment), FindingCode.ACTION_TERMS)
    multiples = entitlement.divide(effect.increment.rational()).round(
        RoundingPolicy(0, RoundingMode.TOWARD_ZERO)
    )
    units = product(multiples, effect.increment)
    return units, entitlement.subtract(units.rational()).exact_decimal()


def cash_amounts(
    effect: CashEffect, units: tuple[ExactDecimal, ...]
) -> tuple[ExactDecimal, ...]:
    """Allocate stated cash to each origin without inventing a split."""
    if effect.per_unit is not None:
        amounts = tuple(product(effect.per_unit, value) for value in units)
        require(
            effect.total is None or equal(total(amounts), effect.total),
            FindingCode.ACTION_SETTLEMENT,
        )
    elif effect.total is not None and len(units) == 1:
        amounts = (effect.total,)
    elif effect.total is not None and equal(effect.total, ZERO):
        amounts = (ZERO,) * len(units)
    else:
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    require(
        all(amount.rational().numerator >= 0 for amount in amounts),
        FindingCode.ACTION_SETTLEMENT,
    )
    return amounts


def assigned_basis(
    effect: BasisEffect, principal: ExactDecimal, units: ExactDecimal, *, single: bool
) -> ExactDecimal:
    """Require every stated basis form to agree on one amount."""
    amounts = [
        product(rate, value)
        for rate, value in ((effect.per_unit, units), (effect.fraction, principal))
        if rate is not None
    ]
    if single and effect.total is not None:
        amounts.append(effect.total)
    require(
        amounts and all(equal(amount, amounts[0]) for amount in amounts),
        FindingCode.ACTION_BASIS,
    )
    require(amounts[0].rational().numerator >= 0, FindingCode.ACTION_BASIS)
    return amounts[0]


@dataclass(frozen=True, slots=True)
class ActionPosition:
    """The location and measurement selected at the action's effective date."""

    location: Position
    policy: PositionPolicy
    booking: BookingPolicy | None


@dataclass(frozen=True, slots=True)
class PriorBalances:
    """Holdings and quantities as they stand before the action step."""

    holdings: Mapping[BalanceKey, Holdings]
    quantities: Mapping[SemanticKey, ExactDecimal]


@dataclass(frozen=True, slots=True)
class Slice:
    """One eligible lot or quantity balance."""

    position: ActionPosition
    units: ExactDecimal
    holding: Holding | None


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
    require(len(references) == 1, FindingCode.ACTION_SCOPE)
    (reference,) = references
    scope = scopes.get(reference) if reference is not None else None
    if reference is not None and (
        scope is None
        or scope.commodity != action.commodity
        or not scope.validity.applies(step_date)
        or scope.pools
    ):
        raise ActionError(FindingCode.ACTION_SCOPE)
    return scope


def _custody_position(
    index: PolicyIndex, location: Position, event: Event
) -> ActionPosition:
    """Require one supported policy for an affected holding."""
    policy = index.position_policy(location.key, event.when)
    if policy is None:
        raise ActionError(FindingCode.BOOKING_POLICY)
    booking = index.bookings.get(policy.booking) if policy.booking else None
    if policy.measurement == MeasurementKind.COST and (
        policy.inventory != InventoryMethod.INDIVIDUAL
        or not supports_individual(policy, booking, event.when, ())
    ):
        raise ActionError(FindingCode.BOOKING_POLICY)
    return ActionPosition(location, policy, booking)


def _cash_position(
    index: PolicyIndex, effect: CashEffect, event: Event
) -> ActionPosition:
    candidates = [
        location
        for location in index.locations.get(effect.commodity, ())
        if location.key == effect.position and location.validity.applies(event.when)
    ]
    policy = index.position_policy(effect.position, event.when)
    if len(candidates) != 1 or policy is None:
        raise ActionError(FindingCode.ACTION_SETTLEMENT)
    return ActionPosition(candidates[0], policy, None)


def action_footprint(
    index: PolicyIndex, event: Event, scope: ActionScope | None
) -> dict[SemanticKey, ActionPosition]:
    """Resolve affected custody and settlement positions on the action date."""
    action = event.action
    if action is None or action.kind == ActionKind.SYMBOL_CHANGE:
        return {}
    commodities = {action.commodity} | {
        effect.commodity for effect in action.effects if isinstance(effect, UnitsEffect)
    }
    accounts = {
        location.account
        for location in index.locations.get(action.commodity, ())
        if location.validity.applies(event.when)
        and (scope is None or scope.includes(location))
    }
    result: dict[SemanticKey, ActionPosition] = {}
    for commodity in commodities:
        for location in index.locations.get(commodity, ()):
            if (
                not location.validity.applies(event.when)
                or location.account not in accounts
                or (
                    commodity == action.commodity
                    and scope is not None
                    and not scope.includes(location)
                )
            ):
                continue
            if location.key in result:
                raise ActionError(FindingCode.BOOKING_POLICY)
            result[location.key] = _custody_position(index, location, event)
    for effect in action.effects:
        if isinstance(effect, CashEffect) and effect.position not in result:
            result[effect.position] = _cash_position(index, effect, event)
    return result


def eligible_slices(
    action: CorporateAction,
    positions: Mapping[SemanticKey, ActionPosition],
    scope: ActionScope | None,
    prior: PriorBalances,
) -> tuple[Slice, ...]:
    """Select the pre-step balances the action transforms."""
    slices = []
    for key, position in sorted(positions.items(), key=lambda item: item[0].value):
        location, policy = position.location, position.policy
        if location.commodity != action.commodity or (
            scope is not None and not scope.includes(location)
        ):
            continue
        if location.purpose == PositionPurpose.IN_TRANSIT:
            require(
                not any(
                    balance[0] == key and value
                    for balance, value in prior.holdings.items()
                ),
                FindingCode.ACTION_SCOPE,
            )
            continue
        if policy.measurement == MeasurementKind.COST:
            for identity, holding in sorted(
                prior.holdings.get((key, None), {}).items(),
                key=lambda item: item[0].value,
            ):
                if scope is None or not scope.lots or identity in scope.lots:
                    slices.append(Slice(position, holding.units, holding))
        elif (
            not (scope and scope.lots)
            and (units := prior.quantities.get(key)) is not None
            and units.rational().numerator
        ):
            require(
                positive(units)
                or (
                    action.kind == ActionKind.REDENOMINATION
                    and policy.kind == PositionKind.CLAIM
                ),
                FindingCode.ACTION_UNITS,
            )
            slices.append(Slice(position, units, None))
    if scope is not None:
        require(
            scope.accounts <= {item.position.location.account for item in slices}
            and scope.positions <= {item.position.location.key for item in slices}
            and scope.lots
            <= {item.holding.asset.identity for item in slices if item.holding},
            FindingCode.ACTION_SCOPE,
        )
    return tuple(slices)


def destination(
    source: Slice, effect: UnitsEffect, positions: Mapping[SemanticKey, ActionPosition]
) -> ActionPosition:
    """Deliver into the same account and measurement as the source."""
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
