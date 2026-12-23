"""Lower a documented action for one account without inventing source movements."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jbt.contracts.primitives import require
from jbt.contracts.values import document, objects, text
from jbt.domain.actions import ActionKind
from jbt.domain.canonical import JsonValue
from jbt.domain.ids import SemanticKey
from jbt.runtime.record import closed, currency
from jbt.runtime.working_values import day, number, position_id

if TYPE_CHECKING:
    from jbt.runtime.working_values import AccountPolicy, Declarations, Evidence

type Row = dict[str, JsonValue]


def _effect(
    key: str, kind: str, instrument: str, scope: str, **fields: JsonValue
) -> Row:
    return {
        **dict.fromkeys(
            (
                "resulting_commodity_id",
                "ratio_numerator",
                "ratio_denominator",
                "cash_per_unit",
                "cash_total",
                "cash_commodity_id",
                "basis_per_unit",
                "basis_total",
                "basis_commodity_id",
                "symbol_id",
            )
        ),
        "effect_key": key,
        "effect_kind": kind,
        "input_commodity_id": instrument,
        "scope_declaration_id": scope,
        **fields,
    }


def _outputs(
    value: object,
    instrument: str,
    scope: str,
    currencies: tuple[str, ...],
    holdings: dict[str, Row],
) -> list[Row]:
    effects = []
    for row in objects(value, "action outputs"):
        required = {"id", "instrument", "numerator", "denominator"}
        require(
            required
            <= row.keys()
            <= required | {"unit_increment", "basis_fraction", "basis_currency"}
            and ("basis_fraction" in row) == ("basis_currency" in row),
            "working_fields",
            "action output",
        )
        key = SemanticKey(text(row["id"], "output id")).value
        target = text(row["instrument"], "resulting instrument")
        require(target in holdings, "action_holding_unknown", target)
        effect = _effect(
            f"units:{key}",
            "units",
            instrument,
            scope,
            resulting_commodity_id=target,
            ratio_numerator=number(row["numerator"], "ratio numerator"),
            ratio_denominator=number(row["denominator"], "ratio denominator"),
        )
        if "unit_increment" in row:
            effect["unit_increment"] = number(row["unit_increment"], "unit increment")
        effects.append(effect)
        if "basis_fraction" in row:
            code = currency(row["basis_currency"], "basis currency")
            require(code in currencies, "action_basis_currency", key)
            effects.append(
                _effect(
                    f"basis:{key}",
                    "basis",
                    instrument,
                    scope,
                    basis_commodity_id=code,
                    output_effect_key=effect["effect_key"],
                    basis_fraction=number(row["basis_fraction"], "basis fraction"),
                )
            )
    return effects


def corporate_action(
    declarations: Declarations,
    evidence: Evidence,
    fact: Row,
    *,
    policies: dict[str, AccountPolicy],
    adopted: dict[str, str],
) -> None:
    """Apply terms only to the named holding on or after its adoption."""
    required = {
        "kind",
        "id",
        "account",
        "instrument",
        "action",
        "effective",
        "outputs",
        "evidence",
        "reason",
    }
    require(
        required <= fact.keys() <= required | {"cash"},
        "working_fields",
        "corporate action",
    )
    identifier = text(fact["id"], "action id")
    account = text(fact["account"], "account")
    instrument = text(fact["instrument"], "instrument")
    action = text(fact["action"], "action")
    require(
        action
        in {
            ActionKind.SPLIT,
            ActionKind.REVERSE_SPLIT,
            ActionKind.MERGER,
            ActionKind.SPINOFF,
            ActionKind.STOCK_DIVIDEND,
            ActionKind.RETURN_OF_CAPITAL,
        },
        "working_action_kind",
        identifier,
    )
    effective = day(fact["effective"], "effective date")
    require(
        account in adopted and effective >= adopted[account],
        "action_requires_adoption",
        identifier,
    )
    policy = policies[account]
    require(instrument in policy.holdings, "action_holding_unknown", instrument)
    scope = declarations.add(
        f"action-scope:{identifier}",
        "action_scope",
        commodity_id=instrument,
        selection="explicit",
        account_ids=[],
        position_ids=[position_id(account, instrument)],
        lot_ids=[],
        pool_ids=[],
    )
    effects = _outputs(
        fact["outputs"], instrument, scope, policy.currencies, policy.holdings
    )
    if "cash" in fact:
        cash = document(fact["cash"])
        field = "per_unit" if "per_unit" in cash else "total"
        closed(cash, f"currency {field}", "action cash")
        code = currency(cash["currency"], "action cash currency")
        require(code in policy.currencies, "action_cash_currency", identifier)
        effects.append(
            _effect(
                "cash",
                "cash",
                instrument,
                scope,
                cash_commodity_id=code,
                cash_position_id=position_id(account, code),
                **{f"cash_{field}": number(cash[field], "action cash")},
            )
        )
    declarations.add(
        f"action:{identifier}",
        "corporate_action",
        event_key="fact",
        effective_date=effective,
        timestamp_date=effective,
        timestamp_local=None,
        timestamp_offset_minutes=None,
        timestamp_zone=None,
        timestamp_precision="date",
        timestamp_fraction_digits=None,
        action_kind=action,
        commodity_id=instrument,
        announcement_date=None,
        record_date=None,
        payment_date=None,
        event_state="recognized",
        reason=text(fact["reason"], "reason"),
        effects=[
            *sorted(effects, key=lambda row: text(row["effect_key"], "effect key"))
        ],
        settlement=None,
        evidence=[evidence.archived(fact["evidence"])],
    )
