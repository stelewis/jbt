"""Allocate each eligible balance's units, basis, and cash to output lots."""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.domain.identity import successor_lot_id
from jbt.domain.inventory import ZERO
from jbt.domain.quantity import equal, exceeds, is_positive, negate, total
from jbt.model.booking.action_terms import (
    ActionError,
    assigned_basis,
    cash_amounts,
    delivered_units,
    destination,
    require,
)
from jbt.model.booking.records import opposite_holding, slice_holding
from jbt.model.findings import FindingCode

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from jbt.domain.actions import BasisEffect, UnitsEffect
    from jbt.domain.ids import SemanticKey
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.booking.action_terms import ActionPosition, Slice, Terms
    from jbt.model.booking.policy import BookingPolicy
    from jbt.model.booking.records import Holding
    from jbt.model.events import Event


@dataclass(frozen=True, slots=True)
class Output:
    """One delivered balance and its assigned principal."""

    effect: UnitsEffect | None
    position: ActionPosition
    units: ExactDecimal
    principal: ExactDecimal | None
    basis: BasisEffect | None


@dataclass(frozen=True, slots=True)
class Plan:
    """One eligible balance with its delivered units and stated cash."""

    item: Slice
    delivered: tuple[tuple[UnitsEffect, ExactDecimal, ExactDecimal], ...]
    cash: ExactDecimal

    @property
    def fraction(self) -> ExactDecimal:
        """Units the stated increments do not deliver."""
        return total(fraction for _, _, fraction in self.delivered)


def plan_slices(terms: Terms, eligible: tuple[Slice, ...]) -> tuple[Plan, ...]:
    """Ratios per balance, then cash by the units that earn it."""
    delivered = tuple(
        tuple((term, *delivered_units(item.units, term)) for term in terms.units)
        for item in eligible
    )
    fractions = tuple(total(fraction for _, _, fraction in d) for d in delivered)
    fractional = any(term.increment is not None for term in terms.units)
    amounts = (
        cash_amounts(
            terms.cash,
            fractions if fractional else tuple(item.units for item in eligible),
        )
        if terms.cash is not None
        else (ZERO,) * len(eligible)
    )
    return tuple(
        Plan(item, outputs, amount)
        for item, outputs, amount in zip(eligible, delivered, amounts, strict=True)
    )


def _retained_split(
    holding: Holding,
    delivered: ExactDecimal,
    fraction: ExactDecimal,
    booking: BookingPolicy,
) -> Holding:
    if not is_positive(fraction):
        return holding
    _, retained = slice_holding(
        replace(holding, units=total((delivered, fraction))), fraction, booking.rounding
    )
    return retained


def _returned_capital(plan: Plan, terms: Terms, *, single: bool) -> Output:
    """Keep the units; reduce their principal by the returned cash."""
    item = plan.item
    principal = item.holding.components.principal if item.holding else None
    if principal is None:
        raise ActionError(FindingCode.ACTION_BASIS)
    remaining = (
        ZERO if exceeds(plan.cash, principal) else total((principal, negate(plan.cash)))
    )
    effect = terms.basis.get(None)
    if effect is not None:
        require(
            equal(
                remaining, assigned_basis(effect, principal, item.units, single=single)
            ),
            FindingCode.ACTION_BASIS,
        )
    return Output(None, item.position, item.units, remaining, effect)


def assign_outputs(
    plan: Plan,
    terms: Terms,
    positions: Mapping[SemanticKey, ActionPosition],
    *,
    single: bool,
) -> tuple[Output, ...]:
    """Assign principal to each delivered output."""
    if not plan.delivered:
        return (_returned_capital(plan, terms, single=single),)
    item, holding = plan.item, plan.item.holding
    principal = holding.components.principal if holding else None
    result = []
    for effect, delivered, fraction in plan.delivered:
        assigned = terms.basis.get(effect.key)
        output = destination(item, effect, positions)
        if assigned is not None:
            if principal is None:
                raise ActionError(FindingCode.ACTION_BASIS)
            amount = assigned_basis(assigned, principal, delivered, single=single)
        elif terms.basis or len(plan.delivered) != 1:
            raise ActionError(FindingCode.ACTION_BASIS)
        elif is_positive(fraction) and holding is not None:
            if (booking := item.position.booking) is None:
                raise ActionError(FindingCode.ACTION_BASIS)
            amount = (
                _retained_split(
                    holding, delivered, fraction, booking
                ).components.principal
                if is_positive(delivered)
                else ZERO
            )
        else:
            amount = principal
        result.append(Output(effect, output, delivered, amount, assigned))
    return tuple(result)


def _successor(
    holding: Holding, effect: UnitsEffect, share: Holding, event: Event
) -> Holding:
    """Name a branch lot by its retained lineage and determining output."""
    lot = holding.asset
    return replace(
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


def _with_output(share: Holding, output: Output) -> Holding:
    return replace(
        share,
        units=output.units,
        components=replace(share.components, principal=output.principal),
    )


def _branch_shares(
    event: Event, holding: Holding, booking: BookingPolicy, outputs: tuple[Output, ...]
) -> tuple[Holding | None, ...]:
    """Split fee lineage across successors in proportion to principal."""
    principal = holding.components.principal
    retained = []
    prior = ZERO
    for output in outputs:
        if not is_positive(output.units):
            retained.append(None)
            continue
        amount = output.principal
        if output.effect is None or amount is None or principal is None:
            raise ActionError(FindingCode.ACTION_BASIS)
        if is_positive(principal):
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
            require(
                not holding.fees
                and holding.components.capitalized_fee is not None
                and holding.components.expensed_fee is not None,
                FindingCode.ACTION_BASIS,
            )
            share = holding
        retained.append(
            _with_output(_successor(holding, output.effect, share, event), output)
        )
    return tuple(retained)


def output_holdings(
    event: Event, plan: Plan, outputs: tuple[Output, ...], *, releases_basis: bool
) -> tuple[Holding | None, ...]:
    """Build each output lot while conserving principal."""
    holding, booking = plan.item.holding, plan.item.position.booking
    if holding is None or booking is None:
        raise ActionError(FindingCode.ACTION_BASIS)
    principal = holding.components.principal
    branched = (
        len(outputs) > 1
        or outputs[0].position.location.commodity != holding.asset.commodity
    )
    if principal is not None:
        kept = total(o.principal for o in outputs if o.principal is not None)
        require(
            not exceeds(kept, principal)
            and (
                releases_basis or is_positive(plan.fraction) or equal(principal, kept)
            ),
            FindingCode.ACTION_RESIDUAL,
        )
    elif branched:
        raise ActionError(FindingCode.ACTION_BASIS)
    if branched:
        return _branch_shares(event, holding, booking, outputs)
    return tuple(
        _with_output(
            _retained_split(holding, output.units, plan.fraction, booking), output
        )
        if is_positive(output.units)
        else None
        for output in outputs
    )


def released_amount(
    original: ExactDecimal | None, retained: Iterable[ExactDecimal | None]
) -> ExactDecimal:
    """Release only the known portion not carried into successor lots."""
    if original is None:
        raise ActionError(FindingCode.ACTION_BASIS)
    released = original.rational()
    for amount in retained:
        if amount is None:
            raise ActionError(FindingCode.ACTION_BASIS)
        released = released.subtract(amount.rational())
    return released.exact_decimal()
