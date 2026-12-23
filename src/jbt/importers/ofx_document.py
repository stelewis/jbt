"""The bounded OFX 2.2 bank/card XML profile, parsed to typed observations."""

# ruff: noqa: EM101

import re
import xml.etree.ElementTree as ET  # nosec B405
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jbt.domain.canonical import digest_record
from jbt.domain.errors import NumericLimitError, NumericSyntaxError
from jbt.domain.numbers import STORED_DIGITS, STORED_SCALE, ExactDecimal
from jbt.domain.time import Precision, SourceTimeObservation
from jbt.extraction import ExtractionError
from jbt.observations.model import StatedTime

if TYPE_CHECKING:
    from jbt.observations.model import DateRole, Revision

_HEADER = re.compile(
    rb'\s*<\?xml version="1\.0" encoding="UTF-8"\?>\s*'
    rb'<\?OFX OFXHEADER="200" VERSION="220" SECURITY="NONE" '
    rb'OLDFILEUID="NONE" NEWFILEUID="NONE"\?>\s*'
)
_DATETIME = re.compile(
    r"(?P<date>[0-9]{8})(?:(?P<clock>[0-9]{6})(?:\.(?P<fraction>[0-9]{3}))?"
    r"(?: ?\[(?P<offset>[+-]?[0-9]{1,2}(?:\.[0-9]{2})?)"
    r"(?::(?P<zone>[^\[\]]+))?\])?)?\Z"
)
_IDENTIFIER = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")
_CURRENCY = re.compile(r"[A-Z]{3}\Z")
_TRANSACTION_TYPES = {
    "CREDIT",
    "DEBIT",
    "INT",
    "DIV",
    "FEE",
    "SRVCHG",
    "DEP",
    "ATM",
    "POS",
    "XFER",
    "CHECK",
    "PAYMENT",
    "CASH",
    "DIRECTDEP",
    "DIRECTDEBIT",
    "REPEATPMT",
    "HOLD",
    "OTHER",
}
_BANK_ACCOUNT_TYPES = {"CHECKING", "SAVINGS", "MONEYMRKT", "CREDITLINE", "CD"}
_POSTED_DATES: dict[str, DateRole] = {
    "DTPOSTED": "posted",
    "DTUSER": "authorized",
    "DTAVAIL": "value",
}
_PENDING_DATES: dict[str, DateRole] = {"DTTRAN": "initiated", "DTEXPIRE": "expires"}
_CORRECTIONS: dict[str, Revision] = {"REPLACE": "replace", "DELETE": "delete"}
_INFORMATION = {"CHECKNUM", "REFNUM", "SIC", "PAYEEID", "EXTDNAME"}
MAX_BYTES = 1_048_576
MAX_DEPTH = 12
MAX_ROWS = 500
MAX_NODES = 8192
_MAX_AMOUNT_CHARS = STORED_DIGITS + STORED_SCALE + 2


class OfxError(ExtractionError):
    """A safe structural rejection; no source values in diagnostics."""


@dataclass(frozen=True, slots=True)
class OfxDate:
    """One stated row date with its element and role."""

    tag: str
    role: DateRole
    value: StatedTime


@dataclass(frozen=True, slots=True)
class OfxTransaction:
    """One posted or pending row with no inferred treatment."""

    locator: str
    external_id: str | None
    amount: ExactDecimal
    trntype: str
    name: str | None
    memo: str | None
    dates: tuple[OfxDate, ...]
    correction: tuple[str, Revision] | None
    original_currency: tuple[str, ExactDecimal] | None
    information: tuple[tuple[str, str], ...]
    pending: bool


@dataclass(frozen=True, slots=True)
class OfxBalance:
    """A separately stated amount and point time."""

    locator: str
    amount: ExactDecimal
    time: StatedTime


@dataclass(frozen=True, slots=True)
class OfxSection:
    """One stated account context and its independent evidence parts."""

    section_id: str
    locator: str
    account_context: tuple[tuple[str, str], ...]
    institution: str | None
    account_id: str
    currency: str
    start: StatedTime | None
    end: StatedTime | None
    pending_as_of: StatedTime | None
    ledger: OfxBalance
    available: OfxBalance | None
    transactions: tuple[OfxTransaction, ...]
    card: bool


def _children(
    node: ET.Element | None,
    allowed: set[str],
    location: str,
    *,
    repeated: frozenset[str] = frozenset(),
) -> dict[str, list[ET.Element]]:
    if node is None:
        raise OfxError("missing_element", location)
    if node.attrib or (node.text or "").strip():
        raise OfxError("unexpected_content", location)
    found: dict[str, list[ET.Element]] = {}
    for child in node:
        if child.tag not in allowed:
            raise OfxError("unsupported_element", location)
        if child.tag in found and child.tag not in repeated:
            raise OfxError("duplicate_element", f"{location}/{child.tag}")
        if (child.tail or "").strip():
            raise OfxError("unexpected_content", location)
        found.setdefault(child.tag, []).append(child)
    return found


def _one(fields: dict[str, list[ET.Element]], key: str) -> ET.Element | None:
    return fields[key][0] if key in fields else None


def _value(node: ET.Element | None, location: str) -> str:
    if node is None:
        raise OfxError("missing_element", location)
    if node.attrib or len(node) or node.text is None:
        raise OfxError("invalid_value", location)
    return node.text


def _identifier(node: ET.Element | None, location: str) -> str:
    text = _value(node, location)
    if not _IDENTIFIER.fullmatch(text):
        raise OfxError("unsupported_identifier", location)
    return text


def _currency(node: ET.Element | None, location: str) -> str:
    text = _value(node, location)
    if not _CURRENCY.fullmatch(text):
        raise OfxError("unsupported_currency", location)
    return text


def _number(node: ET.Element | None, location: str) -> ExactDecimal:
    text = _value(node, location)
    if len(text) > _MAX_AMOUNT_CHARS:
        raise OfxError("amount_limit", location)
    try:
        return ExactDecimal.parse(text)
    except NumericLimitError, NumericSyntaxError:
        raise OfxError("invalid_amount", location) from None


def _offset_seconds(offset: str, location: str) -> int:
    integral, separator, fraction = offset.lstrip("+-").partition(".")
    hours = ExactDecimal.parse(
        ("-" if offset.startswith("-") else "")
        + str(int(integral))
        + (separator + fraction if separator else "")
    )
    denominator = 10**hours.scale
    if abs(int(hours.coefficient)) > 12 * denominator:
        raise OfxError("invalid_offset", location)
    return int(hours.coefficient) * 3600 // denominator


def _time(node: ET.Element | None, location: str) -> StatedTime:
    raw = _value(node, location)
    match = _DATETIME.fullmatch(raw)
    if match is None:
        raise OfxError("unsupported_datetime", location)
    civil, clock, fraction = match["date"], match["clock"], match["fraction"]
    offset = match["offset"]
    # A clock without a bracketed offset is GMT by the OFX default.
    seconds = 0 if clock is not None else None
    if offset is not None:
        seconds = _offset_seconds(offset, location)
    local = None
    precision = Precision.DATE
    if clock is not None:
        local = f"{clock[:2]}:{clock[2:4]}:{clock[4:]}"
        precision = Precision.SECOND
    if fraction:
        local = f"{local}.{fraction}"
        precision = Precision.FRACTIONAL_SECOND
    try:
        observation = SourceTimeObservation(
            f"{civil[:4]}-{civil[4:6]}-{civil[6:]}",
            local,
            seconds,
            match["zone"],
            precision,
            len(fraction) if fraction else None,
        )
    except ValueError:
        raise OfxError("invalid_datetime", location) from None
    return StatedTime(raw, observation)


def _dates(
    fields: dict[str, list[ET.Element]], locator: str, *, pending: bool
) -> tuple[OfxDate, ...]:
    roles = _PENDING_DATES if pending else _POSTED_DATES
    required = "DTTRAN" if pending else "DTPOSTED"
    # The required date is rejected first, whatever the element order.
    stated = {required: _time(_one(fields, required), f"{locator}/{required}")}
    for tag in roles:
        if tag in fields and tag != required:
            stated[tag] = _time(_one(fields, tag), f"{locator}/{tag}")
    return tuple(
        OfxDate(tag, role, stated[tag]) for tag, role in roles.items() if tag in stated
    )


def _correction(
    fields: dict[str, list[ET.Element]], locator: str
) -> tuple[str, Revision] | None:
    if ("CORRECTFITID" in fields) != ("CORRECTACTION" in fields):
        raise OfxError("correction_pair_required", locator)
    if "CORRECTFITID" not in fields:
        return None
    target = _identifier(_one(fields, "CORRECTFITID"), f"{locator}/CORRECTFITID")
    action = _value(_one(fields, "CORRECTACTION"), f"{locator}/CORRECTACTION")
    if action not in _CORRECTIONS:
        raise OfxError("unsupported_correction_action", f"{locator}/CORRECTACTION")
    return target, _CORRECTIONS[action]


def _original_currency(
    fields: dict[str, list[ET.Element]], locator: str
) -> tuple[str, ExactDecimal] | None:
    if "ORIGCURRENCY" not in fields:
        return None
    location = f"{locator}/ORIGCURRENCY"
    original = _children(_one(fields, "ORIGCURRENCY"), {"CURRATE", "CURSYM"}, location)
    currency = _currency(_one(original, "CURSYM"), f"{location}/CURSYM")
    rate = _number(_one(original, "CURRATE"), f"{location}/CURRATE")
    if int(rate.coefficient) <= 0:
        raise OfxError("invalid_currency_rate", f"{location}/CURRATE")
    return currency, rate


def _transaction(node: ET.Element, locator: str, *, pending: bool) -> OfxTransaction:
    allowed = {"TRNTYPE", "TRNAMT", "NAME", "MEMO", "ORIGCURRENCY", *_INFORMATION}
    if pending:
        allowed |= _PENDING_DATES.keys()
    else:
        allowed |= {*_POSTED_DATES, "FITID", "CORRECTFITID", "CORRECTACTION"}
    fields = _children(node, allowed, locator)
    kind = _value(_one(fields, "TRNTYPE"), f"{locator}/TRNTYPE")
    if kind not in _TRANSACTION_TYPES:
        raise OfxError("unsupported_transaction_type", f"{locator}/TRNTYPE")
    if "DTEXPIRE" in fields and kind != "HOLD":
        raise OfxError("hold_expiration_required", f"{locator}/DTEXPIRE")
    dates = _dates(fields, locator, pending=pending)
    correction = _correction(fields, locator)
    original = _original_currency(fields, locator)

    def optional(tag: str) -> str | None:
        return _value(_one(fields, tag), f"{locator}/{tag}") if tag in fields else None

    return OfxTransaction(
        locator,
        None if pending else _identifier(_one(fields, "FITID"), f"{locator}/FITID"),
        _number(_one(fields, "TRNAMT"), f"{locator}/TRNAMT"),
        kind,
        optional("NAME"),
        optional("MEMO"),
        dates,
        correction,
        original,
        tuple(
            (tag, _value(_one(fields, tag), f"{locator}/{tag}"))
            for tag in sorted(_INFORMATION & fields.keys())
        ),
        pending,
    )


def _balance(node: ET.Element | None, locator: str) -> OfxBalance:
    fields = _children(node, {"BALAMT", "DTASOF"}, locator)
    return OfxBalance(
        locator,
        _number(_one(fields, "BALAMT"), f"{locator}/BALAMT"),
        _time(_one(fields, "DTASOF"), f"{locator}/DTASOF"),
    )


def _account(
    node: ET.Element | None,
    location: str,
    institution: tuple[tuple[str, str], ...],
    *,
    card: bool,
) -> tuple[tuple[str, str], ...]:
    account = _children(
        node,
        {"ACCTID", "ACCTKEY"}
        if card
        else {"BANKID", "BRANCHID", "ACCTID", "ACCTTYPE", "ACCTKEY"},
        location,
    )
    required = {"ACCTID"} if card else {"BANKID", "ACCTID", "ACCTTYPE"}
    stated = tuple(
        (tag, _identifier(_one(account, tag), f"{location}/{tag}"))
        for tag in sorted(required | account.keys())
    )
    if not card and dict(stated)["ACCTTYPE"] not in _BANK_ACCOUNT_TYPES:
        raise OfxError("unsupported_account_type", f"{location}/ACCTTYPE")
    return (("account_kind", "card" if card else "bank"), *institution, *stated)


def _section(
    node: ET.Element | None,
    locator: str,
    institution: tuple[tuple[str, str], ...],
    *,
    card: bool,
) -> OfxSection:
    account_tag = "CCACCTFROM" if card else "BANKACCTFROM"
    fields = _children(
        node,
        {
            "CURDEF",
            account_tag,
            "BANKTRANLIST",
            "BANKTRANLISTP",
            "LEDGERBAL",
            "AVAILBAL",
        },
        locator,
    )
    context = _account(
        _one(fields, account_tag),
        f"{locator}/{account_tag}",
        institution,
        card=card,
    )
    rows: list[OfxTransaction] = []
    start = end = pending_as_of = None
    for tag, row_tag, pending in (
        ("BANKTRANLIST", "STMTTRN", False),
        ("BANKTRANLISTP", "STMTTRNP", True),
    ):
        if tag not in fields:
            continue
        listing = _children(
            _one(fields, tag),
            {row_tag, "DTASOF"} if pending else {row_tag, "DTSTART", "DTEND"},
            f"{locator}/{tag}",
            repeated=frozenset({row_tag}),
        )
        if pending:
            pending_as_of = _time(_one(listing, "DTASOF"), f"{locator}/{tag}/DTASOF")
        else:
            start = _time(_one(listing, "DTSTART"), f"{locator}/{tag}/DTSTART")
            end = _time(_one(listing, "DTEND"), f"{locator}/{tag}/DTEND")
            if start.time.date > end.time.date:
                raise OfxError("invalid_interval", f"{locator}/{tag}")
        rows.extend(
            _transaction(row, f"{locator}/{tag}/{row_tag}[{index}]", pending=pending)
            for index, row in enumerate(listing.get(row_tag, []), 1)
        )
    posted = [row.external_id for row in rows if not row.pending]
    if len(set(posted)) != len(posted):
        raise OfxError("duplicate_fitid", f"{locator}/BANKTRANLIST")
    if start is None and pending_as_of is None:
        raise OfxError("missing_element", f"{locator}/BANKTRANLIST")
    named = dict(context)
    return OfxSection(
        "ofx-account:" + digest_record("ofx-account-section", context),
        locator,
        context,
        dict(institution).get("ORG") or named.get("BANKID"),
        named["ACCTID"],
        _currency(_one(fields, "CURDEF"), f"{locator}/CURDEF"),
        start,
        end,
        pending_as_of,
        _balance(_one(fields, "LEDGERBAL"), f"{locator}/LEDGERBAL"),
        _balance(_one(fields, "AVAILBAL"), f"{locator}/AVAILBAL")
        if "AVAILBAL" in fields
        else None,
        tuple(rows),
        card,
    )


def _status(node: ET.Element | None, locator: str) -> None:
    fields = _children(node, {"CODE", "SEVERITY", "MESSAGE"}, locator)
    if (
        _value(_one(fields, "CODE"), f"{locator}/CODE") != "0"
        or _value(_one(fields, "SEVERITY"), f"{locator}/SEVERITY") != "INFO"
    ):
        raise OfxError("response_failure", locator)
    if "MESSAGE" in fields:
        _value(_one(fields, "MESSAGE"), f"{locator}/MESSAGE")


def _institution(node: ET.Element | None) -> tuple[tuple[str, str], ...]:
    signon = _children(node, {"SONRS"}, "OFX/SIGNONMSGSRSV1")
    fields = _children(
        _one(signon, "SONRS"),
        {"STATUS", "DTSERVER", "LANGUAGE", "FI"},
        "SIGNON/SONRS",
    )
    _status(_one(fields, "STATUS"), "SIGNON/STATUS")
    for tag in ("DTSERVER", "LANGUAGE"):
        if tag in fields:
            _value(_one(fields, tag), f"SIGNON/{tag}")
    if "FI" not in fields:
        return ()
    institution = _children(_one(fields, "FI"), {"ORG", "FID"}, "SIGNON/FI")
    return tuple(
        (tag, _identifier(_one(institution, tag), f"SIGNON/FI/{tag}"))
        for tag in sorted(institution)
    )


class _GuardedTreeBuilder(ET.TreeBuilder):
    def __init__(self) -> None:
        super().__init__()
        self.depth = self.nodes = self.rows = 0

    def start(self, tag: str, attrs: dict[str, str]) -> ET.Element:
        if self.depth >= MAX_DEPTH:
            raise OfxError("depth_limit", "OFX")
        if self.nodes >= MAX_NODES:
            raise OfxError("node_limit", "OFX")
        if tag in {"STMTTRN", "STMTTRNP"}:
            if self.rows >= MAX_ROWS:
                raise OfxError("row_limit", "OFX")
            self.rows += 1
        self.depth += 1
        self.nodes += 1
        return super().start(tag, attrs)

    def end(self, tag: str) -> ET.Element:
        node = super().end(tag)
        self.depth -= 1
        return node


def _root(data: bytes) -> ET.Element:
    header = _HEADER.match(data)
    if header is None:
        raise OfxError("unsupported_header", "OFX")
    try:
        body = data[header.end() :].decode("utf-8")
    except UnicodeDecodeError:
        raise OfxError("unsupported_encoding", "OFX") from None
    if "<!" in body or "<?" in body:
        raise OfxError("forbidden_markup", "OFX")
    try:
        root = ET.fromstring(body, parser=ET.XMLParser(target=_GuardedTreeBuilder()))  # noqa: S314  # nosec B314
    except ET.ParseError:
        raise OfxError("malformed_xml", "OFX") from None
    if root.tag != "OFX":
        raise OfxError("unsupported_root", "OFX")
    return root


def parse(data: bytes) -> tuple[OfxSection, ...]:
    """Construct only a bounded tree and return immutable exact evidence.

    The extraction boundary admits at most ``MAX_BYTES``.
    """
    top = _children(
        _root(data),
        {"SIGNONMSGSRSV1", "BANKMSGSRSV1", "CREDITCARDMSGSRSV1"},
        "OFX",
    )
    institution = (
        _institution(_one(top, "SIGNONMSGSRSV1")) if "SIGNONMSGSRSV1" in top else ()
    )
    sections = []
    for group, response, statement, card in (
        ("BANKMSGSRSV1", "STMTTRNRS", "STMTRS", False),
        ("CREDITCARDMSGSRSV1", "CCSTMTTRNRS", "CCSTMTRS", True),
    ):
        if group not in top:
            continue
        messages = _children(
            _one(top, group), {response}, f"OFX/{group}", repeated=frozenset({response})
        )
        for index, item in enumerate(messages.get(response, []), 1):
            locator = f"ofx:OFX/{group}/{response}[{index}]"
            fields = _children(item, {"TRNUID", "STATUS", statement}, locator)
            if "STATUS" in fields:
                _status(_one(fields, "STATUS"), f"{locator}/STATUS")
            if "TRNUID" in fields:
                _value(_one(fields, "TRNUID"), f"{locator}/TRNUID")
            sections.append(
                _section(
                    _one(fields, statement),
                    f"{locator}/{statement}",
                    institution,
                    card=card,
                )
            )
    if not sections:
        raise OfxError("missing_element", "OFX")
    if len({section.section_id for section in sections}) != len(sections):
        raise OfxError("duplicate_account_section", "OFX")
    return tuple(sections)
