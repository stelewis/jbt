"""Corporate action terms and how booked rows apply them, including payments."""

from collections import defaultdict
from typing import TYPE_CHECKING

from jbt.contracts.primitives import number, present, require
from jbt.contracts.tables.snapshot import Snapshot, in_table, required_number

if TYPE_CHECKING:
    from fractions import Fraction

    from jbt.contracts.catalog import Row
    from jbt.contracts.tables.inventory import Allocations

# Each effect kind's required and optional columns; all others must be null.
_EFFECT_FIELDS = {
    "units": (
        {
            "resulting_commodity_id",
            "ratio_numerator_coefficient",
            "ratio_denominator_coefficient",
        },
        {"unit_increment_coefficient"},
    ),
    "cash": (
        {"cash_per_unit_coefficient", "cash_total_coefficient", "cash_commodity_id"},
        {"cash_position_id"},
    ),
    "basis": (
        {"basis_per_unit_coefficient", "basis_total_coefficient", "basis_commodity_id"},
        {"basis_fraction_coefficient", "output_effect_key"},
    ),
    "symbol": ({"symbol_id"}, set()),
}
_ALL_EFFECT_FIELDS = set().union(
    *(required | optional for required, optional in _EFFECT_FIELDS.values())
)
_TARGETS = {
    "inventory_allocation": "inventory_allocations",
    "inventory_change": "inventory_changes",
    "disposal": "disposals",
    "posting": "postings",
}
# Permitted (application role, effect kind, target table) combinations.
_ROLES = {
    ("inventory", "units", "postings"),
    ("inventory", "units", "inventory_allocations"),
    ("inventory", "basis", "inventory_changes"),
    ("consideration", "cash", "postings"),
    ("consideration", "cash", "disposals"),
    ("settlement", "cash", "postings"),
}
_LOCATION = "action_applications"

_action_rule = in_table("corporate_actions")
_effect_rule = in_table("corporate_action_effects")
_application_rule = in_table(_LOCATION)


def validate_action_events(snapshot: Snapshot) -> None:
    """Require every corporate action to be a corporate action event."""
    for row in snapshot.tables["corporate_actions"]:
        event = snapshot.ref("transactions", row, "txn_id")
        _action_rule(event["event_kind"] == "corporate_action", "action_event")


def validate_action_effects(snapshot: Snapshot) -> None:
    """Require each effect to state exactly the terms of its kind."""
    if not snapshot.tables["corporate_actions"]:
        return
    conversions = set()
    for row in snapshot.tables["corporate_action_effects"]:
        kind = row["effect_kind"]
        required, optional = _EFFECT_FIELDS[kind]
        unrelated = _ALL_EFFECT_FIELDS - required - optional
        _effect_rule(
            all(row.get(field) is None for field in unrelated),
            "effect_unrelated_fields",
        )
        match kind:
            case "units":
                _ratio(row, required)
                if row["input_commodity_id"] != row["resulting_commodity_id"]:
                    conversions.add(
                        (row["entity_id"], row["action_id"], row["input_commodity_id"])
                    )
            case "cash" | "basis":
                _amount(row, kind)
            case _:
                _symbol_alias(snapshot, row)
    for action in snapshot.tables["corporate_actions"]:
        if action["action_kind"] == "redenomination":
            key = (action["entity_id"], action["action_id"], action["commodity_id"])
            _action_rule(key in conversions, "redenomination_units_effect")


def _ratio(row: Row, required: set[str]) -> None:
    _effect_rule(
        all(row[field] is not None for field in required)
        and required_number(row, "ratio_numerator", "corporate_action_effects") > 0
        and required_number(row, "ratio_denominator", "corporate_action_effects") > 0,
        "effect_ratio",
    )


def _amount(row: Row, kind: str) -> None:
    _effect_rule(
        row[f"{kind}_commodity_id"] is not None
        and (
            row[f"{kind}_per_unit_coefficient"] is not None
            or row[f"{kind}_total_coefficient"] is not None
            or (kind == "basis" and row.get("basis_fraction_coefficient") is not None)
        ),
        "effect_amount",
    )
    if row[f"{kind}_total_coefficient"] is not None:
        scoped = row["scope_declaration_id"] is not None
        _effect_rule(scoped, "effect_total_scope")


def _symbol_alias(snapshot: Snapshot, row: Row) -> None:
    _effect_rule(row["symbol_id"] is not None, "effect_symbol")
    action = snapshot.ref("corporate_actions", row, "action_id")
    symbol = snapshot.ref("commodity_symbols", row, "symbol_id")
    when = action["effective_date"]
    _effect_rule(
        symbol["commodity_id"] == row["input_commodity_id"] == action["commodity_id"]
        and (symbol["valid_from"] is None or symbol["valid_from"] <= when)
        and (symbol["valid_to"] is None or when < symbol["valid_to"]),
        "effect_symbol_alias",
    )


def validate_action_applications(
    snapshot: Snapshot, by_allocation: Allocations
) -> None:
    """Check every application against its effect's target and terms."""
    basis_totals: dict[tuple[str, str], list[Fraction]] = defaultdict(list)
    for row in snapshot.tables[_LOCATION]:
        effect = snapshot.ref("corporate_action_effects", row, "effect_id")
        _application_rule(
            effect["effect_kind"] != "symbol"
            and (effect["effect_kind"] == "basis")
            == (row["target_kind"] == "inventory_change"),
            "action_application_target",
        )
        table = _TARGETS[row["target_kind"]]
        target = present(
            snapshot.indexes[table].get((row["entity_id"], row["target_id"])),
            "action_application_reference",
            _LOCATION,
        )
        if table == "inventory_changes":
            changes = by_allocation[target["entity_id"], target["allocation_id"]]
            source = next((c for c in changes if c["change_role"] == "source"), None)
            _basis(snapshot, effect, target, source)
            if effect["basis_total_coefficient"] is not None:
                basis_totals[row["entity_id"], row["effect_id"]].append(
                    required_number(target, "principal_delta", _LOCATION)
                )
        if table in {"inventory_changes", "disposals"}:
            target = snapshot.ref("inventory_allocations", target, "allocation_id")
        _require_binding(row, effect, table, target)
        if table == "inventory_allocations" and effect["effect_kind"] == "units":
            changes = by_allocation[target["entity_id"], target["allocation_id"]]
            _units(snapshot, effect, changes)
        elif table == "postings" and row["application_role"] == "inventory":
            _quantity_units(snapshot, effect, target)
    effects = snapshot.indexes["corporate_action_effects"]
    for key, amounts in basis_totals.items():
        total = number(effects[key], "basis_total")
        _application_rule(sum(amounts) == total, "basis_application_amount")
    _payments(snapshot)


def _require_binding(row: Row, effect: Row, table: str, target: Row) -> None:
    """Require the application to share its target's role, step, and action."""
    combination = (row["application_role"], effect["effect_kind"], table)
    _application_rule(combination in _ROLES, "action_application_role")
    same_step = target["step_id"] == row["step_id"]
    _application_rule(same_step, "action_application_step")
    if table != "postings":
        same_action = target["action_id"] == effect["action_id"]
        _application_rule(same_action, "action_application_identity")


def _basis(snapshot: Snapshot, effect: Row, target: Row, source: Row | None) -> None:
    holding = (
        snapshot.ref("lots", target, "lot_id")
        if target["lot_id"] is not None
        else snapshot.ref("inventory_pools", target, "pool_id")
    )
    _application_rule(
        effect["basis_commodity_id"] == holding["book_commodity_id"],
        "basis_application_currency",
    )
    if effect.get("output_effect_key") is not None:
        _application_rule(
            target["change_role"] == "target"
            and (
                holding.get("origin_key") == effect["output_effect_key"]
                or (source is not None and source["lot_id"] == target["lot_id"])
            ),
            "basis_application_output",
        )
    if (fraction := number(effect, "basis_fraction")) is not None:
        _application_rule(
            source is not None
            and -required_number(source, "principal_delta", "inventory_changes")
            * fraction
            == number(target, "principal_delta"),
            "basis_application_amount",
        )
    if (per_unit := number(effect, "basis_per_unit")) is not None:
        _application_rule(
            per_unit * required_number(target, "units_delta", "inventory_changes")
            == number(target, "principal_delta"),
            "basis_application_amount",
        )


def _delivered_units(effect: Row, units: Fraction) -> Fraction:
    expected = (
        units
        * required_number(effect, "ratio_numerator", _LOCATION)
        / required_number(effect, "ratio_denominator", _LOCATION)
    )
    if (increment := number(effect, "unit_increment")) is not None:
        _application_rule(increment > 0, "effect_increment")
        expected = int(expected / increment) * increment
    return expected


def _units(snapshot: Snapshot, effect: Row, changes: list[Row]) -> None:
    source = present(
        next((row for row in changes if row["change_role"] == "source"), None),
        "units_application_source",
        _LOCATION,
    )
    _application_rule(
        source["lot_id"] is not None
        and snapshot.ref("lots", source, "lot_id")["commodity_id"]
        == effect["input_commodity_id"],
        "units_application_source",
    )
    targets = [
        row
        for row in changes
        if row["change_role"] == "target"
        and row["lot_id"] is not None
        and (lot := snapshot.ref("lots", row, "lot_id"))["commodity_id"]
        == effect["resulting_commodity_id"]
        and (
            row["lot_id"] == source["lot_id"]
            or (
                lot["parent_lot_id"] == source["lot_id"]
                and lot["origin_key"] == effect["effect_key"]
            )
        )
    ]
    delivered = -required_number(source, "units_delta", _LOCATION)
    expected = _delivered_units(effect, delivered)
    _application_rule(
        len(targets) == bool(expected)
        and (not targets or number(targets[0], "units_delta") == expected),
        "units_application_ratio",
    )


def _quantity_units(snapshot: Snapshot, effect: Row, target: Row) -> None:
    action = snapshot.ref("corporate_actions", effect, "action_id")
    _application_rule(
        target["position_id"] is not None
        and snapshot.ref("positions", target, "position_id")["measurement_kind"]
        == "quantity"
        and target["txn_id"] == action["txn_id"]
        and target["posting_role"] == "principal"
        and target["commodity_id"] == effect["resulting_commodity_id"]
        and effect["input_commodity_id"] == action["commodity_id"]
        and action["action_kind"] in {"split", "reverse_split", "redenomination"},
        "units_application_posting",
    )


def _payments(snapshot: Snapshot) -> None:
    """Require settled cash to clear its recognized receivable exactly once."""
    cash = _cash_applications(snapshot)
    expected: set[tuple[str, str, str]] = set()
    paid: set[tuple[str, str]] = set()
    cleared: set[tuple[str, str, str]] = set()
    postings: dict[tuple, list[Row]] = {}
    if any(role == "settlement" for _, _, role in cash):
        postings = snapshot.grouped("postings", "txn_id")
    for (entity, effect, role), receipt in cash.items():
        if role != "settlement":
            continue
        recognition = present(
            cash.get((entity, effect, "consideration")),
            "action_settlement_application",
            _LOCATION,
        )
        amount = required_number(receipt, "amount", "postings")
        terms = snapshot.indexes["corporate_action_effects"][entity, effect]
        action = snapshot.ref("corporate_actions", terms, "action_id")
        step = snapshot.ref("book_steps", receipt, "step_id")
        _application_rule(
            (entity, receipt["posting_id"]) not in paid
            and (entity, receipt["txn_id"], recognition["position_id"]) not in cleared
            and number(recognition, "amount") == amount
            and receipt["position_id"] != recognition["position_id"]
            and action["effective_date"] <= step["effective_date"]
            and action["payment_date"] in {None, step["effective_date"]}
            and sum(
                row["position_id"] == recognition["position_id"]
                and number(row, "amount") == -amount
                for row in postings[entity, receipt["txn_id"]]
            )
            == 1,
            "action_settlement_application",
        )
        paid.add((entity, receipt["posting_id"]))
        cleared.add((entity, receipt["txn_id"], recognition["position_id"]))
        expected.add((entity, action["txn_id"], receipt["posting_id"]))
    _settlement_links(snapshot, expected)


def _cash_applications(snapshot: Snapshot) -> dict[tuple[str, str, str], Row]:
    cash: dict[tuple[str, str, str], Row] = {}
    for row in snapshot.tables[_LOCATION]:
        if row["target_kind"] != "posting" or row["application_role"] == "inventory":
            continue
        effect = snapshot.ref("corporate_action_effects", row, "effect_id")
        action = snapshot.ref("corporate_actions", effect, "action_id")
        target = snapshot.ref("postings", row, "target_id")
        role = row["application_role"]
        key = (row["entity_id"], row["effect_id"], role)
        recognize = role == "consideration"
        _application_rule(
            key not in cash
            and target["position_id"] is not None
            and target["commodity_id"] == effect["cash_commodity_id"]
            and required_number(target, "amount", "postings") > 0
            and (target["txn_id"] == action["txn_id"]) == recognize
            and (
                not recognize
                or effect.get("cash_position_id") in {None, target["position_id"]}
            ),
            "action_cash_application",
        )
        cash[key] = target
    return cash


def _settlement_links(snapshot: Snapshot, expected: set[tuple[str, str, str]]) -> None:
    links: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
    for row in snapshot.tables["links"]:
        if row["link_kind"] == "action_settlement":
            key = (row["entity_id"], row["link_id"])
            links[key][row["member_role"]] = row["member_id"]
    actual = [
        (entity, members["action"], members["cash"])
        for (entity, _), members in links.items()
    ]
    require(
        len(actual) == len(expected) and set(actual) == expected,
        "action_settlement_link",
        _LOCATION,
    )
