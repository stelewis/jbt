"""Financial events and notes, with selected lots and exact weights."""

from functools import reduce
from typing import TYPE_CHECKING

from jbt.artifacts.beancount.ledger import posting_kind
from jbt.artifacts.beancount.policy import reject, require
from jbt.artifacts.beancount.rows import (
    ZERO,
    Directive,
    absolute,
    decimal_text,
    equal,
    known_date,
    metadata,
    number,
    quoted,
    string,
)
from jbt.domain.numbers import BoundedRational

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from jbt.artifacts.beancount.ledger import Ledger
    from jbt.artifacts.beancount.rows import Row

_OPENING_ALLOCATIONS = {"acquisition", "opening", "transfer", "transformation"}
_ALLOCATIONS = _OPENING_ALLOCATIONS | {"reduction"}
_TRANSACTION_METADATA = (
    "entity_id",
    "txn_id",
    "event_kind",
    "tags",
    "links",
    "date_authorized",
    "date_traded",
    "date_posted",
    "date_settled",
    "date_value",
)


def check_capacity(ledger: Ledger) -> None:
    """Bound every account's gross accumulation before rendering."""
    recognized = {
        row["txn_id"]
        for row in ledger.rows("transactions")
        if row["event_state"] == "recognized" and row["event_kind"] != "note"
    }
    bounds: dict[tuple[str, str], BoundedRational] = {}
    for posting in ledger.rows("postings"):
        if posting["txn_id"] not in recognized or not ledger.renders(posting):
            continue
        key = (ledger.account(posting), string(posting, "commodity_id"))
        bounds[key] = bounds.get(key, ZERO).add(absolute(number(posting, "amount")))
    for (account, _), value in bounds.items():
        decimal_text(value, account)


class Events:
    """Render events in book order, preserving each open lot's unit cost."""

    def __init__(self, ledger: Ledger) -> None:
        """Start with no open lots."""
        self.ledger = ledger
        self.lot_units: dict[tuple[str, str], BoundedRational] = {}
        self.lot_costs: dict[tuple[str, str], BoundedRational] = {}

    def transaction(self, transaction: Row) -> Directive:
        """Render one recognized financial event."""
        ledger = self.ledger
        txn_id = string(transaction, "txn_id")
        legs = ledger.related("postings", "txn_id", txn_id)
        postings = sorted(
            (row for row in legs if ledger.renders(row)),
            key=lambda row: string(row, "posting_id"),
        )
        capitalized = sorted(
            string(row, "posting_id") for row in legs if not ledger.renders(row)
        )
        require(postings, "no_financial_postings", txn_id)
        dates = {ledger.posting_date(transaction, posting) for posting in postings}
        require(len(dates) == 1, "split_posting_dates_requires_clearing", txn_id)
        event_date = dates.pop()
        for posting in postings:
            kind = posting_kind(posting)
            ledger.check_lifetime(kind, string(posting, f"{kind}_id"), event_date)
            ledger.check_lifetime(
                "commodity", string(posting, "commodity_id"), event_date
            )
        flag = "!" if transaction["review_state"] == "unreviewed" else "*"
        lines = [
            (
                f"{event_date} {flag} "
                f"{quoted(transaction.get('payee') or '')} "
                f"{quoted(transaction.get('narration') or '')}"
            ),
            *metadata(transaction, _TRANSACTION_METADATA),
            *ledger.evidence("transactions", txn_id),
            *ledger.links(txn_id),
            *ledger.action(txn_id, event_date),
        ]
        if capitalized:
            lines.extend(
                metadata(
                    {"capitalized_fee_posting_ids": capitalized},
                    ("capitalized_fee_posting_ids",),
                )
            )
        for posting in postings:
            lines.extend(self._posting(posting))
        self._check_weights(postings, txn_id)
        return Directive(event_date, txn_id, lines)

    def note(self, transaction: Row) -> Directive:
        """Render an event without financial postings."""
        ledger = self.ledger
        identity = string(transaction, "txn_id")
        if transaction["event_kind"] == "corporate_action":
            when = ledger.event_date(transaction)
            return Directive(
                when,
                identity,
                [
                    f'{when} custom "jbt-corporate-action" {quoted(identity)}',
                    *metadata(transaction, ("entity_id", "txn_id", "event_kind")),
                    *ledger.action(identity, when),
                ],
            )
        account = ledger.policy.note_accounts.get(identity)
        if account not in {*ledger.accounts.values(), *ledger.categories.values()}:
            reject("note_account_required", identity)
        when = ledger.event_date(transaction)
        for kind, names in (
            ("position", ledger.accounts),
            ("category", ledger.categories),
        ):
            for target, path in names.items():
                if path == account:
                    ledger.check_lifetime(kind, target, when)
        return Directive(
            when,
            identity,
            [
                f"{when} note {account} {quoted(transaction.get('narration') or '')}",
                *metadata(transaction, ("entity_id", "txn_id", "event_kind")),
                *ledger.evidence("transactions", identity),
                *ledger.links(identity),
                *ledger.action(identity, when),
            ],
        )

    def _posting(self, posting: Row) -> list[str]:
        ledger = self.ledger
        posting_id = string(posting, "posting_id")
        amount = number(posting, "amount")
        symbol = ledger.symbols[string(posting, "commodity_id")]
        account = ledger.account(posting)
        weights = ledger.related("posting_weights", "posting_id", posting_id)
        currencies = {string(weight, "commodity_id") for weight in weights}
        require(len(currencies) <= 1, "multi_currency_weight", posting_id)
        weight = reduce(
            BoundedRational.add, (number(row, "amount") for row in weights), ZERO
        )
        priced = posting.get("price_per_unit_coefficient") is not None
        require(
            not priced or number(posting, "price_per_unit").numerator >= 0,
            "negative_price",
            posting_id,
        )
        changes = ledger.related("inventory_changes", "posting_id", posting_id)
        self._check_position(posting, changes)
        if changes:
            implicit_cost = not weights and all(
                ledger.allocations[string(change, "allocation_id")]["allocation_kind"]
                in {"transfer", "transformation"}
                for change in changes
            )
            lines = self._lot_postings(
                posting, changes, None if implicit_cost else weight, currencies
            )
        else:
            annotation = ""
            if not weights:
                require(not priced, "unrepresentable_weight", posting_id)
            elif currencies != {posting["commodity_id"]} or not equal(weight, amount):
                require(
                    currencies != {posting["commodity_id"]},
                    "same_currency_weight_mismatch",
                    posting_id,
                )
                require(
                    currencies and amount.numerator,
                    "unrepresentable_weight",
                    posting_id,
                )
                unit_price = weight.divide(amount)
                require(unit_price.numerator >= 0, "negative_price", posting_id)
                quote = ledger.symbols[next(iter(currencies))]
                annotation = f" @ {decimal_text(unit_price, posting_id)} {quote}"
            lines = [
                f"  {account} {decimal_text(amount, posting_id)} {symbol}{annotation}",
                *metadata(posting, ("posting_id", "posting_role", "step_id"), "    "),
                *ledger.action_effects([("posting", posting_id)]),
                *ledger.evidence("postings", posting_id, "    "),
            ]
        lines.extend(ledger.links(posting_id, "posting", "    "))
        return lines

    def _check_position(self, posting: Row, changes: Sequence[Row]) -> None:
        if posting.get("position_id") is None:
            return
        position = self.ledger.positions[string(posting, "position_id")]
        posting_id = string(posting, "posting_id")
        require(
            position["inventory_method"] != "pooled", "pooled_inventory", posting_id
        )
        require(
            position["measurement_kind"] != "cost" or changes,
            "missing_inventory_changes",
            posting_id,
        )

    def _lot_postings(
        self,
        posting: Row,
        changes: Sequence[Row],
        weight: BoundedRational | None,
        currencies: set[str],
    ) -> list[str]:
        # One lot posting per change, reductions first. A weight of None
        # means the posting carries its cost implicitly.
        ledger = self.ledger
        posting_id = string(posting, "posting_id")
        lines: list[str] = []
        total_units = total_cost = ZERO
        for change in sorted(
            changes,
            key=lambda row: (
                number(row, "units_delta").numerator >= 0,
                string(row, "change_id"),
            ),
        ):
            require(change["pool_id"] is None, "pooled_inventory", posting_id)
            allocation = ledger.allocations[string(change, "allocation_id")]
            kind = string(allocation, "allocation_kind")
            require(kind in _ALLOCATIONS, "inventory_transformation", posting_id)
            lot = ledger.lots[string(change, "lot_id")]
            units = number(change, "units_delta")
            cost = number(change, "principal_delta").add(
                number(change, "capitalized_fee_delta")
            )
            require(units.numerator, "zero_unit_cost_change", posting_id)
            unit_cost = cost.divide(units)
            require(unit_cost.numerator >= 0, "negative_cost", posting_id)
            self._change_lot(change, units, unit_cost, kind)
            commodity = string(lot, "book_commodity_id")
            require(
                weight is None or currencies == {commodity},
                "inventory_weight_currency",
                posting_id,
            )
            total_units = total_units.add(units)
            total_cost = total_cost.add(cost)
            decimal_text(cost, posting_id)
            label = quoted(string(lot, "lot_id"))
            annotation = (
                f"{{{decimal_text(unit_cost, posting_id)} {ledger.symbols[commodity]}, "
                f"{known_date(lot, 'acquisition_date')}, {label}}}"
            )
            lines.extend(
                [
                    (
                        f"  {ledger.account(posting)} "
                        f"{decimal_text(units, posting_id)} "
                        f"{ledger.symbols[string(posting, 'commodity_id')]} "
                        f"{annotation}"
                    ),
                    *metadata(
                        posting, ("posting_id", "posting_role", "step_id"), "    "
                    ),
                    *metadata(change, ("change_id", "allocation_id", "lot_id"), "    "),
                    *ledger.action_effects(
                        [
                            ("posting", posting_id),
                            ("inventory_change", string(change, "change_id")),
                            ("inventory_allocation", string(change, "allocation_id")),
                        ]
                    ),
                    *ledger.evidence("postings", posting_id, "    "),
                ]
            )
        if not equal(total_units, number(posting, "amount")) or (
            weight is not None and not equal(total_cost, weight)
        ):
            reject("inventory_weight_mismatch", posting_id)
        return lines

    def _change_lot(
        self,
        change: Row,
        units: BoundedRational,
        unit_cost: BoundedRational,
        kind: str,
    ) -> None:
        key = (string(change, "position_id"), string(change, "lot_id"))
        previous = self.lot_units.get(key, ZERO)
        require(
            previous.numerator or kind in _OPENING_ALLOCATIONS,
            "lot_unit_cost_changed",
            key[1],
        )
        require(
            not previous.numerator or equal(unit_cost, self.lot_costs[key]),
            "lot_unit_cost_changed",
            key[1],
        )
        remaining = previous.add(units)
        require(previous.numerator * remaining.numerator >= 0, "lot_overdrawn", key[1])
        if remaining.numerator:
            self.lot_units[key] = remaining
            self.lot_costs[key] = unit_cost
        else:
            self.lot_units.pop(key, None)
            self.lot_costs.pop(key, None)

    def _weights(
        self, postings: Sequence[Row]
    ) -> Iterator[tuple[str, BoundedRational]]:
        ledger = self.ledger
        ids = {row["posting_id"] for row in postings}
        for weight in ledger.rows("posting_weights"):
            if weight["posting_id"] in ids:
                yield string(weight, "commodity_id"), number(weight, "amount")
        for posting in postings:
            identity = posting["posting_id"]
            if ledger.related("posting_weights", "posting_id", identity):
                continue
            changes = ledger.related("inventory_changes", "posting_id", identity)
            if not changes:
                yield string(posting, "commodity_id"), number(posting, "amount")
            for change in changes:
                lot = ledger.lots[string(change, "lot_id")]
                yield (
                    string(lot, "book_commodity_id"),
                    number(change, "principal_delta").add(
                        number(change, "capitalized_fee_delta")
                    ),
                )

    def _check_weights(self, postings: Sequence[Row], txn_id: str) -> None:
        # Exact integer admission protects Beancount's 28-digit Decimal sums,
        # including cancellation after large intermediate values.
        ledger = self.ledger
        totals: dict[str, BoundedRational] = {}
        gross: dict[str, BoundedRational] = {}
        for currency, amount in self._weights(postings):
            totals[currency] = totals.get(currency, ZERO).add(amount)
            gross[currency] = gross.get(currency, ZERO).add(absolute(amount))
        if any(value.numerator for value in totals.values()):
            split = any(
                action["action_kind"] in {"split", "reverse_split"}
                for action in ledger.related("corporate_actions", "txn_id", txn_id)
            )
            if split and any(
                posting["position_id"] is not None
                and ledger.positions[string(posting, "position_id")]["measurement_kind"]
                == "quantity"
                for posting in postings
            ):
                reject("quantity_split_requires_cost", txn_id)
            reject("unbalanced_weights", txn_id)
        for value in gross.values():
            decimal_text(value, txn_id)
