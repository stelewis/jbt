"""Direct Beancount ledger renderer consuming typed BuildResult."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, timedelta
from typing import TYPE_CHECKING

from beancount import loader
from beancount.ops.documents import DocumentError as BeancountDocumentError

from jbt.app.config import (
    DEFAULT_OPENING_CATEGORY,
    DEFAULT_RESULT_CATEGORY,
    DEFAULT_TRANSFER_CATEGORY,
    AccountKind,
)
from jbt.app.documents import (
    AccountTarget,
    EntityTarget,
    ProjectedDocument,
    TransactionTarget,
    plan_document_paths,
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


def _symbol(result: BuildResult, commodity: str) -> str:
    inst = result.config.instrument_map().get(commodity)
    raw = inst.beancount if inst is not None and inst.beancount else commodity.upper()
    return _validate_commodity(raw)


def _account_path(result: BuildResult, account_key: str, commodity: str) -> str:
    acc = result.config.account_map().get(account_key)
    if acc is None:
        message = f"unmapped account {account_key!r} for Beancount output"
        raise BeancountRenderError(message)
    if acc.beancount_holdings and commodity in acc.beancount_holdings:
        return _validate_account(acc.beancount_holdings[commodity])
    if acc.beancount:
        return _validate_account(acc.beancount)
    message = f"accounts.{account_key}.beancount is required for Beancount output"
    raise BeancountRenderError(message)


def _category_path(result: BuildResult, category_key: str) -> str:
    cat = result.config.category_map().get(category_key)
    if cat is not None and cat.beancount:
        return _validate_account(cat.beancount)
    if category_key == DEFAULT_OPENING_CATEGORY:
        return "Equity:Opening-Balances"
    if category_key == DEFAULT_RESULT_CATEGORY:
        return "Income:Capital-Gains"
    if category_key == DEFAULT_TRANSFER_CATEGORY:
        return "Assets:Transfers:In-Transit"
    message = f"categories.{category_key}.beancount is required for Beancount output"
    raise BeancountRenderError(message)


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
    if principal is None:
        message = f"unknown principal basis for {change.position.value}"
        raise BeancountRenderError(message)
    if cap_fees is None:
        return principal
    return principal.rational().add(cap_fees.rational()).exact_decimal()


def _render_cost_posting(
    result: BuildResult,
    account_path: str,
    symbol: str,
    changes: list[BookChange],
) -> tuple[list[str], tuple[ExactDecimal, str] | None]:
    lines: list[str] = []
    total_cost_sum: ExactDecimal | None = None
    cost_ccy: str | None = None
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
        ccy = _symbol(result, lot.currency.value)
        cost_parts = [f"{format_decimal(unit_cost)} {ccy}"]
        if lot.acquired is not None:
            cost_parts.append(lot.acquired.isoformat())
        spec = ", ".join(cost_parts)
        lines.append(
            f"  {account_path}  {format_decimal(change.units)} {symbol} {{{spec}}}"
        )
        cost_ccy = ccy
        total_cost_sum = (
            slice_cost
            if total_cost_sum is None
            else total_cost_sum.rational().add(slice_cost.rational()).exact_decimal()
        )
    if total_cost_sum is not None and cost_ccy is not None:
        return lines, (total_cost_sum, cost_ccy)
    return lines, None


def _render_event(
    result: BuildResult,
    event: Event,
    changes_by_posting: dict[str, list[BookChange]],
    capitalized_postings: set[str],
    used_accounts: set[str],
    used_commodities: set[str],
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

        posting_lines, cost_info = _render_leg(
            result,
            leg,
            leg_changes,
            used_accounts,
            used_commodities,
        )
        lines.extend(posting_lines)
        if event.kind == EventKind.OPENING and cost_info is not None:
            opening_cost_commodities.add(leg.commodity.value)
    return lines


def _render_leg(
    result: BuildResult,
    leg: Leg,
    changes: list[BookChange],
    used_accounts: set[str],
    used_commodities: set[str],
) -> tuple[list[str], tuple[ExactDecimal, str] | None]:
    sym = _symbol(result, leg.commodity.value)
    used_commodities.add(sym)
    if leg.kind == LegKind.POSITION:
        if leg.account is None:
            message = f"position leg {leg.key.value!r} has no account"
            raise BeancountRenderError(message)
        path = _account_path(result, leg.account.value, leg.commodity.value)
        used_accounts.add(path)
        if changes:
            return _render_cost_posting(result, path, sym, changes)
        return [f"  {path}  {format_decimal(leg.amount)} {sym}"], None

    if leg.category is None:
        message = f"unclassified posting ({leg.key.value}); assign a category first"
        raise BeancountRenderError(message)
    cat_path = _category_path(result, leg.category.value)
    used_accounts.add(cat_path)
    return [f"  {cat_path}  {format_decimal(leg.amount)} {sym}"], None


_BEFORE_EVENTS = -1
_AFTER_EVENTS = 1_000_000


def _balance_blocks(
    result: BuildResult,
    used_accounts: set[str],
    used_commodities: set[str],
) -> list[tuple[date, int, str, list[str]]]:
    blocks: list[tuple[date, int, str, list[str]]] = []
    for point in active_balance_points(result.config, result.balances, result.as_of):
        bal_date = point.boundary
        path = _account_path(result, point.account, point.commodity)
        sym = _symbol(result, point.commodity)
        amt = format_decimal(point.amount)
        used_accounts.add(path)
        used_commodities.add(sym)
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
    used_accounts: set[str],
    used_commodities: set[str],
) -> list[tuple[date, int, str, list[str]]]:
    blocks = _balance_blocks(result, used_accounts, used_commodities)

    for price in result.prices:
        if result.as_of is not None and price.when > result.as_of:
            continue
        sym = _symbol(result, price.commodity)
        quote = _symbol(result, price.quote_commodity)
        used_commodities.update((sym, quote))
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
        candidate_commodities = list(acc.all_currencies)
        if acc.kind == AccountKind.BROKERAGE:
            candidate_commodities.extend(inst.key for inst in result.config.instruments)
        closed_paths = sorted(
            {
                path
                for comm in candidate_commodities
                if (path := _account_path(result, acc.key, comm)) in used_accounts
            }
        )
        blocks.extend(
            (
                close_date,
                _AFTER_EVENTS,
                f"close:{path}",
                [f"{close_date.isoformat()} close {path}"],
            )
            for path in closed_paths
        )
    return blocks


def _account_primary_path(result: BuildResult, account_key: str) -> str:
    acc = result.config.account_map().get(account_key)
    if acc is None:
        message = f"unmapped account {account_key!r} for Beancount output"
        raise BeancountRenderError(message)
    if acc.beancount:
        return _validate_account(acc.beancount)
    message = f"accounts.{account_key}.beancount is required for Beancount output"
    raise BeancountRenderError(message)


def _document_blocks(
    result: BuildResult,
    links: tuple[ProjectedDocument, ...],
    used_accounts: set[str],
    open_date: date,
) -> list[tuple[date, int, str, list[str]]]:
    blocks: list[tuple[date, int, str, list[str]]] = []
    start = result.config.beancount_start
    for link in links:
        if start is not None and link.doc.when < start:
            continue
        if isinstance(link.target, AccountTarget):
            path = _account_primary_path(result, link.target.account)
            used_accounts.add(path)
            if link.doc.when >= open_date:
                line = (
                    f"{link.doc.when.isoformat()} document {path} "
                    f"{_quote(link.projected_path)}"
                )
            else:
                line = (
                    f'{link.doc.when.isoformat()} custom "document" '
                    f"{_quote(path)} {_quote(link.projected_path)}"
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


def render_beancount(result: BuildResult, *, validate: bool = True) -> str:
    """Render a booked BuildResult to Beancount text and optionally validate it."""
    if not result.ok:
        message = "cannot render Beancount for a build with blocking errors"
        raise BeancountRenderError(message)

    step_order = {
        step.event.value: seq
        for seq, step in enumerate(result.book.ordering.steps, start=1)
    }
    changes_by_posting: dict[str, list[BookChange]] = defaultdict(list)
    for change in result.book.changes:
        changes_by_posting[change.posting.value].append(change)
    capitalized_postings = {
        fee.posting.value
        for fee in result.book.fees
        if fee.treatment == FeeTreatment.CAPITALIZED and fee.posting is not None
    }

    doc_plan = plan_document_paths(result.sources, result.documents)
    start = result.config.beancount_start
    txn_docs: dict[str, list[str]] = defaultdict(list)
    for link in doc_plan.document_links:
        if start is not None and link.doc.when < start:
            continue
        if isinstance(link.target, TransactionTarget):
            txn_docs[link.target.txn_id].append(link.projected_path)

    events = sorted(
        (
            e
            for e in result.book.resolution.events
            if e.state == EventState.RECOGNIZED and e.kind != EventKind.NOTE
        ),
        key=lambda e: (e.when, step_order.get(e.identity.value, 0), e.identity.value),
    )

    used_accounts: set[str] = set()
    used_commodities: set[str] = set()
    blocks: list[tuple[date, int, str, list[str]]] = [
        (
            event.when,
            step_order.get(event.identity.value, 0),
            event.identity.value,
            _render_event(
                result,
                event,
                changes_by_posting,
                capitalized_postings,
                used_accounts,
                used_commodities,
                tuple(txn_docs.get(event.identity.value, ())),
            ),
        )
        for event in events
    ]
    blocks.extend(_directive_blocks(result, used_accounts, used_commodities))

    doc_dates = [
        link.doc.when
        for link in doc_plan.document_links
        if (start is None or link.doc.when >= start)
        and isinstance(link.target, AccountTarget)
    ]
    earliest = min((*(b[0] for b in blocks), *doc_dates), default=result.as_of)
    if earliest is None:
        return "\n".join(_OPTIONS) + "\n"
    open_date = (
        min(result.config.beancount_start, earliest)
        if result.config.beancount_start is not None
        else earliest
    )
    blocks.extend(
        _document_blocks(result, doc_plan.document_links, used_accounts, open_date)
    )

    lines: list[str] = [*_OPTIONS, ""]
    lines.extend(
        f"{open_date.isoformat()} commodity {sym}" for sym in sorted(used_commodities)
    )
    lines.extend(
        f"{open_date.isoformat()} open {path}" for path in sorted(used_accounts)
    )
    for _, _, _, block_lines in sorted(blocks, key=lambda b: (b[0], b[1], b[2])):
        lines.append("")
        lines.extend(block_lines)
    text = "\n".join(lines) + "\n"

    if validate:
        _, errors, _ = loader.load_string(text)
        # In-memory validation has no staged out/documents/ directory; on-disk
        # document path existence is verified by validate_beancount_file.
        non_doc_errors = [
            err for err in errors if not isinstance(err, BeancountDocumentError)
        ]
        if non_doc_errors:
            details = "; ".join(str(err) for err in non_doc_errors[:3])
            message = f"beancount validation failed: {details}"
            raise BeancountRenderError(message)
    return text
