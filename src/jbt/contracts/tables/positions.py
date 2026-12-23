"""Position and pool identity, and lot and category lineage."""

from typing import TYPE_CHECKING

from jbt.contracts.declarations import decode_declaration
from jbt.contracts.primitives import require
from jbt.contracts.tables.snapshot import Snapshot, in_table
from jbt.domain.identity import child_id, successor_lot_id, transit_pool_id
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey

if TYPE_CHECKING:
    from jbt.contracts.catalog import Row

_position_rule = in_table("positions")
_pool_rule = in_table("inventory_pools")
_lot_rule = in_table("lots")
_opening_rule = in_table("opening_lots")


def validate_positions(snapshot: Snapshot) -> None:
    """Bind positions, pools, and lots to their declared identities."""
    for row in snapshot.tables["positions"]:
        declaration = snapshot.ref("declarations", row, "declaration_id")
        _position_rule(
            declaration["declaration_kind"] == "position"
            and row["position_id"]
            == decode_declaration(declaration["payload_json"])["position_id"],
            "position_identity",
        )
        is_property = row["position_kind"] == "property"
        _position_rule(
            (row["counterparty_id"] is None) == is_property, "position_counterparty"
        )
        quantity = row["measurement_kind"] == "quantity"
        _position_rule(
            quantity == (row["inventory_method"] == "quantity"), "quantity_inventory"
        )
    for row in snapshot.tables["inventory_pools"]:
        _pool(snapshot, row)
    for row in snapshot.tables["lots"]:
        _lot_origin(snapshot, row)
    for row in snapshot.tables["opening_lots"]:
        lot = snapshot.ref("lots", row, "lot_id")
        _opening_rule(lot["origin_posting_id"] is not None, "opening_root")
        posting = snapshot.ref("postings", lot, "origin_posting_id")
        event = snapshot.ref("transactions", posting, "txn_id")
        _opening_rule(
            event["event_kind"] == "opening" and event["event_state"] == "recognized",
            "opening_event",
        )


def _pool(snapshot: Snapshot, row: Row) -> None:
    position = snapshot.ref("positions", row, "position_id")
    declaration = snapshot.declaration(
        row, "declaration_id", "pool", "pool_identity", "inventory_pools"
    )
    policy = decode_declaration(declaration["payload_json"])
    expected = policy["pool_id"]
    if row["transfer_declaration_id"] is not None:
        transfer = snapshot.declaration(
            row,
            "transfer_declaration_id",
            "transfer",
            "pool_transfer_declaration",
            "inventory_pools",
        )
        expected = transit_pool_id(
            EntityId(row["entity_id"]),
            SemanticKey(expected),
            SemanticKey(transfer["declaration_key"]),
        ).value
    _pool_rule(
        row["pool_id"] == expected
        and row["position_id"] == policy["position_id"]
        and row["book_commodity_id"] == policy["book_commodity_id"]
        and (row["transfer_declaration_id"] is not None)
        == (position["purpose"] == "in_transit"),
        "pool_identity",
    )
    _pool_rule(
        position["measurement_kind"] == "cost"
        and position["inventory_method"] == "pooled",
        "pool_position",
    )


def _lot_origin(snapshot: Snapshot, row: Row) -> None:
    rooted = row["parent_lot_id"] is None
    _lot_rule((row["origin_posting_id"] is None) != rooted, "lot_root_or_branch")
    if not rooted:
        parent = snapshot.ref("lots", row, "parent_lot_id")
        _lot_rule(
            row["acquisition_date"] == parent["acquisition_date"]
            and row["book_commodity_id"] == parent["book_commodity_id"],
            "lot_lineage_continuity",
        )
    else:
        posting = snapshot.ref("postings", row, "origin_posting_id")
        _lot_rule(
            posting["step_id"] == row["creation_step_id"]
            and posting["commodity_id"] == row["commodity_id"],
            "lot_origin",
        )


def validate_lineage(snapshot: Snapshot) -> None:
    """Reject cyclic lot or category ancestry."""
    for table, id_field, parent_field in (
        ("lots", "lot_id", "parent_lot_id"),
        ("categories", "category_id", "parent_category_id"),
    ):
        for row in snapshot.tables[table]:
            seen = {row[id_field]}
            current = row
            while current[parent_field] is not None:
                parent = snapshot.ref(table, current, parent_field)
                require(parent[id_field] not in seen, "lineage_cycle", table)
                if table == "categories":
                    same_type = parent["category_type"] == row["category_type"]
                    require(same_type, "category_parent_type", table)
                seen.add(parent[id_field])
                current = parent


def validate_lot_identities(snapshot: Snapshot) -> None:
    """Require each lot ID to derive from its origin or its parent."""
    for row in snapshot.tables["lots"]:
        entity = EntityId(row["entity_id"])
        output = SemanticKey(row["origin_key"])
        if row["origin_posting_id"] is not None:
            leg = RecordId(entity, RecordKind.LEG, row["origin_posting_id"])
            canonical = child_id(leg, RecordKind.LOT, output)
        else:
            step = snapshot.ref("book_steps", row, "creation_step_id")
            canonical = successor_lot_id(
                RecordId(entity, RecordKind.LOT, row["parent_lot_id"]),
                RecordId(entity, RecordKind.EVENT, step["txn_id"]),
                output,
            )
        _lot_rule(row["lot_id"] == canonical.value, "lot_identity")
