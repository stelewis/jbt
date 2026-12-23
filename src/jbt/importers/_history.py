"""Keyless account history shared by brokerage CSV exports."""

import csv
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from io import StringIO
from typing import TYPE_CHECKING

from jbt.domain.canonical import digest_record
from jbt.domain.quantity import EventState
from jbt.extraction import ExtractionError
from jbt.observations.model import (
    Extraction,
    MovementInterval,
    Record,
    Section,
    SectionRef,
    StatedTime,
    StatusMapping,
    Transaction,
    civil_date,
    ledger_dates,
)
from jbt.observations.wire import encode_extraction

if TYPE_CHECKING:
    from collections.abc import Iterable

    from jbt.domain.time import SourceTimeObservation
    from jbt.extraction import ExtractionContext
    from jbt.observations.model import DateRole, Leg

_STATUS = "history-row"


@dataclass(frozen=True, slots=True)
class HistoryRow:
    """One exported activity row with its parsed movements."""

    account: str
    locator: str
    traded: date
    raw_date: str
    settled: date | None
    description: str
    currency: str
    legs: tuple[Leg, ...]


def csv_rows(data: bytes, code: str) -> list[tuple[int, list[str]]]:
    """Return nonblank rows with their last physical line numbers."""
    try:
        reader = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        return [(reader.line_num, row) for row in reader if any(row)]
    except UnicodeError, csv.Error:
        raise ExtractionError(code, "History") from None


def _record(section: SectionRef, row: HistoryRow) -> Record:
    times: dict[DateRole, SourceTimeObservation] = {"traded": civil_date(row.traded)}
    if row.settled is not None:
        times["settled"] = civil_date(row.settled)
    return Record(
        section=section,
        locator=row.locator,
        event="transaction",
        payload=Transaction(
            ledger_dates(times), times, row.description, None, _STATUS, row.legs
        ),
    )


def _section(ref: SectionRef, institution: str, rows: list[HistoryRow]) -> Section:
    first = min(rows, key=lambda row: (row.traded, row.raw_date))
    last = max(rows, key=lambda row: (row.traded, row.raw_date))
    observed = MovementInterval(
        "observed-activity",
        "traded",
        StatedTime(first.raw_date, civil_date(first.traded)),
        StatedTime(last.raw_date, civil_date(last.traded + timedelta(days=1))),
        "partial",
        tuple(row.locator for row in rows),
    )
    return Section(
        ref=ref,
        source_class="rolling",
        input_kind="brokerage_statement",
        institution=institution,
        stated_currency=None,
        cash_currencies=frozenset(row.currency for row in rows),
        evidence=(observed,),
    )


def keyless_history(
    context: ExtractionContext,
    provider: str,
    institution: str,
    rows: Iterable[HistoryRow],
) -> dict:
    """Keep row occurrences and observed bounds, never claim coverage."""
    accounts: dict[str, SectionRef] = {}
    members: dict[SectionRef, list[HistoryRow]] = defaultdict(list)
    records = []
    for row in rows:
        if row.account not in accounts:
            accounts[row.account] = SectionRef(
                f"{provider}-account:"
                + digest_record(
                    f"{provider}-history-section", (("account", row.account),)
                ),
                row.account,
            )
        section = accounts[row.account]
        members[section].append(row)
        records.append(_record(section, row))
    return encode_extraction(
        context,
        Extraction(
            (
                StatusMapping(
                    "source.status", _STATUS, "transaction", EventState.RECOGNIZED
                ),
            ),
            tuple(
                _section(section, institution, items)
                for section, items in members.items()
            ),
            tuple(records),
        ),
    )
