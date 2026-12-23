"""Declared lifecycles, balance assertions and price directives."""

from datetime import date, timedelta
from typing import TYPE_CHECKING

from jbt.artifacts.beancount.policy import reject, require
from jbt.artifacts.beancount.rows import (
    Directive,
    decimal_text,
    known_date,
    metadata,
    number,
    string,
)
from jbt.artifacts.projection import model_balance_assertions
from jbt.domain.time import is_midnight

if TYPE_CHECKING:
    from jbt.artifacts.beancount.ledger import Ledger
    from jbt.artifacts.beancount.rows import Row


def lifecycles(ledger: Ledger) -> list[Directive]:
    """Open and close every name from its declared lifetime."""
    directives = []
    declarations = ledger.index("declarations", "declaration_id")
    policy = ledger.policy
    for kind, names, lifetimes in (
        ("position", ledger.accounts, policy.position_lifetimes),
        ("category", ledger.categories, policy.category_lifetimes),
        ("commodity", ledger.symbols, policy.commodity_lifetimes),
    ):
        require(set(names) == set(lifetimes), "directive_lifetime_required", kind)
        for identity, name in names.items():
            lifetime = lifetimes[identity]
            require(
                lifetime.declaration_id in declarations,
                "directive_declaration_required",
                identity,
            )
            lineage = metadata(
                {"declaration_id": lifetime.declaration_id, f"{kind}_id": identity},
                ("declaration_id", f"{kind}_id"),
            )
            opening = (
                f"{lifetime.opened} commodity {name}"
                if kind == "commodity"
                else f'{lifetime.opened} open {name} "STRICT"'
            )
            directives.append(
                Directive(
                    lifetime.opened, f"open:{kind}:{identity}", [opening, *lineage]
                )
            )
            if lifetime.closed is not None:
                require(kind != "commodity", "commodity_close_unsupported", identity)
                directives.append(
                    Directive(
                        lifetime.closed,
                        f"close:{kind}:{identity}",
                        [f"{lifetime.closed} close {name}", *lineage],
                    )
                )
    return directives


def _assertion_position(ledger: Ledger, scope: Row, balance: Row, identity: str) -> str:
    """An account-net quantity renders only through one known position."""
    if scope["scope_kind"] == "positions":
        return string(balance, "position_id")
    candidates = [
        position
        for position in ledger.rows("positions")
        if position["account_id"] == scope["account_id"]
        and position["commodity_id"] == balance["commodity_id"]
    ]
    require(
        len(candidates) == 1
        and balance["position_id"] in (None, candidates[0]["position_id"]),
        "unsupported_account_net_assertion",
        identity,
    )
    return string(candidates[0], "position_id")


def _is_midnight_point(ledger: Ledger, assertion: Row, scope: Row) -> bool:
    """Project civil midnight only without same-day ordering ambiguity."""
    local = assertion.get("timestamp_local")
    if (
        assertion["assertion_kind"] != "point"
        or local is None
        or not is_midnight(string(assertion, "timestamp_local"))
        or assertion.get("timestamp_offset_minutes") is None
        or assertion.get("timestamp_date") != assertion["date"]
    ):
        return False
    accounts = ledger.index("accounts", "account_id")
    account = accounts.get(string(scope, "account_id"))
    if account is None or account.get("civil_zone") is None:
        return False
    when = known_date(assertion, "date")
    identity = string(assertion, "assertion_set_id")
    positions = {
        _assertion_position(ledger, scope, balance, identity)
        for balance in ledger.related("balances", "assertion_set_id", identity)
    }
    transactions = ledger.index("transactions", "txn_id")
    return not any(
        ledger.posting_date(transactions[string(posting, "txn_id")], posting) == when
        for posting in ledger.rows("postings")
        if posting["position_id"] in positions
        and transactions[string(posting, "txn_id")]["event_state"] == "recognized"
    )


def assertions(ledger: Ledger) -> list[Directive]:
    """Render model unit assertions as beginning-of-day balances."""
    scopes = ledger.index("assertion_scopes", "scope_id")
    directives = []
    for assertion in model_balance_assertions(ledger.tables):
        identity = string(assertion, "assertion_set_id")
        scope = scopes[string(assertion, "scope_id")]
        midnight = _is_midnight_point(ledger, assertion, scope)
        if (
            (assertion["assertion_kind"] == "point" and not midnight)
            or assertion["is_complete"]
            or scope["measurement"] != "units"
            or (assertion.get("timestamp_local") is not None and not midnight)
        ):
            reject("unsupported_assertion_scope", identity)
        when = known_date(assertion, "date")
        if assertion["assertion_kind"] == "closing":
            require(when != date.max, "assertion_date_overflow", identity)
            when += timedelta(days=1)
        for balance in ledger.related("balances", "assertion_set_id", identity):
            position_id = _assertion_position(ledger, scope, balance, identity)
            require(position_id in ledger.accounts, "unmapped_assertion", identity)
            ledger.check_lifetime("position", position_id, when)
            ledger.check_lifetime("commodity", string(balance, "commodity_id"), when)
            text = (
                f"{when} balance {ledger.accounts[position_id]} "
                f"{decimal_text(number(balance, 'amount'), identity)} ~ 0 "
                f"{ledger.symbols[string(balance, 'commodity_id')]}"
            )
            balance_id = string(balance, "balance_id")
            directives.append(
                Directive(
                    when,
                    balance_id,
                    [
                        text,
                        *metadata(assertion, ("assertion_set_id",)),
                        *metadata(balance, ("balance_id",)),
                        *ledger.evidence("balance_assertions", identity),
                        *ledger.evidence(
                            "balances",
                            balance_id,
                            metadata_key="balance_evidence",
                        ),
                    ],
                )
            )
    return directives


def prices(ledger: Ledger) -> list[Directive]:
    """Render one unambiguous dated price per commodity pair."""
    directives = []
    keys: set[tuple[date, str, str]] = set()
    for price in ledger.rows("prices"):
        identity = string(price, "price_id")
        when = known_date(price, "date")
        commodity = ledger.symbols[string(price, "commodity_id")]
        quote = ledger.symbols[string(price, "quote_commodity_id")]
        ledger.check_lifetime("commodity", string(price, "commodity_id"), when)
        ledger.check_lifetime("commodity", string(price, "quote_commodity_id"), when)
        key = (when, commodity, quote)
        require(
            key not in keys and price.get("timestamp_local") is None,
            "ambiguous_price_projection",
            identity,
        )
        keys.add(key)
        rate = number(price, "rate")
        directives.append(
            Directive(
                when,
                identity,
                [
                    f"{when} price {commodity} {decimal_text(rate, identity)} {quote}",
                    *metadata(price, ("price_id", "basis", "origin", "market")),
                    *ledger.evidence("prices", identity),
                ],
            )
        )
    return directives
