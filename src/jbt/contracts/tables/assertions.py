"""Assertion scopes, stated balances, and statement coverage."""

from collections import defaultdict
from datetime import date, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING

from jbt.contracts.declarations import decode_declaration
from jbt.contracts.tables.snapshot import Snapshot, in_table

if TYPE_CHECKING:
    from jbt.contracts.catalog import Row

_scope_rule = in_table("assertion_scopes")
_assertion_rule = in_table("balance_assertions")
_balance_rule = in_table("balances")
_coverage_rule = in_table("statement_coverage")
_statement_rule = in_table("statements")


def validate_balances(snapshot: Snapshot) -> None:
    """Require balances to stay within, and complete sets to cover, their scope."""
    for scope in snapshot.tables["assertion_scopes"]:
        selected = scope["selection"] == "positions"
        _scope_rule(bool(scope["position_ids"]) == selected, "assertion_selection")
        for position_id in scope["position_ids"]:
            position = snapshot.indexes["positions"].get(
                (scope["entity_id"], position_id)
            )
            _scope_rule(
                position is not None and position["account_id"] == scope["account_id"],
                "assertion_position_account",
            )
    for assertion in snapshot.tables["balance_assertions"]:
        if assertion["statement_id"] is not None:
            statement = snapshot.ref("statements", assertion, "statement_id")
            scope = snapshot.ref("assertion_scopes", assertion, "scope_id")
            _assertion_rule(
                statement["account_id"] == scope["account_id"]
                and statement["coverage_basis"] == scope["coverage_basis"],
                "assertion_statement_scope",
            )
    observed = defaultdict(set)
    for row in snapshot.tables["balances"]:
        _balance(snapshot, row, observed)
    _complete_balances(snapshot, observed)


def _in_scope(position: Row, scope: Row) -> bool:
    return position["account_id"] == scope["account_id"] and (
        scope["selection"] == "account_all"
        or position["position_id"] in scope["position_ids"]
    )


def _balance(snapshot: Snapshot, row: Row, observed: defaultdict) -> None:
    assertion = snapshot.ref("balance_assertions", row, "assertion_set_id")
    scope = snapshot.ref("assertion_scopes", assertion, "scope_id")
    by_position = scope["scope_kind"] == "positions"
    _balance_rule((row["position_id"] is not None) == by_position, "balance_scope")
    identity = row["position_id"] if by_position else row["commodity_id"]
    identities = observed[(row["entity_id"], row["assertion_set_id"])]
    _balance_rule(identity not in identities, "balance_grain")
    identities.add(identity)
    if by_position:
        position = snapshot.ref("positions", row, "position_id")
        _balance_rule(_in_scope(position, scope), "balance_position_scope")
        if scope["measurement"] == "units":
            _balance_rule(
                row["commodity_id"] == position["commodity_id"],
                "balance_units_commodity",
            )


def _complete_balances(snapshot: Snapshot, observed: defaultdict) -> None:
    for assertion in snapshot.tables["balance_assertions"]:
        if not assertion["is_complete"]:
            continue
        scope = snapshot.ref("assertion_scopes", assertion, "scope_id")
        positions = [
            row
            for row in snapshot.tables["positions"]
            if row["entity_id"] == scope["entity_id"] and _in_scope(row, scope)
        ]
        if scope["scope_kind"] == "positions":
            expected = {row["position_id"] for row in positions}
        elif scope["measurement"] == "units":
            expected = {row["commodity_id"] for row in positions}
        else:
            declaration = snapshot.ref("declarations", scope, "declaration_id")
            payload = decode_declaration(declaration["payload_json"])
            quote = payload["quote_commodity_id"]
            expected = {quote} if positions else set()
        key = (assertion["entity_id"], assertion["assertion_set_id"])
        _assertion_rule(observed[key] == expected, "complete_balance_scope")


def validate_statements(snapshot: Snapshot) -> None:
    """Require coverage inside its statement and evidence for its origin."""
    statements = {
        (row["entity_id"], row["statement_id"]): row
        for row in snapshot.tables["statements"]
    }
    for row in snapshot.tables["statement_coverage"]:
        statement = statements[(row["entity_id"], row["statement_id"])]
        _coverage_rule(
            row["period_start"] < row["period_end"]
            and statement["period_start"] is not None
            and statement["period_start"] <= row["period_start"]
            and statement["period_end"] is not None
            and row["period_end"]
            <= (
                date.fromisoformat(statement["period_end"]) + timedelta(days=1)
            ).isoformat(),
            "statement_coverage_period",
        )
    for segments in snapshot.grouped(
        "statement_coverage", "statement_id", "part_key", "coverage_basis"
    ).values():
        ordered = sorted(segments, key=lambda row: row["period_start"])
        _coverage_rule(
            all(a["period_end"] <= b["period_start"] for a, b in pairwise(ordered)),
            "statement_coverage_overlap",
        )
    evidenced = {
        (row["entity_id"], row["statement_id"])
        for row in snapshot.tables["source_records"]
    }
    for row in snapshot.tables["statements"]:
        _statement(row, evidenced)


def _statement(row: Row, evidenced: set[tuple[str, str]]) -> None:
    bounded = row["period_start"] is not None and row["period_end"] is not None
    if row["source_class"] == "statement":
        _statement_rule(bounded, "statement_period")
    if bounded:
        _statement_rule(row["period_start"] <= row["period_end"], "statement_period")
    if row["importer_id"] is None:
        _statement_rule(row["declaration_id"] is not None, "authored_statement")
    else:
        key = (row["entity_id"], row["statement_id"])
        _statement_rule(key in evidenced, "acquired_statement_evidence")
