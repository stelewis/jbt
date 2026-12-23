"""Event participation in booking: order, postings, and conserved weights."""

from collections import defaultdict
from fractions import Fraction
from typing import TYPE_CHECKING

from jbt.contracts.primitives import require, require_date_overrides
from jbt.contracts.tables.sequences import validate_step_dependencies
from jbt.contracts.tables.snapshot import (
    Snapshot,
    in_table,
    required_number,
    together,
)

if TYPE_CHECKING:
    from jbt.contracts.catalog import Row

_posting_rule = in_table("postings")
_weight_rule = in_table("posting_weights")


def _contiguous(snapshot: Snapshot, table: str, field: str, *groups: str) -> None:
    for rows in snapshot.grouped(table, *groups).values():
        ordinals = sorted(row[field] for row in rows)
        require(ordinals == list(range(len(rows))), "contiguous_order", table)


def validate_participation(snapshot: Snapshot) -> None:
    """Require that exactly the recognized financial events take part in booking."""
    _contiguous(snapshot, "postings", "posting_index", "txn_id")
    _contiguous(snapshot, "book_steps", "sequence")
    _contiguous(snapshot, "corporate_action_effects", "effect_index", "action_id")
    for step in snapshot.tables["book_steps"]:
        event = snapshot.ref("transactions", step, "txn_id")
        require(
            event["event_state"] == "recognized" and event["event_kind"] != "note",
            "recognized_steps",
            "book_steps",
        )
    validate_step_dependencies(snapshot)
    for row in snapshot.tables["postings"]:
        _posting(snapshot, row)
    totals = defaultdict(Fraction)
    for weight in snapshot.tables["posting_weights"]:
        posting = snapshot.ref("postings", weight, "posting_id")
        _weight_rule(posting["step_id"] is not None, "inactive_determination")
        key = (weight["entity_id"], posting["txn_id"], weight["commodity_id"])
        totals[key] += required_number(weight, "amount", "posting_weights")
    _weight_rule(all(total == 0 for total in totals.values()), "weight_conservation")


def _posting(snapshot: Snapshot, row: Row) -> None:
    event = snapshot.ref("transactions", row, "txn_id")
    _posting_rule(event["event_kind"] != "note", "note_financial_leg")
    recognized = event["event_state"] == "recognized"
    booked = row["step_id"] is not None
    _posting_rule(booked == recognized, "posting_participation")
    if recognized:
        step = snapshot.ref("book_steps", row, "step_id")
        _posting_rule(step["txn_id"] == row["txn_id"], "posting_step_event")
    if row["leg_kind"] == "position":
        _posting_rule(
            row["position_id"] is not None
            and row["account_id"] is not None
            and row["category_id"] is None,
            "position_leg",
        )
        position = snapshot.ref("positions", row, "position_id")
        _posting_rule(
            position["account_id"] == row["account_id"]
            and position["commodity_id"] == row["commodity_id"],
            "position_leg_identity",
        )
    else:
        boundary = row["position_id"] is None and row["account_id"] is None
        _posting_rule(boundary, "boundary_leg")
    require_date_overrides(row, "postings")
    together(row, ("price_per_unit_coefficient", "price_commodity_id"), "postings")
    rate = (
        "fx_rate_as_stated_coefficient",
        "fx_base_commodity_id",
        "fx_quote_commodity_id",
    )
    together(row, rate, "postings")
    _posting_rule(
        row["original_amount_coefficient"] is None
        or row["original_commodity_id"] is not None,
        "original_amount_commodity",
    )
