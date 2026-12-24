"""Vanguard US brokerage transaction history CSV."""

# ruff: noqa: EM101

import re
from typing import TYPE_CHECKING

from jbt.domain.errors import NumericLimitError
from jbt.domain.inventory import PostingRole
from jbt.domain.quantity import equal, negate, total
from jbt.extraction import CONTRACT_VERSION, ExtractionContext, ExtractionError
from jbt.importers._history import HistoryRow, csv_rows, keyless_history
from jbt.importers._parsing import calendar_date, exact_decimal, total_components
from jbt.observations.model import Leg

if TYPE_CHECKING:
    from datetime import date

    from jbt.domain.numbers import ExactDecimal
    from jbt.observations.model import Extraction

_HEADER = [
    "Account Number",
    "Trade Date",
    "Settlement Date",
    "Transaction Type",
    "Transaction Description",
    "Investment Name",
    "Symbol",
    "Shares",
    "Share Price",
    "Principal Amount",
    "Commissions and Fees",
    "Net Amount",
    "Accrued Interest",
    "Account Type",
]
_LEGACY_FEE_HEADER = [
    "Commission Fees" if name == "Commissions and Fees" else name for name in _HEADER
]
_HOLDINGS = [
    "Account Number",
    "Investment Name",
    "Symbol",
    "Shares",
    "Share Price",
    "Total Value",
]
_ROW_LIMIT = 500
_CURRENCY = "USD"
_DATES = {
    r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}": "%m/%d/%Y",
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}": "%Y-%m-%d",
}
_CREDITS = {
    "Dividend",
    "Interest",
    "Capital gain (LT)",
    "Capital gain (ST)",
    "Funds Received",
}
_DEBITS = {"Withdrawal"}


def _rows(data: bytes) -> list[tuple[str, dict[str, str]]]:
    result = []
    holdings = False
    header = False
    for line, cells in csv_rows(data, "vanguard_csv"):
        location = f"history:{line}"
        row = cells[:-1] if cells[-1] == "" else cells
        if not header:
            if row in (_HEADER, _LEGACY_FEE_HEADER):
                header = True
            elif row == _HOLDINGS and not holdings:
                holdings = True
            elif (
                not holdings or len(row) != len(_HOLDINGS) or row[0] == "Account Number"
            ):
                raise ExtractionError("vanguard_history_header", location)
            continue
        if len(row) != len(_HEADER):
            raise ExtractionError("vanguard_history_columns", location)
        if len(result) == _ROW_LIMIT:
            raise ExtractionError("vanguard_history_row_count", location)
        result.append((location, dict(zip(_HEADER, row, strict=True))))
    if not result:
        raise ExtractionError("vanguard_history_empty", "History")
    return result


def _amount(
    row: dict[str, str], field: str, locator: str, *, blank_zero: bool
) -> ExactDecimal:
    raw = row[field].strip()
    if blank_zero:
        raw = raw or "0"
    return exact_decimal(raw, "vanguard_decimal", f"{locator}/{field}")


def _legs(row: dict[str, str], locator: str) -> tuple[Leg, ...]:
    action, account = row["Transaction Type"], row["Account Number"]
    if row["Account Type"].upper() != "CASH" or action not in (
        _CREDITS | _DEBITS | {"Buy", "Sell", "Reinvestment"}
    ):
        raise ExtractionError("vanguard_activity_unsupported", locator)
    net = _amount(row, "Net Amount", locator, blank_zero=False)
    principal = _amount(row, "Principal Amount", locator, blank_zero=False)
    fee = _amount(row, "Commissions and Fees", locator, blank_zero=True)
    accrued = _amount(row, "Accrued Interest", locator, blank_zero=True)
    shares = _amount(row, "Shares", locator, blank_zero=True)
    try:
        amounts_match = equal(net, total((principal, negate(fee))))
    except NumericLimitError:
        raise ExtractionError("vanguard_amounts", locator) from None
    if (
        not amounts_match
        or accrued.coefficient != "0"
        or fee.coefficient.startswith("-")
    ):
        raise ExtractionError("vanguard_amounts", locator)
    movement = Leg("cash", PostingRole.CASH, account, _CURRENCY, net)
    if action in _CREDITS | _DEBITS:
        if (
            shares.coefficient != "0"
            or fee.coefficient != "0"
            or net.coefficient == "0"
            or net.coefficient.startswith("-") != (action in _DEBITS)
        ):
            raise ExtractionError("vanguard_cash_shape", locator)
        return (movement,)
    symbol = row["Symbol"]
    buy = action != "Sell"
    if (
        not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,5}", symbol)
        or shares.coefficient == "0"
        or shares.coefficient.startswith("-") == buy
        or principal.coefficient == "0"
        or principal.coefficient.startswith("-") != buy
    ):
        raise ExtractionError("vanguard_trade_shape", locator)
    security = Leg(
        "principal",
        PostingRole.PRINCIPAL,
        account,
        f"ticker:{symbol}",
        shares,
        symbol=symbol,
        components=total_components(
            _CURRENCY,
            ("principal", "principal", negate(principal) if buy else principal),
            ("fee", "fee", fee),
        ),
    )
    return movement, security


def _day(raw: str, location: str) -> date:
    return calendar_date(raw, _DATES, "vanguard_date", location)


def _activity(location: str, row: dict[str, str]) -> HistoryRow:
    account = row["Account Number"]
    if not re.fullmatch(r"[0-9]{1,16}", account):
        raise ExtractionError("vanguard_account_identifier", location)
    traded = _day(row["Trade Date"], f"{location}/Trade Date")
    settlement = row["Settlement Date"]
    legs = _legs(row, location)
    return HistoryRow(
        account,
        location,
        traded,
        row["Trade Date"],
        _day(settlement, f"{location}/Settlement Date") if settlement else None,
        row["Transaction Description"] or row["Transaction Type"],
        _CURRENCY,
        legs,
    )


class VanguardHistoryImporter:
    """Translate the transaction table without dating its holdings table."""

    contract_version = CONTRACT_VERSION
    profile = "vanguard-history"
    profile_version = 1
    maximum_bytes = 1_048_576

    def extract(self, data: bytes, context: ExtractionContext) -> Extraction:
        """Return account-scoped USD cash and security movements."""
        _ = context
        return keyless_history(
            "vanguard",
            "Vanguard",
            (_activity(location, row) for location, row in _rows(data)),
        )


importer = VanguardHistoryImporter()
