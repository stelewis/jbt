"""Fee attribution conservation and currency conversions into pools."""

from collections import defaultdict
from fractions import Fraction
from typing import TYPE_CHECKING

from jbt.contracts.declarations import decode_declaration
from jbt.contracts.primitives import number, present
from jbt.contracts.tables.inventory import COMPONENTS, Allocations
from jbt.contracts.tables.snapshot import (
    Snapshot,
    in_table,
    required_number,
    together,
)
from jbt.domain.numbers import ExactDecimal, RoundingMode, RoundingPolicy

if TYPE_CHECKING:
    from jbt.contracts.catalog import Row

_fee_rule = in_table("fee_allocations")
_fee_change_rule = in_table("inventory_fee_changes")
_conversion_rule = in_table("component_conversions")
_allocation_rule = in_table("inventory_allocations")

type PoolPolicy = tuple[tuple, dict]


def validate_fees(snapshot: Snapshot) -> None:
    """Conserve each fee posting across its allocations."""
    fees = defaultdict(Fraction)
    for row in snapshot.tables["fee_allocations"]:
        posted = row["fee_posting_id"] is not None
        _fee_rule(posted == (row["opening_declaration_id"] is None), "fee_source")
        booked = ("book_amount_coefficient", "book_commodity_id")
        together(row, booked, "fee_allocations")
        target = {"lot": "lots", "disposal": "disposals"}[row["target_kind"]]
        found = (row["entity_id"], row["target_id"]) in snapshot.indexes[target]
        _fee_rule(found, "fee_target")
        if target == "lots":
            lot = snapshot.ref(target, row, "target_id")
            _fee_rule(lot["parent_lot_id"] is None, "fee_root")
        if posted:
            posting = snapshot.ref("postings", row, "fee_posting_id")
            _fee_rule(
                posting["posting_role"] in {"commission", "fee", "borrow_fee"}
                and posting["step_id"] is not None
                and posting["commodity_id"] == row["commodity_id"],
                "fee_posting",
            )
            key = (row["entity_id"], row["fee_posting_id"])
            fees[key] += required_number(row, "amount", "fee_allocations")
        else:
            snapshot.declaration(
                row,
                "opening_declaration_id",
                "opening_lot",
                "opening_fee_source",
                "fee_allocations",
            )
    for key, total in fees.items():
        posting = snapshot.indexes["postings"][key]
        _fee_rule(total == number(posting, "amount"), "fee_conservation")


def validate_inventory_fees(snapshot: Snapshot) -> None:
    """Reconcile attributed fee changes with inventory fee components."""
    component_fees = defaultdict(Fraction)
    for row in snapshot.tables["inventory_fee_changes"]:
        fee = snapshot.ref("fee_allocations", row, "fee_allocation_id")
        _fee_change_rule(fee["target_kind"] == "lot", "inventory_fee_origin")
        if row["book_amount_delta_coefficient"] is not None:
            key = (row["entity_id"], row["change_id"], fee["treatment"])
            component_fees[key] += required_number(
                row, "book_amount_delta", "inventory_fee_changes"
            )
    for (entity, change_id, treatment), total in component_fees.items():
        if treatment in {"capitalized", "expensed"}:
            change = snapshot.indexes["inventory_changes"][(entity, change_id)]
            component = number(change, f"{treatment}_fee_delta")
            _fee_change_rule(
                component is None or total == component,
                "inventory_fee_component_conservation",
            )


def validate_conversions(snapshot: Snapshot, by_allocation: Allocations) -> None:
    """Require a declared quote for every converted pool entry component."""
    conversions = {
        (r["entity_id"], r["allocation_id"], r["component_kind"]): r
        for r in snapshot.tables["component_conversions"]
    }
    for conversion in snapshot.tables["component_conversions"]:
        allocation = snapshot.ref("inventory_allocations", conversion, "allocation_id")
        _conversion_rule(
            allocation["allocation_kind"] == "pool_entry"
            and conversion["source_commodity_id"] != conversion["target_commodity_id"],
            "conversion_allocation",
        )
    policies: dict[tuple[str, str], PoolPolicy] = {}
    for allocation in snapshot.tables["inventory_allocations"]:
        if allocation["allocation_kind"] != "pool_entry":
            continue
        key = (allocation["entity_id"], allocation["allocation_id"])
        changes = by_allocation[key]
        source = next(r for r in changes if r["change_role"] == "source")
        target = next(r for r in changes if r["change_role"] == "target")
        lot = snapshot.ref("lots", source, "lot_id")
        pool = snapshot.ref("inventory_pools", target, "pool_id")
        for component in COMPONENTS:
            before = number(source, f"{component}_delta")
            after = number(target, f"{component}_delta")
            conversion = conversions.get((*key, component))
            if lot["book_commodity_id"] == pool["book_commodity_id"]:
                _conversion_rule(conversion is None, "same_currency_no_conversion")
                _allocation_rule(
                    (before is None and after is None)
                    or (before is not None and after == -before),
                    "pool_component_conservation",
                )
            elif before not in {None, 0}:
                conversion = present(
                    conversion, "conversion_required", "component_conversions"
                )
                _conversion_rule(
                    conversion["source_commodity_id"] == lot["book_commodity_id"]
                    and conversion["target_commodity_id"] == pool["book_commodity_id"]
                    and number(conversion, "source_amount") == -before
                    and number(conversion, "target_amount") == after,
                    "conversion_component_conservation",
                )
                _conversion_rule(
                    conversion["method_declaration_id"]
                    == allocation["method_declaration_id"],
                    "conversion_quote",
                )
                _check_quote(snapshot, conversion, source, pool, policies)
            else:
                empty = conversion is None and after == before
                _conversion_rule(empty, "empty_component_conversion")


def _pool_policy(snapshot: Snapshot, row: Row) -> PoolPolicy:
    declaration = snapshot.declaration(
        row,
        "method_declaration_id",
        "pool",
        "conversion_quote",
        "component_conversions",
    )
    policy = decode_declaration(declaration["payload_json"])
    identity = (policy["pool_id"], policy["position_id"], policy["book_commodity_id"])
    quotes = {(q["lot_id"], q["component_kind"]): q for q in policy["conversions"]}
    return identity, quotes


def _check_quote(
    snapshot: Snapshot,
    row: Row,
    source: Row,
    pool: Row,
    policies: dict[tuple[str, str], PoolPolicy],
) -> None:
    key = row["entity_id"], row["method_declaration_id"]
    if key not in policies:
        policies[key] = _pool_policy(snapshot, row)
    identity, quotes = policies[key]
    quote = present(
        quotes.get((source["lot_id"], row["component_kind"])),
        "conversion_quote",
        "component_conversions",
    )
    _conversion_rule(
        identity == (pool["pool_id"], pool["position_id"], pool["book_commodity_id"])
        and quote["source_commodity_id"] == row["source_commodity_id"],
        "conversion_quote",
    )
    rate = ExactDecimal(**quote["rate"])
    amount = ExactDecimal(
        row["source_amount_coefficient"], row["source_amount_scale"], None
    )
    rounding = quote["rounding"]
    expected = (
        amount.rational()
        .multiply(rate.rational())
        .round(RoundingPolicy(rounding["scale"], RoundingMode(rounding["mode"])))
    )
    _conversion_rule(
        number(row, "rate") == Fraction(int(rate.coefficient), 10**rate.scale)
        and number(row, "target_amount")
        == Fraction(int(expected.coefficient), 10**expected.scale),
        "conversion_quote_amount",
    )
