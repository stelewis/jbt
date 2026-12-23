"""Assemble a deterministic ledger from validated rows."""

from typing import TYPE_CHECKING, cast

from jbt.artifacts.beancount import directives
from jbt.artifacts.beancount.events import Events, check_capacity
from jbt.artifacts.beancount.ledger import Ledger
from jbt.artifacts.beancount.policy import require
from jbt.artifacts.beancount.rows import string

if TYPE_CHECKING:
    from jbt.artifacts.beancount.policy import BeancountPolicy
    from jbt.artifacts.beancount.rows import Row, Tables

_OPTIONS = [
    'option "tolerance_multiplier" "0"',
    'option "inferred_tolerance_default" "*:0"',
    "",
]


def _book_order(ledger: Ledger) -> dict[str, int]:
    order: dict[str, int] = {}
    for step in ledger.rows("book_steps"):
        txn_id = string(step, "txn_id")
        require(txn_id not in order, "multi_step_transaction", txn_id)
        order[txn_id] = cast("int", step["sequence"])
    return order


def render_beancount(tables: Tables, *, policy: BeancountPolicy) -> str:
    """Render validated records or fail without changing economic choices."""
    ledger = Ledger(tables, policy)
    check_capacity(ledger)
    order = _book_order(ledger)

    def financial(row: Row) -> bool:
        return (
            row["event_state"] == "recognized"
            and row["event_kind"] != "note"
            and bool(ledger.related("postings", "txn_id", row["txn_id"]))
        )

    booked = [row for row in ledger.rows("transactions") if financial(row)]
    require(
        all(string(row, "txn_id") in order for row in booked),
        "book_order_required",
        policy.entity_id,
    )
    events = Events(ledger)
    blocks = [
        events.transaction(row)
        for row in sorted(booked, key=lambda row: order[string(row, "txn_id")])
    ]
    dates = [block.date for block in blocks]
    require(dates == sorted(dates), "date_policy_reorders_book", policy.entity_id)
    blocks.extend(directives.assertions(ledger))
    blocks.extend(directives.prices(ledger))
    blocks.extend(
        events.note(row)
        for row in ledger.rows("transactions")
        if row["event_state"] == "recognized" and not financial(row)
    )
    blocks.extend(directives.lifecycles(ledger))
    lines = list(_OPTIONS)
    for block in sorted(
        blocks,
        key=lambda item: (item.date, order.get(item.identity, -1), item.identity),
    ):
        lines.extend(["", *block.lines])
    return "\n".join(lines) + "\n"
