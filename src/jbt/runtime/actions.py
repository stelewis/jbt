"""Corporate-action terms from stated effects, without interpreting holdings."""

from typing import TYPE_CHECKING

from jbt.contracts.primitives import present, require
from jbt.contracts.values import text
from jbt.domain.actions import (
    BasisEffect,
    CashEffect,
    SymbolEffect,
    UnitsEffect,
)
from jbt.domain.ids import RecordId, RecordKind, SemanticKey

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.actions import CorporateAction, Effect
    from jbt.domain.ids import EntityId
    from jbt.domain.numbers import ExactDecimal
    from jbt.model.policy import Symbol
    from jbt.observations.model import ActionEffect

# The terms each effect kind may state; a term of another kind is rejected.
_TERMS = {
    "units": {
        "resulting_commodity",
        "ratio_numerator",
        "ratio_denominator",
        "unit_increment",
    },
    "basis": {
        "basis_commodity",
        "basis_total",
        "basis_per_unit",
        "output_effect_key",
        "basis_fraction",
    },
    "cash": {"cash_commodity", "cash_total", "cash_per_unit", "cash_position_id"},
    "symbol": {"symbol_id"},
}


def _key(value: str | None) -> SemanticKey:
    return SemanticKey(text(value, "action"))


def _number(value: ExactDecimal | None) -> ExactDecimal:
    return present(value, "object_required", "action")


def _effect(entity: EntityId, stated: ActionEffect, commodity: SemanticKey) -> Effect:
    key = SemanticKey(stated.key)
    require(
        _key(stated.input_commodity) == commodity,
        "action_input_commodity",
        key.value,
    )
    require(
        all(
            getattr(stated, term) is None
            for terms in _TERMS.values()
            for term in terms - _TERMS[stated.kind]
        ),
        "action_effect_fields",
        key.value,
    )
    scope = (
        None
        if stated.scope_declaration_id is None
        else RecordId(
            entity,
            RecordKind.DECLARATION_REVISION,
            text(stated.scope_declaration_id, key.value),
        )
    )
    match stated.kind:
        case "units":
            return UnitsEffect(
                key,
                _key(stated.resulting_commodity),
                _number(stated.ratio_numerator),
                _number(stated.ratio_denominator),
                scope,
                stated.unit_increment,
            )
        case "basis":
            return BasisEffect(
                key,
                _key(stated.basis_commodity),
                stated.basis_per_unit,
                stated.basis_total,
                scope,
                None
                if stated.output_effect_key is None
                else _key(stated.output_effect_key),
                stated.basis_fraction,
            )
        case "cash":
            return CashEffect(
                key,
                _key(stated.cash_commodity),
                stated.cash_per_unit,
                stated.cash_total,
                scope,
                _key(stated.cash_position_id),
            )
        case _:
            require(scope is None, "symbol_effect_scope", key.value)
            return SymbolEffect(key, _key(stated.symbol_id))


def action_effects(
    entity: EntityId, stated: tuple[ActionEffect, ...], commodity: SemanticKey
) -> tuple[Effect, ...]:
    """Retain stable effect keys and exact terms, not proposed movements."""
    effects = tuple(
        sorted(
            (_effect(entity, item, commodity) for item in stated),
            key=lambda effect: effect.key.value,
        )
    )
    require(
        bool(effects) and len({effect.key for effect in effects}) == len(effects),
        "action_effect_keys",
        commodity.value,
    )
    return effects


def validate_action_symbols(
    action: CorporateAction, when: date, symbols: tuple[Symbol, ...]
) -> None:
    """Require each symbol term to name a valid alias of the affected instrument."""
    for effect in action.effects:
        if isinstance(effect, SymbolEffect):
            require(
                any(
                    symbol.identity == effect.symbol
                    and symbol.commodity == action.commodity
                    and symbol.validity.applies(when)
                    for symbol in symbols
                ),
                "action_symbol",
                effect.symbol.value,
            )
