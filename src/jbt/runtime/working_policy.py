"""Lower working account, holding, and output policy to sealed declarations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from jbt.contracts.primitives import require
from jbt.contracts.values import document, integer, objects, strings, text
from jbt.runtime.classification import classification_declarations
from jbt.runtime.record import AccountKind, Record, closed, currency
from jbt.runtime.working_values import (
    BASES,
    AccountPolicy,
    Declarations,
    Row,
    by_key,
    day,
    number,
    position_id,
)

if TYPE_CHECKING:
    from jbt.domain.canonical import JsonValue

_OPENING_EQUITY = "opening-equity"


@dataclass(frozen=True, slots=True)
class _PositionPolicy:
    issuer: str | None = None
    booking: str | None = None
    bindings: list[JsonValue] | None = None
    inventory: str = "individual"


def _basis(policy: Row) -> str:
    basis = text(policy.get("basis"), "account basis")
    require(basis in BASES, "working_balance_basis", "policy.json")
    return basis


def _commodity(
    declarations: Declarations,
    identifier: str,
    *,
    name: str,
    aliases: list[Row] | None = None,
) -> None:
    cash = aliases is None
    declarations.add(
        f"commodity:{identifier}",
        "commodity",
        commodity_id=identifier,
        name=name,
        commodity_kind="currency" if cash else "equity",
        isin=None,
        cusip=None,
        quote_commodity_id=None,
        display_precision=None,
        symbols=[
            {
                "symbol_id": f"{identifier}:{index}",
                "symbol": row["token"],
                "source_scope_id": row["scope"],
                "exchange": None,
                "valid_from": date.min.isoformat(),
                "valid_to": None,
            }
            for index, row in enumerate(
                [{"token": identifier, "scope": None}] if aliases is None else aliases,
                start=1,
            )
        ],
    )


def _category(declarations: Declarations, identifier: str, kind: str) -> None:
    declarations.add(
        f"category:{identifier}",
        "category",
        category_id=identifier,
        name=identifier,
        category_type=kind,
        parent_category_id=None,
    )


def _cash_currencies(account: Row, policy: Row) -> tuple[str, ...]:
    operating = currency(account["currency"], "account")
    extra = strings(policy.get("cash_currencies", []), "cash currencies")
    require(
        not extra or account["kind"] == AccountKind.BROKERAGE,
        "cash_currencies_require_brokerage",
        operating,
    )
    codes = (operating, *(currency(code, "cash currency") for code in extra))
    require(len(set(codes)) == len(codes), "duplicate_cash_currency", operating)
    return codes


def _position(
    declarations: Declarations,
    account: str,
    commodity: str,
    policy: _PositionPolicy,
) -> None:
    position = position_id(account, commodity)
    declarations.add(
        position,
        "position",
        position_id=position,
        account_id=account,
        commodity_id=commodity,
        position_kind="property" if policy.issuer is None else "claim",
        counterparty_id=policy.issuer,
        measurement_kind="cost" if policy.booking else "quantity",
        inventory_method=policy.inventory if policy.booking else "quantity",
        purpose="general",
        bindings=policy.bindings or [],
        booking_declaration_id=policy.booking,
    )


def _account(
    declarations: Declarations,
    account: Row,
    policy: Row,
    record: Record,
    resolved: AccountPolicy,
) -> None:
    identifier = text(account["id"], "account")
    require(
        set(policy)
        <= {
            "account",
            "civil_zone",
            "basis",
            "coverage",
            "holdings",
            "cash_currencies",
        },
        "working_fields",
        "account policy",
    )
    zone = text(policy.get("civil_zone"), "civil_zone")
    coverage = document(policy["coverage"]) if "coverage" in policy else None
    cadence = start = None
    periods: list[JsonValue] = []
    lag = 0
    rule = "none"
    if coverage is not None:
        require(
            set(coverage) <= {"start", "cadence", "lag_days", "periods"},
            "working_fields",
            "coverage",
        )
        start = day(coverage.get("start"), "coverage.start")
        cadence = text(coverage.get("cadence"), "coverage.cadence")
        require(
            cadence in {"monthly", "quarterly", "annual", "irregular"},
            "working_cadence",
            "coverage",
        )
        rule = "explicit" if cadence == "irregular" else "calendar"
        lag = integer(coverage.get("lag_days", 0), "coverage.lag_days")
        for row in objects(coverage.get("periods", []), "coverage.periods"):
            closed(row, "start end due", "coverage.period")
            periods.append({key: day(value, key) for key, value in row.items()})
    issuer = f"{identifier}:issuer"
    declarations.add(
        issuer, "counterparty", counterparty_id=issuer, name=account["name"]
    )
    declarations.add(
        identifier,
        "account",
        account_id=identifier,
        institution=None,
        opened_date=None,
        closed_date=None,
        operating_commodity_id=account["currency"],
        statements_expected=coverage is not None,
        statement_cadence=cadence,
        civil_zone=zone,
        coverage_start_date=start,
        bindings=[
            {
                "source_scope_id": row["scope"],
                "source_section": row["section"],
                "source_position_key": None,
            }
            for row in record.bindings
            if row["account"] == identifier
        ],
        publication_lag_days=lag,
        period_rule=rule,
        expected_periods=periods,
        coverage_basis_ids=[resolved.basis],
    )
    for code in resolved.currencies:
        _position(declarations, identifier, code, _PositionPolicy(issuer=issuer))
    scope = f"{identifier}:balance"
    declarations.add(
        scope,
        "assertion_scope",
        scope_id=scope,
        account_id=identifier,
        scope_kind="account_net",
        measurement="units",
        coverage_basis=resolved.basis,
        selection="account_all",
        position_ids=[],
        quote_commodity_id=None,
        valuation_evidence=[],
        tolerance=number("0", "tolerance"),
    )


def _holding(
    declarations: Declarations,
    account: str,
    holding: Row,
    record: Record,
    currencies: tuple[str, ...],
) -> None:
    instrument = text(holding["instrument"], "instrument")
    measurement = holding.get("measurement")
    position = position_id(account, instrument)
    booking = None
    inventory = "individual"
    if measurement == "cost":
        closed(
            holding,
            "instrument measurement method acquisition_fees rounding"
            + (" book_currency" if holding.get("method") == "AVERAGE" else ""),
            "holding policy",
        )
        method = text(holding["method"], "book method")
        fees = text(holding["acquisition_fees"], "acquisition fees")
        require(
            method in {"FIFO", "LIFO", "STRICT", "AVERAGE"},
            "working_booking_method",
            position,
        )
        require(fees in {"capitalized", "expensed"}, "working_fee_policy", position)
        rounding = document(holding["rounding"])
        closed(rounding, "scale mode", "booking rounding")
        rounding["residual"] = "final_slice"
        fee = declarations.add(
            f"{position}:fees",
            "fee_attribution",
            method="pro_rata_units",
            acquisition_treatment=fees,
            rounding=rounding,
            slices=[],
        )
        booking = declarations.add(
            f"{position}:booking",
            "booking",
            position_ids=[position],
            method=method,
            acquisition_date_role="traded",
            fee_attribution_declaration_id=fee,
            result_category_id="book-result",
            rounding=rounding,
            tie_break="origin_key",
        )
        if method == "AVERAGE":
            inventory = "pooled"
            book_currency = currency(holding["book_currency"], "pool book currency")
            require(book_currency in currencies, "pool_book_currency", position)
            declarations.add(
                f"{position}:pool",
                "pool",
                pool_id=f"{position}:pool",
                position_id=position,
                book_commodity_id=book_currency,
                booking_declaration_id=booking,
                eligibility={"mode": "all_origins", "lot_ids": []},
                fee_treatment=fees,
                rounding=rounding,
                conversions=[],
            )
    else:
        require(
            {"instrument", "measurement"}
            <= holding.keys()
            <= {"instrument", "measurement", "side", "counterparty"},
            "working_fields",
            "holding policy",
        )
        require(measurement == "quantity", "working_measurement", position)
    side = holding.get("side", "long")
    require(side in ("short", "long"), "holding_side", position)
    short = side == "short"
    require(
        holding.get("counterparty") == "broker"
        if short
        else "counterparty" not in holding,
        "holding_counterparty",
        position,
    )
    _position(
        declarations,
        account,
        instrument,
        _PositionPolicy(
            issuer=f"{account}:issuer" if short else None,
            booking=booking,
            inventory=inventory,
            bindings=[
                {
                    "source_scope_id": binding["scope"],
                    "source_section": binding["section"],
                    "source_position_key": "short",
                }
                for binding in record.bindings
                if binding["account"] == account
            ]
            if short
            else None,
        ),
    )


def lower_policies(
    declarations: Declarations, record: Record, value: Row
) -> dict[str, AccountPolicy]:
    """Lower accounts, holdings, commodities and categories from policy.json."""
    declarations.rows.extend(classification_declarations(value))
    policies = by_key(
        objects(value["accounts"], "account policies"), "account", "account policies"
    )
    require(
        set(policies) <= {row["id"] for row in record.accounts},
        "account_policy_identity_unknown",
        "policy.json",
    )
    _category(declarations, _OPENING_EQUITY, "equity")
    resolved = {}
    for account, policy in policies.items():
        target = record.account_id(account)
        resolved[account] = entry = AccountPolicy(
            _basis(policy),
            _cash_currencies(target, policy),
            by_key(
                objects(policy.get("holdings", []), "holdings"), "instrument", "holding"
            ),
        )
        _account(declarations, target, policy, record, entry)
        require(
            not entry.holdings or target["kind"] == AccountKind.BROKERAGE,
            "holdings_require_brokerage",
            account,
        )
        for instrument, holding in entry.holdings.items():
            record.instrument_id(instrument)
            _holding(declarations, account, holding, record, entry.currencies)
    for code in sorted(
        {code for entry in resolved.values() for code in entry.currencies}
    ):
        _commodity(declarations, code, name=code)
    used = {instrument for entry in resolved.values() for instrument in entry.holdings}
    for instrument in sorted(used):
        row = record.instrument_id(instrument)
        aliases = [
            alias for alias in record.aliases if alias["instrument"] == instrument
        ]
        _commodity(
            declarations,
            instrument,
            name=text(row["name"], "instrument"),
            aliases=aliases,
        )
    if any(
        row["measurement"] == "cost"
        for entry in resolved.values()
        for row in entry.holdings.values()
    ):
        _category(declarations, "book-result", "income")
    return resolved


def output_policy(value: Row, entity: str) -> Row:
    """Lower sink and Beancount rendering configuration from policy.json."""
    sinks = ["tabular", "summary"]
    rendering: list[JsonValue] = []
    settings: Row = {}
    if "beancount" in value:
        ledger = document(value["beancount"])
        closed(ledger, "start date_role positions categories", "beancount")
        role = text(ledger["date_role"], "beancount.date_role")
        require(role in {"posted", "traded"}, "render_date_policy", "beancount")
        settings["beancount_start"] = day(ledger["start"], "beancount.start")
        targets = []
        for row in objects(ledger["positions"], "beancount.positions"):
            closed(row, "account commodity path", "beancount.position")
            position = position_id(
                text(row["account"], "account"), text(row["commodity"], "commodity")
            )
            targets.append(("positions", position, row["path"]))
        for category, path in document(ledger["categories"]).items():
            targets.append(("categories", category, path))
        require(bool(targets), "render_target", "beancount")
        for table, identifier, path in targets:
            rendering.append(
                {
                    "entity_id": entity,
                    "sink": "beancount",
                    "target": {"table": table, "key": [identifier]},
                    "positive_name": text(path, "beancount path"),
                    "negative_name": None,
                    "primary_date_role": role,
                }
            )
        sinks.append("beancount")
    return {
        **settings,
        "rendering": rendering,
        "outputs": [{"sink": sink, "required_checks": []} for sink in sinks],
    }
