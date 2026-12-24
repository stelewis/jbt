"""The single-account Activity Flex XML profile, parsed and reconciled."""

# ruff: noqa: EM101

import re
import xml.etree.ElementTree as ET  # nosec B405
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, time
from enum import StrEnum
from typing import TYPE_CHECKING

from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import equal, negate, total
from jbt.extraction import ExtractionError
from jbt.importers._parsing import calendar_date, exact_decimal
from jbt.observations.model import SourceKey

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.observations.model import Revision

EXCHANGE_TRADE = "ExchTrade"
_RECORD_LIMIT = 500
_MAX_DEPTH = 12
_MAX_NODES = 8192
_DATES = {r"[0-9]{8}": "%Y%m%d", r"[0-9]{4}-[0-9]{2}-[0-9]{2}": "%Y-%m-%d"}
_TRADE_KEYS = "ibkr-trade-id"
_CASH_KEYS = "ibkr-cash-transaction-id"
_REFERENCE_FIELDS = ("origTradeID", "origTradeDate", "origTradePrice")
_REVISION_MARKERS = {"TradeCancel": "Ca", "TradeCorrect": "Co"}
_CANCEL_SIDES = {"BUY (Ca.)", "SELL (Ca.)"}
_ONE = ExactDecimal("1", 0, None)
_NONTRADE_CASH = (
    "depositsWithdrawals",
    "accountTransfers",
    "internalTransfers",
    "linkingAdjustments",
    "debitCardActivity",
    "billPayActivity",
    "cashSettlingMtm",
    "paymentInLieu",
    "brokerInterest",
    "bondInterest",
    "clientFees",
    "otherFees",
    "advisorFees",
    "withholdingTaxCollected",
    "transactionTax",
    "fxTranslationGainLoss",
)


class CashType(StrEnum):
    """Supported cash transaction types, as stated."""

    FUNDING = "Deposits & Withdrawals"
    DIVIDEND = "Dividends"
    WITHHOLDING = "Withholding Tax"


_FUNDING_NET = "depositWithdrawals"
_CASH_SUBTOTALS = {
    CashType.FUNDING: _FUNDING_NET,
    CashType.DIVIDEND: "dividends",
    CashType.WITHHOLDING: "withholdingTax",
}
_CASH_TOTALS = (*_CASH_SUBTOTALS.values(), "deposits", "withdrawals")


@dataclass(frozen=True, slots=True)
class Period:
    """The inclusive report period and its stated tokens."""

    first: date
    last: date
    raw_first: str
    raw_last: str

    def __contains__(self, day: date) -> bool:
        """Include both stated endpoints."""
        return self.first <= day <= self.last


@dataclass(frozen=True, slots=True)
class CashBalance:
    """One currency's stated endpoints and subtotals."""

    opening: ExactDecimal
    closing: ExactDecimal
    subtotals: Mapping[str, ExactDecimal]


@dataclass(frozen=True, slots=True)
class Fill:
    """An ordinary stock execution."""

    currency: str
    contract: str
    symbol: str | None
    units: ExactDecimal
    cash: ExactDecimal
    principal: ExactDecimal
    commission: ExactDecimal
    short: bool


@dataclass(frozen=True, slots=True)
class CashActivity:
    """A funding, dividend or withholding row."""

    currency: str
    kind: CashType
    amount: ExactDecimal


@dataclass(frozen=True, slots=True)
class TradeRevision:
    """A cancellation or correction; the target only when unambiguous."""

    correction: tuple[str, Revision] | None


@dataclass(frozen=True, slots=True)
class Movement:
    """One execution or cash row with its retained fields."""

    locator: str
    key: SourceKey
    day: date
    description: str | None
    fields: Mapping[str, str | None]
    activity: Fill | CashActivity | TradeRevision


@dataclass(frozen=True, slots=True)
class Position:
    """A closing quantity and any broker-reported cost basis."""

    contract: str
    units: ExactDecimal
    short: bool
    basis: tuple[ExactDecimal, str] | None


@dataclass(frozen=True, slots=True)
class FlexReport:
    """One account's parsed and reconciled statement."""

    account: str
    period: Period
    cash: Mapping[str, CashBalance]
    movements: tuple[Movement, ...]
    positions: tuple[Position, ...]


@dataclass(frozen=True, slots=True)
class _Scope:
    account: str
    period: Period
    currencies: frozenset[str]


def _require(condition: object, code: str, location: str) -> None:
    if not condition:
        raise ExtractionError(code, location)


def _required(row: ET.Element, field: str, location: str) -> str:
    value = row.get(field)
    if not value:
        raise ExtractionError("flex_required_field", f"{location}/{field}")
    return value


def _exact(row: ET.Element, field: str, location: str) -> ExactDecimal:
    value = _required(row, field, location)
    return exact_decimal(value, "flex_decimal", f"{location}/{field}")


def _codes(value: str) -> set[str]:
    return set(re.split(r"[;,\s]+", value))


def _parse_day(value: str, location: str) -> date:
    return calendar_date(value, _DATES, "flex_date", location)


def _field_day(row: ET.Element, field: str, location: str) -> date:
    return _parse_day(_required(row, field, location), f"{location}/{field}")


def _children(row: ET.Element, allowed: set[str], location: str) -> list[ET.Element]:
    _require(
        not (row.text or "").strip()
        and all(c.tag in allowed and not (c.tail or "").strip() for c in row),
        "flex_structure",
        location,
    )
    return list(row)


def _only(row: ET.Element, tag: str) -> ET.Element:
    matches = row.findall(tag)
    if len(matches) != 1:
        raise ExtractionError("flex_section_required_once", tag)
    return matches[0]


class _GuardedTreeBuilder(ET.TreeBuilder):
    def __init__(self) -> None:
        super().__init__()
        self.depth = self.nodes = 0

    def start(self, tag: str, attrs: dict[str, str]) -> ET.Element:
        if self.depth >= _MAX_DEPTH:
            raise ExtractionError("flex_depth_limit", "XML")
        if self.nodes >= _MAX_NODES:
            raise ExtractionError("flex_node_limit", "XML")
        self.depth += 1
        self.nodes += 1
        return super().start(tag, attrs)

    def end(self, tag: str) -> ET.Element:
        node = super().end(tag)
        self.depth -= 1
        return node


def _statement(data: bytes) -> ET.Element:
    try:
        xml = data.decode("utf-8-sig")
    except UnicodeError:
        raise ExtractionError("flex_encoding", "XML") from None
    _require("<!" not in xml and "\0" not in xml, "flex_xml_markup", "XML")
    try:
        root = ET.fromstring(xml, parser=ET.XMLParser(target=_GuardedTreeBuilder()))  # noqa: S314  # nosec B314
    except ET.ParseError:
        raise ExtractionError("flex_xml", "XML") from None
    _require(
        root.tag == "FlexQueryResponse" and root.get("type") == "AF",
        "flex_activity_required",
        "FlexQueryResponse",
    )
    _children(root, {"FlexStatements"}, "FlexQueryResponse")
    envelope = _only(root, "FlexStatements")
    _children(envelope, {"FlexStatement"}, "FlexStatements")
    _require(envelope.get("count") == "1", "flex_account_count", "FlexStatements")
    statement = _only(envelope, "FlexStatement")
    _children(
        statement,
        {"CashReport", "CashTransactions", "Trades", "OpenPositions"},
        "FlexStatement",
    )
    return statement


def _cash_report(
    statement: ET.Element, account: str, period: Period
) -> dict[str, CashBalance]:
    rows = _children(
        _only(statement, "CashReport"), {"CashReportCurrency"}, "CashReport"
    )
    native = [r for r in rows if r.get("currency") != "BASE_SUMMARY"]
    _require(
        0 < len(native) <= _RECORD_LIMIT
        and sum(r.get("currency") == "BASE_SUMMARY" for r in rows) <= 1,
        "flex_cash_currencies",
        "CashReport",
    )
    balances = {}
    for row in native:
        code = _required(row, "currency", "CashReportCurrency")
        _require(
            re.fullmatch(r"[A-Z]{3}", code) and code not in balances,
            "flex_currency",
            "CashReportCurrency",
        )
        location = f"CashReportCurrency/{code}"
        _children(row, set(), location)
        _require(
            row.get("accountId") == account
            and not row.get("model")
            and _field_day(row, "fromDate", location) == period.first
            and _field_day(row, "toDate", location) == period.last,
            "flex_cash_scope",
            location,
        )
        for field in _NONTRADE_CASH:
            if row.get(field):
                _require(
                    _exact(row, field, location).coefficient == "0",
                    "flex_nontrade_cash",
                    f"{location}/{field}",
                )
        balances[code] = CashBalance(
            _exact(row, "startingCash", location),
            _exact(row, "endingCash", location),
            {
                field: _exact(row, field, location)
                for field in _CASH_TOTALS
                if row.get(field)
            },
        )
    return balances


def _check_stock_row(row: ET.Element, locator: str, scope: _Scope) -> None:
    _children(row, set(), locator)
    _require(
        row.get("accountId") == scope.account
        and row.get("currency") in scope.currencies
        and row.get("assetCategory") == "STK"
        and not row.get("model"),
        "flex_account_currency_or_asset",
        locator,
    )


def _contract(row: ET.Element, location: str) -> str:
    conid = _required(row, "conid", location)
    _require(re.fullmatch(r"[1-9][0-9]{0,19}", conid), "flex_contract_id", location)
    return f"conid:{conid}"


def _fill(row: ET.Element, locator: str) -> Fill:
    currency = _required(row, "currency", locator)
    units = _exact(row, "quantity", locator)
    proceeds = _exact(row, "proceeds", locator)
    cash = _exact(row, "netCash", locator)
    fee = _exact(row, "ibCommission", locator)
    multiplier = row.get("multiplier")
    _require(
        row.get("ibCommissionCurrency") == currency
        and _exact(row, "taxes", locator).coefficient == "0"
        and (multiplier is None or equal(_exact(row, "multiplier", locator), _ONE)),
        "flex_trade_components",
        locator,
    )
    buy = row.get("buySell") == "BUY"
    _require(
        row.get("buySell") in {"BUY", "SELL"}
        and units.coefficient != "0"
        and units.coefficient.startswith("-") != buy
        and proceeds.coefficient != "0"
        and proceeds.coefficient.startswith("-") == buy
        and (fee.coefficient == "0" or fee.coefficient.startswith("-"))
        and equal(cash, total((proceeds, fee))),
        "flex_trade_components",
        locator,
    )
    markers = _codes(row.get("notes", "")) & {"O", "C"}
    if indicator := row.get("openCloseIndicator"):
        markers.add(indicator)
    _require(markers in ({"O"}, {"C"}), "flex_trade_side", locator)
    return Fill(
        currency=currency,
        contract=_contract(row, locator),
        symbol=row.get("symbol") or None,
        units=units,
        cash=cash,
        principal=negate(proceeds) if buy else proceeds,
        commission=negate(fee),
        short=("C" in markers) == buy,
    )


def _execution(row: ET.Element, locator: str, scope: _Scope) -> Movement:
    _check_stock_row(row, locator, scope)
    _require(row.get("levelOfDetail") == "EXECUTION", "flex_detail", locator)
    day = _field_day(row, "tradeDate", locator)
    _require(day in scope.period, "flex_trade_period", locator)
    trade_id = _required(row, "tradeID", locator)
    _require(re.fullmatch(r"[0-9]{1,24}", trade_id), "flex_trade_id", locator)
    codes = _codes(row.get("notes", ""))
    _require("R" not in codes, "flex_dividend_reinvestment", locator)
    markers = codes & {"Ca", "Co"}
    status = _required(row, "transactionType", locator)
    if status in _REVISION_MARKERS:
        markers.add(_REVISION_MARKERS[status])
    if row.get("buySell") in _CANCEL_SIDES:
        markers.add("Ca")
    revised = bool(markers) or any(
        re.fullmatch(r"(?:0+(?:\.0+)?|)", row.get(field, "").strip()) is None
        for field in _REFERENCE_FIELDS
    )
    _require(status == EXCHANGE_TRADE or revised, "flex_transaction_type", locator)
    names = (
        "dateTime",
        "settleDateTarget",
        "openCloseIndicator",
        "notes",
        *_REFERENCE_FIELDS,
    )
    if revised:
        original = row.get("origTradeID")
        activity = TradeRevision(
            (original, "delete" if "Ca" in markers else "replace")
            if original
            and re.fullmatch(r"[1-9][0-9]{0,23}", original)
            and len(markers) == 1
            else None
        )
        names += ("transactionType", "buySell", "tradeID", "conid")
    else:
        activity = _fill(row, locator)
    return Movement(
        locator,
        SourceKey(_TRADE_KEYS, trade_id),
        day,
        row.get("description") or None,
        {f"source.{name.lower()}": row.get(name) for name in names},
        activity,
    )


def _cash_day(raw: str, location: str) -> date:
    match = re.fullmatch(
        r"([0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})"
        r"(?:[;,T ] ?([0-9]{6}|[0-9]{2}:[0-9]{2}:[0-9]{2}))?",
        raw,
    )
    if match is None:
        raise ExtractionError("flex_date", location)
    if clock := match[2]:
        try:
            time.fromisoformat(clock)
        except ValueError:
            raise ExtractionError("flex_date", location) from None
    return _parse_day(match[1], location)


def _cash_movement(row: ET.Element, locator: str, scope: _Scope) -> Movement:
    _children(row, set(), locator)
    currency = _required(row, "currency", locator)
    _require(
        row.get("accountId") == scope.account
        and currency in scope.currencies
        and not row.get("model"),
        "flex_cash_scope",
        locator,
    )
    raw_kind = _required(row, "type", locator)
    try:
        kind = CashType(raw_kind)
    except ValueError:
        raise ExtractionError("flex_cash_type", locator) from None
    _require(row.get("levelOfDetail") in {None, "DETAIL"}, "flex_detail", locator)
    _require(
        not _codes(row.get("code", "")) & {"Adj", "Ca", "Co", "R", "Re"},
        "flex_cash_revision",
        locator,
    )
    identifier = _required(row, "transactionID", locator)
    _require(
        re.fullmatch(r"[1-9][0-9]{0,23}", identifier),
        "flex_cash_transaction_id",
        locator,
    )
    day = _cash_day(_required(row, "dateTime", locator), f"{locator}/dateTime")
    _require(day in scope.period, "flex_cash_period", locator)
    amount = _exact(row, "amount", locator)
    _require(amount.coefficient != "0", "flex_cash_amount", locator)
    fields = (
        "dateTime",
        "reportDate",
        "settleDate",
        "conid",
        "symbol",
        "tradeID",
        "code",
    )
    return Movement(
        locator,
        SourceKey(_CASH_KEYS, identifier),
        day,
        row.get("description") or None,
        {
            "source.ibkr_cash_type": kind.value,
            **{f"source.{field.lower()}": row.get(field) for field in fields},
        },
        CashActivity(currency, kind, amount),
    )


def _check_cash_totals(
    balances: Mapping[str, CashBalance], movements: tuple[Movement, ...]
) -> None:
    amounts: dict[tuple[str, str], list[ExactDecimal]] = defaultdict(list)
    for movement in movements:
        row = movement.activity
        if not isinstance(row, CashActivity):
            continue
        amounts[row.currency, _CASH_SUBTOTALS[row.kind]].append(row.amount)
        if row.kind == CashType.FUNDING:
            split = (
                "withdrawals" if row.amount.coefficient.startswith("-") else "deposits"
            )
            amounts[row.currency, split].append(row.amount)
    for currency, balance in balances.items():
        location = f"CashReportCurrency/{currency}"
        optional = (
            {"deposits", "withdrawals"}
            if _FUNDING_NET in balance.subtotals
            else {_FUNDING_NET}
        )
        for field in _CASH_TOTALS:
            details = amounts.get((currency, field), [])
            if field in balance.subtotals:
                _require(
                    equal(balance.subtotals[field], total(details)),
                    "flex_cash_total_mismatch",
                    f"{location}/{field}",
                )
            elif details and field not in optional:
                raise ExtractionError("flex_cash_total_missing", f"{location}/{field}")


def _check_cash_roll_forward(
    balances: Mapping[str, CashBalance], movements: tuple[Movement, ...]
) -> None:
    """Reject cash that moved without an imported row to explain it."""
    for currency, balance in balances.items():
        amounts = [balance.opening]
        for movement in movements:
            row = movement.activity
            if isinstance(row, Fill | CashActivity) and row.currency == currency:
                amounts.append(row.cash if isinstance(row, Fill) else row.amount)
        _require(
            equal(balance.closing, total(amounts)),
            "flex_cash_roll_forward",
            f"CashReportCurrency/{currency}",
        )


def _positions(rows: list[ET.Element], scope: _Scope) -> tuple[Position, ...]:
    positions: dict[str, Position] = {}
    for index, row in enumerate(rows, 1):
        locator = f"OpenPositions/{index}"
        _check_stock_row(row, locator, scope)
        contract = _contract(row, locator)
        units = _exact(row, "position", locator)
        side = row.get("side")
        _require(
            row.get("levelOfDetail") == "SUMMARY"
            and side in {"Long", "Short"}
            and _field_day(row, "reportDate", locator) == scope.period.last
            and units.coefficient.startswith("-") == (side == "Short")
            and contract not in positions,
            "flex_position_summary",
            locator,
        )
        positions[contract] = Position(
            contract,
            units,
            side == "Short",
            (
                _exact(row, "costBasisMoney", locator),
                _required(row, "currency", locator),
            )
            if row.get("costBasisMoney")
            else None,
        )
    return tuple(positions.values())


def parse_report(data: bytes) -> FlexReport:
    """Parse one account's report and reconcile its stated cash."""
    statement = _statement(data)
    account = _required(statement, "accountId", "FlexStatement")
    raw_first = _required(statement, "fromDate", "FlexStatement")
    raw_last = _required(statement, "toDate", "FlexStatement")
    first = _parse_day(raw_first, "FlexStatement/fromDate")
    last = _parse_day(raw_last, "FlexStatement/toDate")
    _require(first <= last, "flex_period", "FlexStatement")
    period = Period(first, last, raw_first, raw_last)
    cash = _cash_report(statement, account, period)
    scope = _Scope(account, period, frozenset(cash))
    executions = _children(_only(statement, "Trades"), {"Trade"}, "Trades")
    positions = _children(
        _only(statement, "OpenPositions"), {"OpenPosition"}, "OpenPositions"
    )
    cash_rows = (
        _children(
            _only(statement, "CashTransactions"),
            {"CashTransaction"},
            "CashTransactions",
        )
        if statement.find("CashTransactions") is not None
        else []
    )
    _require(
        len(executions) + len(positions) + len(cash_rows) <= _RECORD_LIMIT,
        "flex_row_limit",
        "FlexStatement",
    )
    movements = (
        *(
            _execution(row, f"flex:Trades/{index}", scope)
            for index, row in enumerate(executions, 1)
        ),
        *(
            _cash_movement(row, f"flex:CashTransactions/{index}", scope)
            for index, row in enumerate(cash_rows, 1)
        ),
    )
    _check_cash_totals(cash, movements)
    # Revisions already block publication; keep the report inspectable.
    if not any(isinstance(m.activity, TradeRevision) for m in movements):
        _check_cash_roll_forward(cash, movements)
    return FlexReport(account, period, cash, movements, _positions(positions, scope))
