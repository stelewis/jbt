from typing import TYPE_CHECKING

import pytest

from jbt.importers import ofx_document
from jbt.importers.ofx_document import (
    MAX_BYTES,
    MAX_DEPTH,
    MAX_NODES,
    MAX_ROWS,
    OfxError,
    parse,
)

if TYPE_CHECKING:
    import xml.etree.ElementTree as ET
    from collections.abc import Callable


@pytest.mark.parametrize(
    ("old", "new", "code"),
    [
        ("<FITID>same-b", "<FITID>same-a", "duplicate_fitid"),
        ("<FITID>same-b", "<FITID> same-b", "unsupported_identifier"),
        ("<STMTTRNP>", "<STMTTRNP><FITID>invented</FITID>", "unsupported_element"),
        ("<CORRECTACTION>REPLACE</CORRECTACTION>", "", "correction_pair_required"),
        ("<CORRECTFITID>old-b</CORRECTFITID>", "", "correction_pair_required"),
        ("<FITID>deletion</FITID>", "", "missing_element"),
        ("<TRNAMT>-0.000</TRNAMT>", "", "missing_element"),
        ("<DTPOSTED>20260109</DTPOSTED>", "", "missing_element"),
        ("<TRNTYPE>HOLD", "<TRNTYPE>DEBIT", "hold_expiration_required"),
        ("<DTTRAN>20251231235000[-5:EST]</DTTRAN>", "", "missing_element"),
        ("<ORIGCURRENCY>", "<CURRENCY/><ORIGCURRENCY>", "unsupported_element"),
        ("<CCSTMTTRNRS>", "<CCSTMTENDRS/> <CCSTMTTRNRS>", "unsupported_element"),
        (
            "<NAME>Foreign purchase",
            "<NAME><PRIVATE-SOURCE/>Foreign purchase",
            "invalid_value",
        ),
    ],
)
def test_malformed_or_unsupported_economics_fail_safely(
    bank_card: bytes, old: str, new: str, code: str
) -> None:
    with pytest.raises(OfxError) as error:
        parse(bank_card.replace(old.encode(), new.encode()))
    assert error.value.code == code
    assert "PRIVATE-SOURCE" not in str(error.value)
    assert error.value.location


@pytest.mark.parametrize(
    ("token", "local", "offset", "zone"),
    [
        ("20260101", None, None, None),
        ("20260101235000", "23:50:00", 0, None),
        ("20260101235000[-5]", "23:50:00", -18000, None),
        ("20260101235000.000[5.50:IST]", "23:50:00.000", 19800, "IST"),
        ("20260101235000.124[+12:ZONE]", "23:50:00.124", 43200, "ZONE"),
        ("20260101235000[+5.01]", "23:50:00", 18036, None),
        ("20260101235000[-5.01:ZONE]", "23:50:00", -18036, "ZONE"),
        ("20260101235000.124[-0.01]", "23:50:00.124", -36, None),
        ("20260101235000[5.50:Asia/Calcutta]", "23:50:00", 19800, "Asia/Calcutta"),
        ("20260101235060[0:GMT]", "23:50:60", 0, "GMT"),
    ],
)
def test_primary_datetime_forms_preserve_stated_precision(
    bank_card: bytes,
    token: str,
    local: str | None,
    offset: int | None,
    zone: str | None,
) -> None:
    sections = parse(
        bank_card.replace(b"20260112</DTPOSTED>", token.encode() + b"</DTPOSTED>")
    )
    stated = sections[0].transactions[0].dates[0].value
    assert stated.raw == token
    time = stated.time
    assert (time.local, time.offset_seconds, time.zone) == (local, offset, zone)


@pytest.mark.parametrize(
    ("token", "code"),
    [
        ("20260101235000[13]", "invalid_offset"),
        ("20260101235000[-12.01]", "invalid_offset"),
        ("20260230", "invalid_datetime"),
        ("01000229", "invalid_datetime"),
        ("20260101235061", "invalid_datetime"),
        ("20260101246000", "invalid_datetime"),
        ("202601012350", "unsupported_datetime"),
        ("20260101235000.12", "unsupported_datetime"),
    ],
)
def test_invalid_datetimes_are_explicit(
    bank_card: bytes, token: str, code: str
) -> None:
    with pytest.raises(OfxError, match=code):
        parse(
            bank_card.replace(b"20260112</DTPOSTED>", token.encode() + b"</DTPOSTED>")
        )


@pytest.mark.parametrize(
    ("token", "coefficient", "scale", "source_scale"),
    [
        ("-0.000000000000000000", "0", 0, 18),
        ("1.234567890123456789", "1234567890123456789", 18, 18),
        ("9" * 96, "9" * 96, 0, 0),
        ("0." + "0" * 37 + "1", "1", 38, 38),
    ],
)
def test_exact_numeric_capacity(
    bank_card: bytes, token: str, coefficient: str, scale: int, source_scale: int
) -> None:
    sections = parse(bank_card.replace(b"20.00", token.encode(), 1))
    amount = sections[0].transactions[0].amount
    assert (amount.coefficient, amount.scale, amount.source_scale) == (
        coefficient,
        scale,
        source_scale,
    )


@pytest.mark.parametrize("token", ["9" * 97, "0." + "0" * 38 + "1", "NaN", "+1", " 1"])
def test_numeric_capacity_or_syntax_rejected(bank_card: bytes, token: str) -> None:
    with pytest.raises(OfxError, match="invalid_amount"):
        parse(bank_card.replace(b"20.00", token.encode(), 1))


@pytest.mark.parametrize(
    "markup",
    [
        b"<!DOCTYPE OFX [<!ENTITY x SYSTEM 'file:///not-read'>]>",
        b"<!-- hidden -->",
        b"<?other value?>",
    ],
)
def test_forbidden_markup_rejected_before_parser(
    bank_card: bytes, markup: bytes
) -> None:
    with pytest.raises(OfxError, match="forbidden_markup"):
        parse(bank_card.replace(b"<OFX>", markup + b"<OFX>"))


def test_encoding_and_unknown_names_are_not_revealed(bank_card: bytes) -> None:
    with pytest.raises(OfxError, match="unsupported_encoding"):
        parse(bank_card.replace(b"Foreign purchase", b"\xff"))
    with pytest.raises(OfxError) as error:
        parse(bank_card.replace(b"<OFX>", b'<OFX><x:SECRET xmlns:x="private-value"/>'))
    assert str(error.value) == "unsupported_element: OFX"


@pytest.mark.parametrize(
    ("body", "code", "allocated"),
    [
        (b"<OFX>" + b"<X>" * MAX_DEPTH, "depth_limit", MAX_DEPTH),
        (
            b"<OFX>"
            + b"<STMTTRN/>" * (MAX_ROWS // 2)
            + b"<STMTTRNP/>" * (MAX_ROWS // 2)
            + b"<STMTTRNP>",
            "row_limit",
            MAX_ROWS + 1,
        ),
        (b"<OFX>" + b"<X/>" * (MAX_NODES - 1) + b"<X>", "node_limit", MAX_NODES),
    ],
)
def test_parser_limits_before_excess_allocation(
    bank_card: bytes,
    body: bytes,
    code: str,
    allocated: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = []

    class RecordingBuilder(ofx_document._GuardedTreeBuilder):  # noqa: SLF001
        def start(self, tag: str, attrs: dict[str, str]) -> ET.Element:
            node = super().start(tag, attrs)
            built.append(tag)
            return node

    monkeypatch.setattr(ofx_document, "_GuardedTreeBuilder", RecordingBuilder)
    with pytest.raises(OfxError, match=code):
        parse(bank_card.split(b"<OFX>", 1)[0] + body)
    assert len(built) == allocated


@pytest.mark.parametrize(
    "body",
    [
        b"<OFX>" + b"<X>" * (MAX_DEPTH - 1) + b"</X>" * (MAX_DEPTH - 1) + b"</OFX>",
        b"<OFX>" + b"<X/>" * (MAX_NODES - 1) + b"</OFX>",
    ],
)
def test_exact_structural_budgets_reach_profile_validation(
    bank_card: bytes, body: bytes
) -> None:
    with pytest.raises(OfxError, match="unsupported_element"):
        parse(bank_card.split(b"<OFX>", 1)[0] + body)


def test_exact_rows_and_bytes_admitted(ofx_source: Callable[[str], bytes]) -> None:
    raw = ofx_source("prior")
    row = (
        b"<STMTTRN><TRNTYPE>OTHER</TRNTYPE><DTPOSTED>20260112</DTPOSTED>"
        b"<TRNAMT>0</TRNAMT><FITID>row-%d</FITID></STMTTRN>"
    )
    raw = raw.replace(
        b"</BANKTRANLIST>",
        b"".join(row % i for i in range(MAX_ROWS)) + b"</BANKTRANLIST>",
    )
    raw += b" " * (MAX_BYTES - len(raw))
    assert len(parse(raw)[0].transactions) == MAX_ROWS
