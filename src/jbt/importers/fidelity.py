"""Observations from Fidelity's web account history CSV."""

# ruff: noqa: EM101

import re
from typing import TYPE_CHECKING

from jbt.domain.errors import NumericLimitError
from jbt.domain.inventory import PostingRole
from jbt.domain.quantity import negate, total
from jbt.extraction import CONTRACT_VERSION, ExtractionContext, ExtractionError
from jbt.importers._history import HistoryRow, csv_rows, keyless_history
from jbt.importers._parsing import calendar_date, exact_decimal, total_components
from jbt.observations.model import Leg

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.numbers import ExactDecimal
    from jbt.observations.model import Component, ComponentKind, Extraction

_HEADER = [
    "Run Date",
    "Account",
    "Account Number",
    "Action",
    "Symbol",
    "Description",
    "Type",
    "Exchange Quantity",
    "Exchange Currency",
    "Currency",
    "Price",
    "Quantity",
    "Exchange Rate",
    "Commission",
    "Fees",
    "Accrued Interest",
    "Amount",
    "Settlement Date",
]
_ROW_LIMIT = 500
_CHARGES: tuple[tuple[str, ComponentKind], ...] = (
    ("Commission", "commission"),
    ("Fees", "fee"),
)
_DATES = {r"[0-9]{2}/[0-9]{2}/[0-9]{4}": "%m/%d/%Y"}
_CREDITS = ("DIVIDEND RECEIVED", "INTEREST EARNED", "DIRECT DEPOSIT")
_DEBITS = ("DIRECT DEBIT", "ELECTRONIC FUNDS TRANSFER PAID")


def _rows(data: bytes) -> list[tuple[int, dict[str, str]]]:
    rows = csv_rows(data, "fidelity_csv")
    if not rows or rows[0][1] != _HEADER:
        raise ExtractionError("fidelity_history_header", "History")
    if len(rows[-1][1]) == 1 and rows[-1][1][0].startswith("Date downloaded "):
        rows.pop()
    if not 1 <= len(rows) - 1 <= _ROW_LIMIT:
        raise ExtractionError("fidelity_history_row_count", "History")
    result = []
    for line, cells in rows[1:]:
        row = cells
        if len(row) == len(_HEADER) + 1 and row[-1] == "":
            row = row[:-1]
        if len(row) != len(_HEADER):
            raise ExtractionError("fidelity_history_columns", f"history:{line}")
        result.append((line, dict(zip(_HEADER, row, strict=True))))
    return result


def _number(row: dict[str, str], field: str, locator: str) -> ExactDecimal:
    value = row[field].strip()
    if not value and field not in {"Amount", "Price"}:
        value = "0"
    return exact_decimal(value, "fidelity_decimal", f"{locator}/{field}")


def _components(
    row: dict[str, str], locator: str, cash: ExactDecimal, *, buy: bool
) -> tuple[Component, ...]:
    charges = [(kind, _number(row, field, locator)) for field, kind in _CHARGES]
    if any(value.coefficient.startswith("-") for _, value in charges):
        raise ExtractionError("fidelity_charge_sign", locator)
    try:
        gross = total((cash, *(value for _, value in charges)))
    except NumericLimitError:
        raise ExtractionError("fidelity_trade_amount", locator) from None
    if gross.coefficient == "0" or gross.coefficient.startswith("-") != buy:
        raise ExtractionError("fidelity_trade_amount", locator)
    return total_components(
        row["Currency"],
        ("principal", "principal", negate(gross) if buy else gross),
        *((kind, kind, value) for kind, value in charges),
    )


def _legs(row: dict[str, str], locator: str) -> tuple[Leg, ...]:
    action = row["Action"].strip().upper()
    short = action.startswith(("YOU SOLD SHORT SALE ", "YOU BOUGHT SHORT COVER "))
    valid_type = (
        row["Currency"] == "USD" and row["Type"] in {"Short", "Margin"}
        if short
        else row["Type"] == "Cash"
    )
    if (
        re.fullmatch(r"[A-Z]{3}", row["Currency"]) is None
        or not valid_type
        or row["Exchange Currency"].strip()
        or any(
            _number(row, field, locator).coefficient != "0"
            for field in ("Exchange Quantity", "Exchange Rate", "Accrued Interest")
        )
    ):
        raise ExtractionError("fidelity_currency_or_account_type", locator)
    cash = _number(row, "Amount", locator)
    units = _number(row, "Quantity", locator)
    account = row["Account Number"]
    movement = Leg("cash", PostingRole.CASH, account, row["Currency"], cash)
    if action.startswith(("YOU BOUGHT ", "YOU SOLD ")):
        buy = action.startswith("YOU BOUGHT ")
        symbol = row["Symbol"].strip()
        price = _number(row, "Price", locator)
        if (
            re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,5}(?::[A-Z]{2})?", symbol) is None
            or (short and ":" in symbol)
            or units.coefficient == "0"
            or units.coefficient.startswith("-") == buy
            or price.coefficient == "0"
            or price.coefficient.startswith("-")
            or re.search(r"\b(?:CANCEL(?:LED)?|CORRECTION|AS OF)\b", action)
            or (not short and re.search(r"\b(?:SHORT|COVER)\b", action))
        ):
            raise ExtractionError("fidelity_trade_shape", locator)
        security = Leg(
            "principal",
            PostingRole.PRINCIPAL,
            account,
            f"ticker:{symbol}",
            units,
            symbol=symbol,
            position_key="short" if short else None,
            components=_components(row, locator, cash, buy=buy),
        )
        return movement, security
    credit = any(action == kind or action.startswith(f"{kind} ") for kind in _CREDITS)
    debit = any(action == kind or action.startswith(f"{kind} ") for kind in _DEBITS)
    if (
        not (credit or debit)
        or cash.coefficient == "0"
        or cash.coefficient.startswith("-") != debit
        or any(
            _number(row, field, locator).coefficient != "0"
            for field in ("Quantity", "Commission", "Fees")
        )
    ):
        raise ExtractionError("fidelity_action_unsupported", locator)
    return (movement,)


def _day(raw: str, location: str) -> date:
    return calendar_date(raw, _DATES, "fidelity_date", location)


def _activity(line: int, row: dict[str, str]) -> HistoryRow:
    locator = f"history:{line}"
    account = row["Account Number"]
    if re.fullmatch(r"[A-Z0-9]{1,16}", account) is None:
        raise ExtractionError("fidelity_account_identifier", locator)
    raw_day = row["Run Date"].strip()
    traded = _day(raw_day, f"{locator}/Run Date")
    settlement = row["Settlement Date"].strip()
    legs = _legs(row, locator)
    return HistoryRow(
        account,
        locator,
        traded,
        raw_day,
        _day(settlement, f"{locator}/Settlement Date") if settlement else None,
        row["Action"],
        row["Currency"],
        legs,
    )


class FidelityHistoryImporter:
    """Translate account history without assigning cross-download identities."""

    contract_version = CONTRACT_VERSION
    profile = "fidelity-history"
    profile_version = 3
    maximum_bytes = 1_048_576

    def extract(self, data: bytes, context: ExtractionContext) -> Extraction:
        """Return account-scoped activity and its observed date bounds."""
        _ = context
        return keyless_history(
            "fidelity",
            "Fidelity",
            (_activity(line, row) for line, row in _rows(data)),
        )


importer = FidelityHistoryImporter()
