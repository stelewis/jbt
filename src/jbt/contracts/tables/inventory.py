"""Inventory allocations, disposals, and their replay across booked steps."""

from collections import defaultdict
from fractions import Fraction

from jbt.contracts.catalog import Row
from jbt.contracts.primitives import number, present
from jbt.contracts.tables.snapshot import (
    Snapshot,
    in_table,
    required_number,
    together,
)

COMPONENTS = ("principal", "capitalized_fee", "expensed_fee")
# Required (source, target) change counts; transformations have their own rule.
_SHAPES = {
    "acquisition": (0, 1),
    "opening": (0, 1),
    "reduction": (1, 0),
    "transfer": (1, 1),
    "pool_entry": (1, 1),
    "pool_exit": (1, 1),
}
_MOVES = {"transfer", "pool_entry", "pool_exit"}

_change_rule = in_table("inventory_changes")
_allocation_rule = in_table("inventory_allocations")

type Allocations = dict[tuple[str, str], list[Row]]
type InventoryKey = tuple[str, str, str | None, str | None]
# Units followed by each book component; None records an unknown amount.
type Holding = list[Fraction | None]
_EMPTY: Holding = [Fraction(0)] * (1 + len(COMPONENTS))


def validate_inventory_changes(snapshot: Snapshot) -> Allocations:
    """Reconcile changes with their postings and return them by allocation."""
    by_allocation = snapshot.grouped("inventory_changes", "allocation_id")
    by_posting = defaultdict(Fraction)
    for row in snapshot.tables["inventory_changes"]:
        by_posting[(row["entity_id"], row["posting_id"])] += required_number(
            row, "units_delta", "inventory_changes"
        )
        _change(snapshot, row)
    for posting in snapshot.tables["postings"]:
        if posting["step_id"] is None or posting["position_id"] is None:
            continue
        position = snapshot.ref("positions", posting, "position_id")
        if position["measurement_kind"] != "quantity":
            key = (posting["entity_id"], posting["posting_id"])
            _change_rule(
                key in by_posting and by_posting[key] == number(posting, "amount"),
                "inventory_posting_units",
            )
    return by_allocation


def _change(snapshot: Snapshot, row: Row) -> None:
    one_slice = (row["lot_id"] is None) != (row["pool_id"] is None)
    _change_rule(one_slice, "inventory_slice")
    position = snapshot.ref("positions", row, "position_id")
    posting = snapshot.ref("postings", row, "posting_id")
    allocation = snapshot.ref("inventory_allocations", row, "allocation_id")
    _change_rule(
        posting["position_id"] == row["position_id"]
        and posting["step_id"] == allocation["step_id"],
        "inventory_posting_step",
    )
    _change_rule(position["measurement_kind"] != "quantity", "quantity_no_lots")
    if row["lot_id"] is not None:
        lot = snapshot.ref("lots", row, "lot_id")
        _change_rule(lot["commodity_id"] == position["commodity_id"], "lot_commodity")
    else:
        pool = snapshot.ref("inventory_pools", row, "pool_id")
        _change_rule(pool["position_id"] == row["position_id"], "pool_position")


def validate_allocations(snapshot: Snapshot, by_allocation: Allocations) -> None:
    """Require the sources, targets, and conservation of each allocation kind."""
    realized = {
        (row["entity_id"], row["allocation_id"]) for row in snapshot.tables["disposals"]
    }
    for allocation in snapshot.tables["inventory_allocations"]:
        key = (allocation["entity_id"], allocation["allocation_id"])
        rows = by_allocation[key]
        sources = [r for r in rows if r["change_role"] == "source"]
        targets = [r for r in rows if r["change_role"] == "target"]
        kind = allocation["allocation_kind"]
        if kind == "transformation":
            _allocation_rule(
                len(sources) == 1
                and (
                    bool(targets)
                    or (
                        key in realized
                        and allocation["action_id"] is not None
                        and snapshot.ref("corporate_actions", allocation, "action_id")[
                            "action_kind"
                        ]
                        in {"split", "reverse_split"}
                    )
                ),
                "allocation_shape",
            )
        else:
            shape = (len(sources), len(targets))
            _allocation_rule(shape == _SHAPES[kind], "allocation_shape")
        if kind in {"acquisition", "opening"}:
            _allocation_rule(
                targets[0]["lot_id"] is not None
                and snapshot.ref("lots", targets[0], "lot_id")["parent_lot_id"] is None,
                "acquisition_root",
            )
        if kind in _MOVES:
            _move(snapshot, kind, rows, sources[0], targets[0])


def _move(
    snapshot: Snapshot, kind: str, rows: list[Row], source: Row, target: Row
) -> None:
    units = sum(required_number(r, "units_delta", "inventory_changes") for r in rows)
    _allocation_rule(units == 0, "allocation_units_conservation")
    if kind != "pool_entry":
        for component in (f"{name}_delta" for name in COMPONENTS):
            values = [number(r, component) for r in rows]
            _allocation_rule(
                all(v is None for v in values)
                or (
                    all(v is not None for v in values)
                    and sum(
                        required_number(r, component, "inventory_changes") for r in rows
                    )
                    == 0
                ),
                "allocation_component_conservation",
            )
    if kind == "transfer":
        _transfer(snapshot, source, target)
    elif kind == "pool_entry":
        _allocation_rule(
            source["lot_id"] is not None
            and target["pool_id"] is not None
            and source["position_id"] == target["position_id"],
            "pool_entry_shape",
        )
    else:
        pooled = source["pool_id"] is not None and target["pool_id"] is not None
        _allocation_rule(pooled, "pool_exit_shape")


def _transfer(snapshot: Snapshot, source: Row, target: Row) -> None:
    _allocation_rule(source["lot_id"] == target["lot_id"], "transfer_lineage")
    if source["pool_id"] is None:
        return
    left = snapshot.ref("inventory_pools", source, "pool_id")
    right = snapshot.ref("inventory_pools", target, "pool_id")
    _allocation_rule(
        left["book_commodity_id"] == right["book_commodity_id"]
        and snapshot.ref("positions", left, "position_id")["commodity_id"]
        == snapshot.ref("positions", right, "position_id")["commodity_id"]
        and (
            left["transfer_declaration_id"] is None
            or right["transfer_declaration_id"] is None
        ),
        "pool_transfer_custody",
    )


def validate_disposals(snapshot: Snapshot) -> None:
    """Pair every reduction with a consistent realized disposal."""
    rule = in_table("disposals")
    for disposal in snapshot.tables["disposals"]:
        allocation = snapshot.ref("inventory_allocations", disposal, "allocation_id")
        rule(
            allocation["allocation_kind"] in {"reduction", "transformation"},
            "disposal_allocation",
        )
        proceeds = ("proceeds_total_coefficient", "proceeds_commodity_id")
        together(disposal, proceeds, "disposals")
        rule(
            disposal["disposal_fees_total_coefficient"] is None
            or disposal["proceeds_commodity_id"] is not None,
            "disposal_fee_currency",
        )
    disposed = {
        (r["entity_id"], r["allocation_id"]) for r in snapshot.tables["disposals"]
    }
    for allocation in snapshot.tables["inventory_allocations"]:
        if allocation["allocation_kind"] == "reduction":
            key = (allocation["entity_id"], allocation["allocation_id"])
            _allocation_rule(key in disposed, "reduction_disposal")


def _key(row: Row) -> InventoryKey:
    return (row["entity_id"], row["position_id"], row["lot_id"], row["pool_id"])


def _add(left: Holding, right: Holding) -> Holding:
    return [
        None if a is None or b is None else a + b
        for a, b in zip(left, right, strict=True)
    ]


def replay_inventory(snapshot: Snapshot) -> None:
    """Require every step to draw only on inventory available to it."""
    state: dict[InventoryKey, Holding] = {}
    changes: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for row in snapshot.tables["inventory_changes"]:
        allocation = snapshot.ref("inventory_allocations", row, "allocation_id")
        changes[(row["entity_id"], allocation["step_id"])].append(row)
    for step in snapshot.tables["book_steps"]:
        if rows := changes.get((step["entity_id"], step["step_id"])):
            _replay_step(snapshot, rows, state)


def _held_units(state: dict[InventoryKey, Holding], key: InventoryKey) -> Fraction:
    units = state.get(key, _EMPTY)[0]
    return present(units, "required_value", "inventory_changes.units_delta")


def _step_inflows(
    snapshot: Snapshot, rows: list[Row]
) -> defaultdict[InventoryKey, Fraction]:
    """Units a step may consume because it also creates them."""
    inflows = defaultdict(Fraction)
    for row in rows:
        if row["change_role"] != "target":
            continue
        allocation = snapshot.ref("inventory_allocations", row, "allocation_id")
        kind = allocation["allocation_kind"]
        if kind in {"acquisition", "opening"} or (
            kind == "transfer"
            and row["pool_id"] is not None
            and snapshot.ref("inventory_pools", row, "pool_id")[
                "transfer_declaration_id"
            ]
            is not None
        ):
            units = required_number(row, "units_delta", "inventory_changes")
            inflows[_key(row)] += units
    return inflows


def _replay_step(
    snapshot: Snapshot, rows: list[Row], state: dict[InventoryKey, Holding]
) -> None:
    deltas: dict[InventoryKey, Holding] = {}
    removals: dict[InventoryKey, Fraction] = defaultdict(Fraction)
    inflows = _step_inflows(snapshot, rows)
    for row in rows:
        key = _key(row)
        units = required_number(row, "units_delta", "inventory_changes")
        change = [units, *(number(row, f"{name}_delta") for name in COMPONENTS)]
        if row["change_role"] == "source":
            allocation = snapshot.ref("inventory_allocations", row, "allocation_id")
            held = _held_units(state, key)
            if allocation["allocation_kind"] in {"pool_entry", "transfer"}:
                held += inflows[key]
            available = held != 0 and abs(units) <= abs(held)
            _change_rule(available, "inventory_source_available")
            removals[key] += units
            _change_rule(units == 0 or held * units < 0, "inventory_source_direction")
        deltas[key] = _add(deltas.get(key, _EMPTY), change)
    for key, removed in removals.items():
        _change_rule(
            abs(removed) <= abs(_held_units(state, key) + inflows[key]),
            "inventory_source_available",
        )
    for key, delta in deltas.items():
        updated = _add(state.get(key, _EMPTY), delta)
        if updated[0] == 0:
            closed = all(v is None or v == 0 for v in updated[1:])
            _change_rule(closed, "full_close_components")
            state.pop(key, None)
        else:
            _change_rule(
                key[2] is None
                or snapshot.indexes["positions"][(key[0], key[1])]["inventory_method"]
                != "pooled",
                "pool_step_remainder",
            )
            state[key] = updated
