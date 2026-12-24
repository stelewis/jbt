from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

import duckdb
import pytest
from beancount import loader

from jbt.app.build import run_build
from jbt.app.workflows import import_file, init_project, publish_build
from jbt.sinks.beancount import BeancountRenderError, render_beancount

if TYPE_CHECKING:
    from pathlib import Path


def _trade(
    trade_id: str,
    trade_date: str,
    settle_date: str,
    side: str,
    *,
    qty: str,
    proceeds: str,
) -> str:
    note = "O" if side == "BUY" else "C"
    return (
        '<Trade accountId="U99" currency="USD" assetCategory="STK" conid="70001" '
        f'symbol="ACME" tradeID="{trade_id}" tradeDate="{trade_date}" '
        f'settleDateTarget="{settle_date}" levelOfDetail="EXECUTION" '
        f'transactionType="ExchTrade" buySell="{side}" quantity="{qty}" '
        f'proceeds="{proceeds}" netCash="{proceeds}" ibCommission="0.00" '
        f'ibCommissionCurrency="USD" taxes="0" notes="{note}" origTradeID=""/>'
    )


def _flex_xml(trades_xml: str, *, ending_cash: str, ending_shares: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<FlexQueryResponse queryName="Oracle" type="AF">\n'
        '  <FlexStatements count="1">\n'
        '    <FlexStatement accountId="U99" '
        'fromDate="2026-01-01" toDate="2026-01-31">\n'
        "      <CashReport>\n"
        '        <CashReportCurrency accountId="U99" currency="USD" '
        'fromDate="2026-01-01" toDate="2026-01-31" startingCash="500.00" '
        f'endingCash="{ending_cash}" endingSettledCash="{ending_cash}" '
        'levelOfDetail="Currency"/>\n'
        "      </CashReport>\n"
        f"      <Trades>{trades_xml}</Trades>\n"
        "      <OpenPositions>\n"
        '        <OpenPosition accountId="U99" currency="USD" assetCategory="STK" '
        f'conid="70001" symbol="ACME" reportDate="2026-01-31" '
        f'position="{ending_shares}" side="Long" levelOfDetail="SUMMARY" '
        'costBasisMoney="0.00"/>\n'
        "      </OpenPositions>\n"
        "    </FlexStatement>\n"
        "  </FlexStatements>\n"
        "</FlexQueryResponse>\n"
    )


def _write_broker_config(root: Path) -> None:
    (root / "jbt.toml").write_text(
        'entity = "household"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.broker]\n"
        'name = "Broker"\n'
        'kind = "brokerage"\n'
        'currency = "USD"\n'
        'basis = "trade_date"\n'
        'beancount = "Assets:Broker:Cash"\n'
        'beancount_holdings = { acme = "Assets:Broker:ACME" }\n'
        'opening = { date = 2026-01-01, amount = "500.00" }\n'
        "\n"
        "[instruments.acme]\n"
        'name = "Acme Corp"\n'
        'measurement = "cost"\n'
        'method = "FIFO"\n'
        'inventory = "individual"\n'
        'beancount = "ACME"\n'
        'aliases = [{ scope = "ibkr-feed", token = "conid:70001" }]\n',
        encoding="utf-8",
    )


def test_three_lot_fifo_disposal_preserves_exact_slices_and_gain(
    tmp_path: Path,
) -> None:
    init_project(tmp_path)
    _write_broker_config(tmp_path)

    # Buy 2@10 (20), 3@12 (36), 4@15 (60); sell 7@20 (140).
    # FIFO: 2@10 + 3@12 + 2@15 = 86 cost, 140 proceeds -> 54 gain.
    # Remaining: 2@15 = 30 basis; ending cash = 500 - 116 + 140 = 524.
    trades = "".join(
        [
            _trade("1", "2026-01-02", "2026-01-03", "BUY", qty="2", proceeds="-20.00"),
            _trade("2", "2026-01-05", "2026-01-06", "BUY", qty="3", proceeds="-36.00"),
            _trade("3", "2026-01-08", "2026-01-09", "BUY", qty="4", proceeds="-60.00"),
            _trade(
                "4", "2026-01-15", "2026-01-16", "SELL", qty="-7", proceeds="140.00"
            ),
        ]
    )
    xml_path = tmp_path / "three-lot.xml"
    xml_path.write_text(
        _flex_xml(trades, ending_cash="524.00", ending_shares="2"), encoding="utf-8"
    )
    import_file(tmp_path, xml_path, scope="ibkr-feed", bindings={"1": "broker"})

    result = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert result.ok
    assert len(result.book.disposals) == 3

    out_dir = publish_build(tmp_path, result, beancount=True)
    _, errors, _ = loader.load_string(
        (out_dir / "ledger.beancount").read_text(encoding="utf-8")
    )
    assert errors == []

    con = duckdb.connect()
    row = con.execute(
        """
        SELECT COUNT(*), SUM(units), SUM(cost_total), SUM(proceeds), SUM(book_gain)
        FROM read_parquet(?)
        """,
        [str(out_dir / "tables" / "disposals.parquet")],
    ).fetchone()
    assert row == (
        3,
        Decimal("7.0000000000"),
        Decimal("86.0000000000"),
        Decimal("140.0000000000"),
        Decimal("54.0000000000"),
    )


def test_non_terminating_unit_cost_is_rejected_by_beancount(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_broker_config(tmp_path)

    # Buy 3 shares for 10.00 USD -> exact unit cost 10/3 is non-terminating.
    trades = _trade("1", "2026-01-02", "2026-01-03", "BUY", qty="3", proceeds="-10.00")
    xml_path = tmp_path / "repeating.xml"
    xml_path.write_text(
        _flex_xml(trades, ending_cash="490.00", ending_shares="3"), encoding="utf-8"
    )
    import_file(tmp_path, xml_path, scope="ibkr-feed", bindings={"1": "broker"})

    result = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert result.ok
    with pytest.raises(BeancountRenderError, match="non-terminating unit cost"):
        render_beancount(result)
