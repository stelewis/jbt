"""Direct Beancount ledger renderer consuming typed BuildResult."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta
from typing import TYPE_CHECKING

from beancount import loader

from jbt.app.config import (
    DEFAULT_OPENING_CATEGORY,
    DEFAULT_RESULT_CATEGORY,
    DEFAULT_TRANSFER_CATEGORY,
)
from jbt.app.documents import (
    AccountTarget,
    EntityTarget,
    ProjectedDocument,
    TransactionTarget,
)
from jbt.app.extract import active_balance_points
from jbt.domain.errors import ArithmeticDomainError, NumericLimitError
from jbt.domain.inventory import FeeTreatment, PostingRole
from jbt.domain.numbers import ExactDecimal, format_decimal
from jbt.domain.quantity import EventState, LegKind, absolute
from jbt.model.booking.policy import Pool
from jbt.model.events import Event, EventKind, Leg

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.app.build import BuildResult
    from jbt.app.config import ProjectConfig
    from jbt.model.booking.records import BookChange

_OPTIONS = (
    'option "tolerance_multiplier" "0"',
    'option "inferred_tolerance_default" "*:0"',
)
_ACCOUNT_RE = re.compile(
    r"^(?:Assets|Liabilities|Equity|Income|Expenses)(?::[A-Z0-9][A-Za-z0-9-]*)+$",
    re.ASCII,
)
_COMMODITY_RE = re.compile(r"^[A-Z](?:[A-Z0-9'._-]{0,22}[A-Z0-9])?$", re.ASCII)
_TAG_RE = re.compile(r"^[A-Za-z0-9\-_/.]+$", re.ASCII)


class BeancountRenderError(ValueError):
    """Raised when a booked result cannot be represented faithfully in Beancount."""


def _quote(text: str) -> str:
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )
    return f'"{escaped}"'


def _validate_account(path: str) -> str:
    if _ACCOUNT_RE.fullmatch(path) is None:
        message = f"invalid Beancount account path {path!r}"
        raise BeancountRenderError(message)
    return path


def _validate_commodity(symbol: str) -> str:
    if _COMMODITY_RE.fullmatch(symbol) is None:
        message = f"invalid Beancount commodity symbol {symbol!r}"
        raise BeancountRenderError(message)
    return symbol


def _validate_tag(tag: str) -> str:
    if _TAG_RE.fullmatch(tag) is None:
        message = f"invalid Beancount tag {tag!r}"
        raise BeancountRenderError(message)
    return tag


class _LedgerNames:
    def __init__(self, config: ProjectConfig) -> None:
        self.accounts = config.account_map()
        self.instruments = config.instrument_map()
        self.categories = config.category_map()
        self.paths: dict[str, set[str]] = defaultdict(set)
        self.used_categories: set[str] = set()
        self.used_commodities: set[str] = set()

    def symbol(self, commodity: str) -> str:
        inst = self.instruments.get(commodity)
        raw = inst.beancount if inst and inst.beancount else commodity.upper()
        symbol = _validate_commodity(raw)
        self.used_commodities.add(symbol)
        return symbol

    def account(self, key: str, commodity: str | None) -> str:
        acc = self.accounts.get(key)
        if acc is None:
            message = f"unmapped account {key!r} for Beancount output"
            raise BeancountRenderError(message)
        path = acc.beancount
        if commodity is not None and acc.beancount_holdings:
            path = acc.beancount_holdings.get(commodity, path)
        if not path:
            message = f"accounts.{key}.beancount is required for Beancount output"
            raise BeancountRenderError(message)
        self.paths[key].add(_validate_account(path))
        return path

    def category(self, key: str) -> str:
        cat = self.categories.get(key)
        path = cat.beancount if cat else None
        if not path:
            path = _DEFAULT_PATHS.get(key)
        if not path:
            message = f"categories.{key}.beancount is required for Beancount output"
            raise BeancountRenderError(message)
        self.used_categories.add(_validate_account(path))
        return path


_DEFAULT_PATHS = {
    DEFAULT_OPENING_CATEGORY: "Equity:Opening-Balances",
    DEFAULT_RESULT_CATEGORY: "Income:Capital-Gains",
    DEFAULT_TRANSFER_CATEGORY: "Assets:Transfers:In-Transit",
}


def _exact_unit_cost(total_cost: ExactDecimal, units: ExactDecimal) -> ExactDecimal:
    try:
        return (
            absolute(total_cost)
            .rational()
            .divide(absolute(units).rational())
            .exact_decimal()
        )
    except (ArithmeticDomainError, NumericLimitError) as exc:
        message = (
            f"non-terminating unit cost ({format_decimal(total_cost)} / "
            f"{format_decimal(absolute(units))}): {exc}"
        )
        raise BeancountRenderError(message) from None


def _lot_total_cost(change: BookChange) -> ExactDecimal:
    principal = change.components.principal
    cap_fees = change.components.capitalized_fee
    if principal is None or cap_fees is None:
        message = f"unknown carrying cost for {change.position.value}"
        raise BeancountRenderError(message)
    return principal.rational().add(cap_fees.rational()).exact_decimal()


def _render_cost_posting(
    names: _LedgerNames,
    account_path: str,
    symbol: str,
    changes: list[BookChange],
) -> list[str]:
    lines: list[str] = []
    for change in changes:
        if isinstance(change.asset, Pool):
            message = (
                f"pooled inventory ({change.asset.identity.value}) cannot be "
                "represented in Beancount"
            )
            raise BeancountRenderError(message)
        lot = change.asset
        slice_cost = _lot_total_cost(change)
        unit_cost = _exact_unit_cost(slice_cost, change.units)
        ccy = names.symbol(lot.currency.value)
        cost_parts = [f"{format_decimal(unit_cost)} {ccy}"]
        if lot.acquired is not None:
            cost_parts.append(lot.acquired.isoformat())
        spec = ", ".join(cost_parts)
        lines.append(
            f"  {account_path}  {format_decimal(change.units)} {symbol} {{{spec}}}"
        )
    return lines


def _render_event(
    names: _LedgerNames,
    event: Event,
    changes_by_posting: dict[str, list[BookChange]],
    capitalized_postings: set[str],
    txn_documents: tuple[str, ...],
) -> list[str]:
    payee = f" {_quote(event.payee)}" if event.payee else ""
    narration = _quote(event.narration or event.description or "")
    tags = "".join(f" #{_validate_tag(tag)}" for tag in event.tags)
    header = f"{event.when.isoformat()} *{payee} {narration}{tags}"
    lines = [header, f"  txn_id: {_quote(event.identity.value)}"]
    if len(txn_documents) == 1:
        lines.append(f"  document: {_quote(txn_documents[0])}")
    else:
        for idx, doc_path in enumerate(txn_documents, start=1):
            lines.append(f"  document-{idx}: {_quote(doc_path)}")

    opening_cost_commodities: set[str] = set()
    for leg in event.legs:
        posting_id = event.leg_id(leg).value
        if posting_id in capitalized_postings:
            continue
        if (
            event.kind == EventKind.OPENING
            and leg.kind == LegKind.BOUNDARY
            and leg.commodity.value in opening_cost_commodities
        ):
            continue

        leg_changes = changes_by_posting.get(posting_id, [])
        if (
            event.kind == EventKind.CORPORATE_ACTION
            and leg.kind == LegKind.POSITION
            and leg.role == PostingRole.PRINCIPAL
            and not leg_changes
        ):
            message = (
                f"quantity-only corporate action ({event.identity.value}) "
                "cannot be represented as a balanced Beancount transaction"
            )
            raise BeancountRenderError(message)

        lines.extend(_render_leg(names, leg, leg_changes))
        if event.kind == EventKind.OPENING and leg_changes:
            opening_cost_commodities.add(leg.commodity.value)
    return lines


def _render_leg(
    names: _LedgerNames,
    leg: Leg,
    changes: list[BookChange],
) -> list[str]:
    sym = names.symbol(leg.commodity.value)
    if leg.kind == LegKind.POSITION:
        if leg.account is None:
            message = f"position leg {leg.key.value!r} has no account"
            raise BeancountRenderError(message)
        path = names.account(leg.account.value, leg.commodity.value)
        if changes:
            return _render_cost_posting(names, path, sym, changes)
        return [f"  {path}  {format_decimal(leg.amount)} {sym}"]

    if leg.category is None:
        message = f"unclassified posting ({leg.key.value}); assign a category first"
        raise BeancountRenderError(message)
    cat_path = names.category(leg.category.value)
    return [f"  {cat_path}  {format_decimal(leg.amount)} {sym}"]


_BEFORE_EVENTS = -1
_AFTER_EVENTS = 1_000_000


def _balance_blocks(
    result: BuildResult,
    names: _LedgerNames,
) -> list[tuple[date, int, str, list[str]]]:
    blocks: list[tuple[date, int, str, list[str]]] = []
    for point in active_balance_points(names.accounts, result.balances, result.as_of):
        bal_date = point.boundary
        path = names.account(point.account, point.commodity)
        sym = names.symbol(point.commodity)
        amt = format_decimal(point.amount)
        blocks.append(
            (
                bal_date,
                _BEFORE_EVENTS,
                f"bal:{path}:{sym}",
                [f"{bal_date.isoformat()} balance {path}  {amt} {sym}"],
            )
        )
    return blocks


def _directive_blocks(
    result: BuildResult,
    names: _LedgerNames,
) -> list[tuple[date, int, str, list[str]]]:
    blocks = _balance_blocks(result, names)

    for price in result.prices:
        if result.as_of is not None and price.when > result.as_of:
            continue
        sym = names.symbol(price.commodity)
        quote = names.symbol(price.quote_commodity)
        rate = format_decimal(price.rate)
        blocks.append(
            (
                price.when,
                _BEFORE_EVENTS,
                f"price:{sym}:{quote}",
                [f"{price.when.isoformat()} price {sym}  {rate} {quote}"],
            )
        )

    for acc in result.config.accounts:
        if acc.closed is None or result.as_of is None or acc.closed > result.as_of:
            continue
        close_date = acc.closed + timedelta(days=1)
        blocks.extend(
            (
                close_date,
                _AFTER_EVENTS,
                f"close:{path}",
                [f"{close_date.isoformat()} close {path}"],
            )
            for path in names.paths.get(acc.key, ())
        )
    return blocks


def _document_blocks(
    names: _LedgerNames,
    links: tuple[ProjectedDocument, ...],
) -> list[tuple[date, int, str, list[str]]]:
    blocks: list[tuple[date, int, str, list[str]]] = []
    for link in links:
        if isinstance(link.target, AccountTarget):
            path = names.account(link.target.account, None)
            line = (
                f"{link.doc.when.isoformat()} document {path} "
                f"{_quote(link.projected_path)}"
            )
            blocks.append(
                (
                    link.doc.when,
                    _AFTER_EVENTS,
                    f"doc:{link.doc.id}:{path}",
                    [line],
                )
            )
        elif isinstance(link.target, EntityTarget):
            line = (
                f'{link.doc.when.isoformat()} custom "document" '
                f"{_quote(link.projected_path)}"
            )
            blocks.append(
                (
                    link.doc.when,
                    _AFTER_EVENTS,
                    f"doc:{link.doc.id}:entity",
                    [line],
                )
            )
    return blocks


def validate_beancount_file(path: Path) -> None:
    """Validate a staged Beancount ledger file on disk, including document paths."""
    _, errors, _ = loader.load_file(str(path))
    if errors:
        details = "; ".join(str(err) for err in errors[:3])
        message = f"beancount validation failed: {details}"
        raise BeancountRenderError(message)


def render_beancount(result: BuildResult, links: tuple[ProjectedDocument, ...]) -> str:
    """Render ledger text for validation alongside the staged documents."""
    if not result.ok:
        message = "cannot render Beancount for a build with blocking errors"
        raise BeancountRenderError(message)

    names = _LedgerNames(result.config)
    step_order = result.book.ordering.event_sequence()
    changes_by_posting: dict[str, list[BookChange]] = defaultdict(list)
    for change in result.book.changes:
        changes_by_posting[change.posting.value].append(change)
    capitalized_postings = {
        fee.posting.value
        for fee in result.book.fees
        if fee.treatment == FeeTreatment.CAPITALIZED and fee.posting is not None
    }

    start = result.config.beancount_start
    if start is not None:
        links = tuple(link for link in links if link.doc.when >= start)
    txn_docs: dict[str, list[str]] = defaultdict(list)
    for link in links:
        if isinstance(link.target, TransactionTarget):
            txn_docs[link.target.txn_id].append(link.projected_path)

    blocks: list[tuple[date, int, str, list[str]]] = [
        (
            event.when,
            step_order.get(event.identity.value, 0),
            event.identity.value,
            _render_event(
                names,
                event,
                changes_by_posting,
                capitalized_postings,
                tuple(txn_docs.get(event.identity.value, ())),
            ),
        )
        for event in result.book.resolution.events
        if event.state == EventState.RECOGNIZED and event.kind != EventKind.NOTE
    ]
    documents = _document_blocks(names, links)
    blocks.extend(_directive_blocks(result, names))
    earliest = min((b[0] for b in blocks), default=result.as_of)
    for link in links:
        if isinstance(link.target, AccountTarget) and (
            earliest is None or link.doc.when < earliest
        ):
            earliest = link.doc.when
    blocks.extend(documents)
    if earliest is None:
        return "\n".join(_OPTIONS) + "\n"
    open_date = min(start, earliest) if start is not None else earliest
    used_accounts = names.used_categories.union(*names.paths.values())

    lines: list[str] = [*_OPTIONS, ""]
    lines.extend(
        f"{open_date.isoformat()} commodity {sym}"
        for sym in sorted(names.used_commodities)
    )
    lines.extend(
        f"{open_date.isoformat()} open {path}" for path in sorted(used_accounts)
    )
    for _, _, _, block_lines in sorted(blocks, key=lambda b: (b[0], b[1], b[2])):
        lines.append("")
        lines.extend(block_lines)
    return "\n".join(lines) + "\n"
