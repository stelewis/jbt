"""Analytical Parquet table writer consuming typed BuildResult."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

import pyarrow as pa
import pyarrow.parquet as pq

from jbt.app.documents import plan_document_paths
from jbt.domain.inventory import OperationKind
from jbt.domain.numbers import ExactDecimal, format_decimal
from jbt.domain.time import DATE_ROLES, TimeRole
from jbt.model.booking.policy import Pool
from jbt.model.events import event_dates

if TYPE_CHECKING:
    from jbt.app.build import BuildResult
    from jbt.model.booking.records import BookChange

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
    step_order = {
        step.event.value: seq
        for seq, step in enumerate(result.book.ordering.steps, start=1)
    }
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


def _postings_table(result: BuildResult) -> pa.Table:
    entity = result.config.entity.value
    weight_by_posting = {w.posting.value: w for w in result.book.weights}
    rows = []
    for event in result.book.resolution.events:
        for leg in event.legs:
            pid = event.leg_id(leg).value
            weight = weight_by_posting.get(pid)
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
                    "weight_amount": _dec(weight.amount) if weight else None,
                    "weight_commodity": weight.commodity.value if weight else None,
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


def _lots_table(result: BuildResult) -> pa.Table:
    entity = result.config.entity.value
    posting_to_txn = {
        event.leg_id(leg).value: (
            event.identity.value,
            leg.account.value if leg.account else None,
            leg.commodity.value,
        )
        for event in result.book.resolution.events
        for leg in event.legs
    }
    rows = []
    for change in result.book.changes:
        txn_id, acc_id, comm_id = posting_to_txn.get(
            change.posting.value, (None, None, None)
        )
        is_pool = isinstance(change.asset, Pool)
        lot_id = change.asset.identity.value
        rows.append(
            {
                "entity_id": entity,
                "lot_id": lot_id,
                "txn_id": txn_id,
                "posting_id": change.posting.value,
                "position_id": change.position.value,
                "account_id": acc_id,
                "commodity_id": comm_id,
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


def _retained_action_components(
    changes: tuple[BookChange, ...],
) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    principal_by_alloc: dict[str, Decimal] = {}
    fees_by_alloc: dict[str, Decimal] = {}
    for ch in changes:
        if ch.kind != OperationKind.ACTION or ch.units.rational().numerator <= 0:
            continue
        alloc = ch.allocation.value
        if (principal := _dec(ch.components.principal)) is not None:
            principal_by_alloc[alloc] = (
                principal_by_alloc.get(alloc, Decimal(0)) + principal
            )
        if (fee := _dec(ch.components.capitalized_fee)) is not None:
            fees_by_alloc[alloc] = fees_by_alloc.get(alloc, Decimal(0)) + fee
    return principal_by_alloc, fees_by_alloc


def _disposals_table(result: BuildResult) -> pa.Table:
    entity = result.config.entity.value
    posting_info = {
        event.leg_id(leg).value: (
            event.identity.value,
            event.when,
            leg.account.value if leg.account else None,
            leg.commodity.value,
        )
        for event in result.book.resolution.events
        for leg in event.legs
    }
    retained_principal_by_alloc, retained_fees_by_alloc = _retained_action_components(
        result.book.changes
    )

    rows = []
    for disposal in result.book.disposals:
        change = disposal.change
        txn_id, disposed_date, acc_id, comm_id = posting_info.get(
            change.posting.value, (None, None, None, None)
        )
        is_pool = isinstance(change.asset, Pool)
        raw_principal = _dec(change.components.principal)
        raw_fees = _dec(change.components.capitalized_fee)
        # Corporate-action disposals reference the full predecessor change;
        # subtract retained successor components in the same allocation.
        alloc = change.allocation.value
        ret_principal = retained_principal_by_alloc.get(alloc, Decimal(0))
        ret_fees = retained_fees_by_alloc.get(alloc, Decimal(0))
        cost_principal = (
            abs(raw_principal) - ret_principal if raw_principal is not None else None
        )
        cost_fees = abs(raw_fees) - ret_fees if raw_fees is not None else None
        cost_total = (
            cost_principal + cost_fees
            if cost_principal is not None and cost_fees is not None
            else None
        )
        proceeds = _dec(disposal.proceeds.amount)
        disp_fees = _dec(disposal.fees)
        same_currency = disposal.proceeds.commodity == change.asset.currency
        book_gain = (
            proceeds - cost_total - disp_fees
            if same_currency
            and proceeds is not None
            and cost_total is not None
            and disp_fees is not None
            else None
        )
        units_dec = _dec(change.units)
        rows.append(
            {
                "entity_id": entity,
                "disposal_id": disposal.identity.value,
                "txn_id": txn_id,
                "posting_id": change.posting.value,
                "lot_id": change.asset.identity.value,
                "position_id": change.position.value,
                "account_id": acc_id,
                "commodity_id": comm_id,
                "currency": change.asset.currency.value,
                "acquired_date": None if is_pool else change.asset.acquired,
                "disposed_date": disposed_date,
                "units": abs(units_dec) if units_dec is not None else None,
                "cost_principal": cost_principal,
                "cost_fees": cost_fees,
                "cost_total": cost_total,
                "proceeds": proceeds,
                "proceeds_currency": disposal.proceeds.commodity.value,
                "disposal_fees": disp_fees,
                "book_gain": book_gain,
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
        if b.within_horizon(result.as_of)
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
        if p.when <= result.as_of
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


def _documents_table(result: BuildResult) -> pa.Table:
    entity = result.config.entity.value
    plan = plan_document_paths(result.sources, result.documents)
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
        for link in plan.document_links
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


def render_parquet_tables(result: BuildResult) -> dict[str, bytes]:
    """Serialize the 9 analytical tables directly from BuildResult."""
    tables = {
        "tables/accounts.parquet": _accounts_table(result),
        "tables/instruments.parquet": _instruments_table(result),
        "tables/transactions.parquet": _transactions_table(result),
        "tables/postings.parquet": _postings_table(result),
        "tables/lots.parquet": _lots_table(result),
        "tables/disposals.parquet": _disposals_table(result),
        "tables/balances.parquet": _balances_table(result),
        "tables/prices.parquet": _prices_table(result),
        "tables/documents.parquet": _documents_table(result),
    }
    return {path: _encode_table(table) for path, table in tables.items()}
