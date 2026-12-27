"""Analytical Parquet table writer consuming typed BuildResult."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

import pyarrow as pa
import pyarrow.parquet as pq

from jbt.domain.numbers import ExactDecimal, format_decimal
from jbt.domain.quantity import absolute, total
from jbt.domain.time import DATE_ROLES, TimeRole
from jbt.model.booking.policy import Pool
from jbt.model.events import event_dates

if TYPE_CHECKING:
    from jbt.app.build import BuildResult
    from jbt.app.documents import ProjectedDocument
    from jbt.model.booking.records import Disposal, Weight
    from jbt.model.events import Event, Leg

    type Postings = dict[str, tuple[Event, Leg]]

_DEC_PRECISION = 38
_DEC_SCALE = 10
_DEC = pa.decimal128(_DEC_PRECISION, _DEC_SCALE)


class ParquetRenderError(ValueError):
    """Raised when a value cannot be represented losslessly in Parquet."""


def _dec(value: ExactDecimal | None) -> Decimal | None:
    if value is None:
        return None
    if value.scale > _DEC_SCALE:
        message = (
            f"decimal {format_decimal(value)} exceeds Parquet DECIMAL("
            f"{_DEC_PRECISION}, {_DEC_SCALE}) scale limit"
        )
        raise ParquetRenderError(message)
    int_digits = max(0, len(value.coefficient.removeprefix("-")) - value.scale)
    if int_digits > _DEC_PRECISION - _DEC_SCALE:
        message = (
            f"decimal {format_decimal(value)} exceeds Parquet DECIMAL("
            f"{_DEC_PRECISION}, {_DEC_SCALE}) precision limit"
        )
        raise ParquetRenderError(message)
    return Decimal(format_decimal(value))


def _encode_table(table: pa.Table) -> bytes:
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink, compression="zstd")
    return sink.getvalue().to_pybytes()


def _accounts_table(result: BuildResult) -> pa.Table:
    entity = result.config.entity.value
    rows = [
        {
            "entity_id": entity,
            "account_id": acc.key,
            "name": acc.name,
            "kind": acc.kind.value,
            "currency": acc.currency,
            "basis": acc.basis.value,
            "timezone": acc.timezone,
            "beancount_path": acc.beancount,
        }
        for acc in result.config.accounts
    ]
    schema = pa.schema(
        [
            ("entity_id", pa.string()),
            ("account_id", pa.string()),
            ("name", pa.string()),
            ("kind", pa.string()),
            ("currency", pa.string()),
            ("basis", pa.string()),
            ("timezone", pa.string()),
            ("beancount_path", pa.string()),
        ]
    )
    return pa.Table.from_pylist(rows, schema=schema)


def _instruments_table(result: BuildResult) -> pa.Table:
    entity = result.config.entity.value
    rows = [
        {
            "entity_id": entity,
            "instrument_id": inst.key,
            "name": inst.name,
            "kind": inst.kind,
            "measurement": inst.measurement.value,
            "method": inst.method.value,
            "inventory": inst.inventory.value,
        }
        for inst in result.config.instruments
    ]
    schema = pa.schema(
        [
            ("entity_id", pa.string()),
            ("instrument_id", pa.string()),
            ("name", pa.string()),
            ("kind", pa.string()),
            ("measurement", pa.string()),
            ("method", pa.string()),
            ("inventory", pa.string()),
        ]
    )
    return pa.Table.from_pylist(rows, schema=schema)


def _transactions_table(result: BuildResult) -> pa.Table:
    entity = result.config.entity.value
    step_order = result.book.ordering.event_sequence()
    posted_idx = DATE_ROLES.index(TimeRole.POSTED)
    traded_idx = DATE_ROLES.index(TimeRole.TRADED)
    rows = []
    for event in result.book.resolution.events:
        dates = event_dates(event)
        rows.append(
            {
                "entity_id": entity,
                "txn_id": event.identity.value,
                "date": event.when,
                "date_posted": dates[posted_idx],
                "date_traded": dates[traded_idx],
                "kind": event.kind.value,
                "state": event.state.value,
                "payee": event.payee,
                "narration": event.narration,
                "description": event.description,
                "sequence": step_order.get(event.identity.value),
                "source_record_id": (
                    event.selected_source.value
                    if event.selected_source is not None
                    else None
                ),
            }
        )
    schema = pa.schema(
        [
            ("entity_id", pa.string()),
            ("txn_id", pa.string()),
            ("date", pa.date32()),
            ("date_posted", pa.date32()),
            ("date_traded", pa.date32()),
            ("kind", pa.string()),
            ("state", pa.string()),
            ("payee", pa.string()),
            ("narration", pa.string()),
            ("description", pa.string()),
            ("sequence", pa.int64()),
            ("source_record_id", pa.string()),
        ]
    )
    return pa.Table.from_pylist(rows, schema=schema)


def _index_postings(events: tuple[Event, ...]) -> Postings:
    postings: Postings = {}
    for event in events:
        for leg in event.legs:
            pid = event.leg_id(leg).value
            if pid in postings:
                message = (
                    f"duplicate posting {pid} in transaction {event.identity.value}"
                )
                raise ParquetRenderError(message)
            postings[pid] = event, leg
    return postings


def _inventory_posting(postings: Postings, pid: str) -> tuple[Event, Leg]:
    try:
        return postings[pid]
    except KeyError:
        message = f"inventory change refers to missing posting {pid}"
        raise ParquetRenderError(message) from None


def _posting_weights(
    weights: tuple[Weight, ...],
) -> dict[str, tuple[ExactDecimal, str]]:
    amounts: dict[str, tuple[ExactDecimal, str]] = {}
    for weight in weights:
        pid = weight.posting.value
        currency = weight.commodity.value
        amount = weight.amount
        if pid in amounts:
            prior, prior_currency = amounts[pid]
            if currency != prior_currency:
                message = (
                    f"posting {pid} has mixed weight currencies "
                    f"{prior_currency} and {currency}"
                )
                raise ParquetRenderError(message)
            amount = total((prior, amount))
        amounts[pid] = amount, currency
    return amounts


def _postings_table(result: BuildResult, postings: Postings) -> pa.Table:
    entity = result.config.entity.value
    weight_by_posting = _posting_weights(result.book.weights)
    rows = []
    for pid, (event, leg) in postings.items():
        amount, currency = weight_by_posting.get(pid, (None, None))
        rows.append(
            {
                "entity_id": entity,
                "txn_id": event.identity.value,
                "posting_id": pid,
                "leg_key": leg.key.value,
                "kind": leg.kind.value,
                "role": leg.role.value,
                "account_id": leg.account.value if leg.account else None,
                "position_id": leg.position.value if leg.position else None,
                "category_id": leg.category.value if leg.category else None,
                "commodity_id": leg.commodity.value,
                "amount": _dec(leg.amount),
                "amount_scale": leg.amount.scale,
                "weight_amount": _dec(amount),
                "weight_commodity": currency,
            }
        )
    schema = pa.schema(
        [
            ("entity_id", pa.string()),
            ("txn_id", pa.string()),
            ("posting_id", pa.string()),
            ("leg_key", pa.string()),
            ("kind", pa.string()),
            ("role", pa.string()),
            ("account_id", pa.string()),
            ("position_id", pa.string()),
            ("category_id", pa.string()),
            ("commodity_id", pa.string()),
            ("amount", _DEC),
            ("amount_scale", pa.int32()),
            ("weight_amount", _DEC),
            ("weight_commodity", pa.string()),
        ]
    )
    return pa.Table.from_pylist(rows, schema=schema)


def _lots_table(result: BuildResult, postings: Postings) -> pa.Table:
    entity = result.config.entity.value
    rows = []
    for change in result.book.changes:
        event, leg = _inventory_posting(postings, change.posting.value)
        is_pool = isinstance(change.asset, Pool)
        lot_id = change.asset.identity.value
        rows.append(
            {
                "entity_id": entity,
                "lot_id": lot_id,
                "txn_id": event.identity.value,
                "posting_id": change.posting.value,
                "position_id": change.position.value,
                "account_id": leg.account.value if leg.account else None,
                "commodity_id": leg.commodity.value,
                "currency": change.asset.currency.value,
                "acquired_date": None if is_pool else change.asset.acquired,
                "origin": None if is_pool else change.asset.origin.value,
                "broker_lot": None if is_pool else change.asset.broker_lot,
                "operation": change.kind.value,
                "units": _dec(change.units),
                "principal": _dec(change.components.principal),
                "capitalized_fees": _dec(change.components.capitalized_fee),
                "inventory_kind": "pooled" if is_pool else "individual",
            }
        )
    schema = pa.schema(
        [
            ("entity_id", pa.string()),
            ("lot_id", pa.string()),
            ("txn_id", pa.string()),
            ("posting_id", pa.string()),
            ("position_id", pa.string()),
            ("account_id", pa.string()),
            ("commodity_id", pa.string()),
            ("currency", pa.string()),
            ("acquired_date", pa.date32()),
            ("origin", pa.string()),
            ("broker_lot", pa.string()),
            ("operation", pa.string()),
            ("units", _DEC),
            ("principal", _DEC),
            ("capitalized_fees", _DEC),
            ("inventory_kind", pa.string()),
        ]
    )
    return pa.Table.from_pylist(rows, schema=schema)


def _disposals_table(disposals: tuple[Disposal, ...], postings: Postings) -> pa.Table:
    rows = []
    for disposal in disposals:
        change = disposal.change
        event, leg = _inventory_posting(postings, change.posting.value)
        is_pool = isinstance(change.asset, Pool)
        cost_total, book_gain = disposal.cost_and_gain()
        rows.append(
            {
                "entity_id": disposal.identity.entity.value,
                "disposal_id": disposal.identity.value,
                "txn_id": event.identity.value,
                "posting_id": change.posting.value,
                "lot_id": change.asset.identity.value,
                "position_id": change.position.value,
                "account_id": leg.account.value if leg.account else None,
                "commodity_id": leg.commodity.value,
                "currency": change.asset.currency.value,
                "acquired_date": None if is_pool else change.asset.acquired,
                "disposed_date": event.when,
                "units": _dec(absolute(change.units)),
                "cost_principal": _dec(disposal.cost_principal),
                "cost_fees": _dec(disposal.cost_fees),
                "cost_total": _dec(cost_total),
                "proceeds": _dec(disposal.proceeds.amount),
                "proceeds_currency": disposal.proceeds.commodity.value,
                "disposal_fees": _dec(disposal.fees),
                "book_gain": _dec(book_gain),
            }
        )
    schema = pa.schema(
        [
            ("entity_id", pa.string()),
            ("disposal_id", pa.string()),
            ("txn_id", pa.string()),
            ("posting_id", pa.string()),
            ("lot_id", pa.string()),
            ("position_id", pa.string()),
            ("account_id", pa.string()),
            ("commodity_id", pa.string()),
            ("currency", pa.string()),
            ("acquired_date", pa.date32()),
            ("disposed_date", pa.date32()),
            ("units", _DEC),
            ("cost_principal", _DEC),
            ("cost_fees", _DEC),
            ("cost_total", _DEC),
            ("proceeds", _DEC),
            ("proceeds_currency", pa.string()),
            ("disposal_fees", _DEC),
            ("book_gain", _DEC),
        ]
    )
    return pa.Table.from_pylist(rows, schema=schema)


def _balances_table(result: BuildResult) -> pa.Table:
    entity = result.config.entity.value
    rows = [
        {
            "entity_id": entity,
            "source_ref": b.source_ref,
            "account_id": b.account,
            "commodity_id": b.commodity,
            "date": b.when,
            "basis": b.basis.value,
            "kind": b.kind.value,
            "amount": _dec(b.amount),
            "is_midnight": b.is_midnight,
        }
        for b in result.balances
        if result.as_of is None or b.within_horizon(result.as_of)
    ]
    schema = pa.schema(
        [
            ("entity_id", pa.string()),
            ("source_ref", pa.string()),
            ("account_id", pa.string()),
            ("commodity_id", pa.string()),
            ("date", pa.date32()),
            ("basis", pa.string()),
            ("kind", pa.string()),
            ("amount", _DEC),
            ("is_midnight", pa.bool_()),
        ]
    )
    return pa.Table.from_pylist(rows, schema=schema)


def _prices_table(result: BuildResult) -> pa.Table:
    entity = result.config.entity.value
    rows = [
        {
            "entity_id": entity,
            "source_ref": p.source_ref,
            "date": p.when,
            "commodity_id": p.commodity,
            "quote_commodity_id": p.quote_commodity,
            "rate": _dec(p.rate),
        }
        for p in result.prices
        if result.as_of is None or p.when <= result.as_of
    ]
    schema = pa.schema(
        [
            ("entity_id", pa.string()),
            ("source_ref", pa.string()),
            ("date", pa.date32()),
            ("commodity_id", pa.string()),
            ("quote_commodity_id", pa.string()),
            ("rate", _DEC),
        ]
    )
    return pa.Table.from_pylist(rows, schema=schema)


def _documents_table(
    result: BuildResult, links: tuple[ProjectedDocument, ...]
) -> pa.Table:
    entity = result.config.entity.value
    rows = [
        {
            "entity_id": entity,
            "doc_id": link.doc.id,
            "sha256": link.doc.sha256,
            "kind": link.doc.kind.value,
            "doc_date": link.doc.when,
            "period_start": link.doc.period.start if link.doc.period else None,
            "period_end": link.doc.period.end if link.doc.period else None,
            "slug": link.doc.slug,
            "target_type": link.target_type.value,
            "target_id": link.target_id,
            "projected_path": link.projected_path,
            "original_name": link.doc.original_name,
        }
        for link in links
    ]
    schema = pa.schema(
        [
            ("entity_id", pa.string()),
            ("doc_id", pa.string()),
            ("sha256", pa.string()),
            ("kind", pa.string()),
            ("doc_date", pa.date32()),
            ("period_start", pa.date32()),
            ("period_end", pa.date32()),
            ("slug", pa.string()),
            ("target_type", pa.string()),
            ("target_id", pa.string()),
            ("projected_path", pa.string()),
            ("original_name", pa.string()),
        ]
    )
    return pa.Table.from_pylist(rows, schema=schema)


def render_parquet_tables(
    result: BuildResult, links: tuple[ProjectedDocument, ...]
) -> dict[str, bytes]:
    """Encode one Arrow table at a time, retaining only publication bytes."""
    postings = _index_postings(result.book.resolution.events)
    return {
        "tables/accounts.parquet": _encode_table(_accounts_table(result)),
        "tables/instruments.parquet": _encode_table(_instruments_table(result)),
        "tables/transactions.parquet": _encode_table(_transactions_table(result)),
        "tables/postings.parquet": _encode_table(_postings_table(result, postings)),
        "tables/lots.parquet": _encode_table(_lots_table(result, postings)),
        "tables/disposals.parquet": _encode_table(
            _disposals_table(result.book.disposals, postings)
        ),
        "tables/balances.parquet": _encode_table(_balances_table(result)),
        "tables/prices.parquet": _encode_table(_prices_table(result)),
        "tables/documents.parquet": _encode_table(_documents_table(result, links)),
    }
