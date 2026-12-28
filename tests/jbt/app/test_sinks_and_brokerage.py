from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from jbt.app.build import build_project, load_project
from jbt.app.config import ConfigError, load_config
from jbt.app.corrections import CorrectionError
from jbt.app.formatters import format_show
from jbt.app.imports import ArchivedItem, import_paths
from jbt.app.manual import SplitItem
from jbt.app.reconcile import ReconciliationStatus
from jbt.app.workflows import fix_transaction, init_project, publish_build
from jbt.domain.ids import SemanticKey
from jbt.domain.inventory import Money
from jbt.domain.numbers import ExactDecimal, format_decimal
from jbt.model.events import EventKind
from jbt.model.findings import FindingCode
from jbt.sinks.beancount import (
    BeancountRenderError,
    _exact_unit_cost,
    render_beancount,
)
from jbt.sinks.parquet import (
    ParquetRenderError,
    render_parquet_tables,
)

if TYPE_CHECKING:
    from jbt.app.build import BuildResult

ROOT_EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
CHECKING_EXAMPLES = ROOT_EXAMPLES / "checking-card"
BROKERAGE_EXAMPLES = ROOT_EXAMPLES / "brokerage"


def test_checking_card_beancount_and_duckdb_tables(tmp_path: Path) -> None:
    init_project(tmp_path, entity="household")
    (tmp_path / "jbt.toml").write_text(
        'entity = "household"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.checking]\n"
        'name = "Checking"\n'
        'kind = "checking"\n'
        'currency = "USD"\n'
        'beancount = "Assets:Bank:Checking"\n'
        'opening = { date = 2026-01-01, amount = "100.00" }\n'
        "\n"
        "[accounts.card]\n"
        'name = "Card"\n'
        'kind = "card"\n'
        'currency = "USD"\n'
        'beancount = "Liabilities:Card"\n'
        'opening = { date = 2026-01-01, amount = "0.00" }\n'
        "\n"
        "[categories]\n"
        'income = { type = "income", beancount = "Income:General" }\n'
        'expenses = { type = "expense", beancount = "Expenses:General" }\n',
        encoding="utf-8",
    )
    (tmp_path / "rules.toml").write_text(
        "[[rule]]\n"
        'id = "income"\n'
        'contains = { description = "Invented income" }\n'
        'set = { category = "income" }\n'
        "\n"
        "[[rule]]\n"
        'id = "expense"\n'
        'contains = { description = "Invented expense" }\n'
        'set = { category = "expenses" }\n',
        encoding="utf-8",
    )
    import_paths(
        tmp_path,
        (CHECKING_EXAMPLES / "main.ofx", CHECKING_EXAMPLES / "prior.ofx"),
        bindings={"1": "checking", "2": "card"},
    )

    result = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert result.ok
    assert not result.uncategorized

    out_dir = publish_build(tmp_path, result, beancount=True)
    ledger_path = out_dir / "ledger.beancount"
    assert ledger_path.exists()
    ledger_text = ledger_path.read_text(encoding="utf-8")
    assert "Assets:Bank:Checking" in ledger_text
    assert "Liabilities:Card" in ledger_text
    assert "txn_id:" in ledger_text

    # Query the published Parquet tables directly with DuckDB.
    con = duckdb.connect()
    rows = con.execute(
        """
        SELECT p.account_id, p.commodity_id, SUM(p.amount) AS balance
        FROM read_parquet(?) p
        JOIN read_parquet(?) t
          ON p.txn_id = t.txn_id
        WHERE p.kind = 'position' AND t.state = 'recognized'
        GROUP BY p.account_id, p.commodity_id
        ORDER BY p.account_id
        """,
        [
            str(out_dir / "tables" / "postings.parquet"),
            str(out_dir / "tables" / "transactions.parquet"),
        ],
    ).fetchall()
    assert rows == [
        ("card", "USD", Decimal("6.0000000000")),
        ("checking", "USD", Decimal("108.0000000000")),
    ]


def _write_ibkr_config(root: Path, *, inventory: str) -> None:
    method = "AVERAGE" if inventory == "pooled" else "FIFO"
    (root / "jbt.toml").write_text(
        'entity = "household"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.ibkr]\n"
        'name = "IBKR Brokerage"\n'
        'kind = "brokerage"\n'
        'currency = "USD"\n'
        'basis = "trade_date"\n'
        'beancount = "Assets:Broker:Cash"\n'
        'beancount_holdings = { example = "Assets:Broker:Shares" }\n'
        'opening = { date = 2026-01-05, amount = "100.00" }\n'
        "opening_lots = [\n"
        '  { date = 2026-01-05, acquired = 2025-10-06, instrument = "example", '
        'units = "2", principal = "20.00", fees = "2.00", currency = "USD" }\n'
        "]\n"
        "\n"
        "[instruments.example]\n"
        'name = "Example Equity"\n'
        'kind = "equity"\n'
        'measurement = "cost"\n'
        f'method = "{method}"\n'
        f'inventory = "{inventory}"\n'
        'acquisition_fees = "capitalized"\n'
        'beancount = "EXMP"\n'
        'aliases = [{ scope = "ibkr-flex", token = "conid:70001" }]\n'
        "\n"
        "[categories]\n"
        'commission = { type = "expense", beancount = "Expenses:Broker:Commission" }\n',
        encoding="utf-8",
    )
    (root / "rules.toml").write_text(
        "[[rule]]\n"
        'id = "commissions"\n'
        'equals = { role = "commission" }\n'
        'set = { category = "commission" }\n',
        encoding="utf-8",
    )


def test_ibkr_flex_fifo_lots_beancount_and_duckdb(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_ibkr_config(tmp_path, inventory="individual")

    batch = import_paths(
        tmp_path,
        (
            BROKERAGE_EXAMPLES / "flex-opening.xml",
            BROKERAGE_EXAMPLES / "flex-activity.xml",
        ),
        bindings={"1": "ibkr"},
    )
    activity_item = batch.items[1]
    assert isinstance(activity_item, ArchivedItem)
    activity_entry = activity_item.entry

    result = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert result.ok
    assert format_decimal(result.account_totals["ibkr", "USD"]) == "114"
    assert format_decimal(result.account_totals["ibkr", "example"]) == "2"

    recon = {(r.account, r.commodity): r for r in result.reconciliations}
    assert recon["ibkr", "USD"].status == ReconciliationStatus.OK
    assert recon["ibkr", "example"].status == ReconciliationStatus.OK
    passed_sources = {
        (c.source_ref, c.symbol)
        for c in result.source_checks
        if c.status.value == "pass"
    }
    assert (activity_entry.reference, "USD") in passed_sources
    assert (activity_entry.reference, "conid:70001") in passed_sources

    out_dir = publish_build(tmp_path, result, beancount=True)
    ledger_text = (out_dir / "ledger.beancount").read_text(encoding="utf-8")
    # Opening lot unit cost = (20 + 2) / 2 = 11 USD; Jan 5 lot = 15 USD.
    assert "{11 USD, 2025-10-06}" in ledger_text
    assert "{15 USD, 2026-01-05}" in ledger_text

    # Query remaining lot basis and realized disposals in DuckDB.
    con = duckdb.connect()
    weights = con.execute(
        """
        SELECT amount, weight_amount, weight_commodity, txn_id FROM read_parquet(?)
        WHERE commodity_id = 'example' AND kind = 'position' ORDER BY amount
        """,
        [str(out_dir / "tables" / "postings.parquet")],
    ).fetchall()
    assert [row[:3] for row in weights] == [
        (-3, -37, "USD"),
        (2, 22, "USD"),
        (3, 45, "USD"),
    ]
    assert "[weight -37 USD]" in format_show(result, weights[0][3])
    rem_row = con.execute(
        """
        SELECT SUM(units), SUM(principal + capitalized_fees)
        FROM read_parquet(?)
        WHERE commodity_id = 'example'
        """,
        [str(out_dir / "tables" / "lots.parquet")],
    ).fetchone()
    assert rem_row is not None
    rem_units, rem_cost = rem_row
    assert rem_units == Decimal("2.0000000000")
    assert rem_cost == Decimal("30.0000000000")

    disp_row = con.execute(
        """
        SELECT SUM(units), SUM(cost_total), SUM(proceeds)
        FROM read_parquet(?)
        WHERE commodity_id = 'example'
        """,
        [str(out_dir / "tables" / "disposals.parquet")],
    ).fetchone()
    assert disp_row is not None
    disp_units, disp_cost, disp_proceeds = disp_row
    assert disp_units == Decimal("3.0000000000")
    assert disp_cost == Decimal("37.0000000000")
    assert disp_proceeds == Decimal("60.0000000000")

    _check_disposal_projection(result)


def test_calculated_gain_is_not_a_correction_target(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_ibkr_config(tmp_path, inventory="individual")
    activity = (BROKERAGE_EXAMPLES / "flex-activity.xml").read_text(encoding="utf-8")
    path = tmp_path / "no-fees.xml"
    path.write_text(
        activity.replace('endingCash="114.00"', 'endingCash="115.00"')
        .replace('netCash="59.00"', 'netCash="60.00"')
        .replace('ibCommission="-1.00"', 'ibCommission="0.00"'),
        encoding="utf-8",
    )
    import_paths(
        tmp_path,
        (BROKERAGE_EXAMPLES / "flex-opening.xml", path),
        bindings={"1": "ibkr"},
    )
    result = build_project(load_project(tmp_path), as_of=None)
    assert result.ok
    (sale,) = (e for e in result.book.resolution.events if e.when == date(2026, 1, 12))
    with pytest.raises(CorrectionError, match="no editable boundary"):
        fix_transaction(tmp_path, sale.identity.value, category="commission")
    with pytest.raises(CorrectionError, match="no editable boundary"):
        fix_transaction(
            tmp_path,
            sale.identity.value,
            splits=(SplitItem("commission", ExactDecimal.parse("-23")),),
        )
    assert not load_project(tmp_path).corrections


def test_ibkr_flex_average_cost_pool_and_beancount_rejection(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_ibkr_config(tmp_path, inventory="pooled")

    import_paths(
        tmp_path,
        (
            BROKERAGE_EXAMPLES / "flex-opening.xml",
            BROKERAGE_EXAMPLES / "flex-activity.xml",
        ),
        bindings={"1": "ibkr"},
    )

    result = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert result.ok
    assert format_decimal(result.account_totals["ibkr", "example"]) == "2"

    # Parquet tables succeed with pooled inventory recorded faithfully.
    out_dir = publish_build(tmp_path, result, beancount=False)
    con = duckdb.connect()
    kinds = {
        row[0]
        for row in con.execute(
            "SELECT DISTINCT inventory_kind FROM read_parquet(?)",
            [str(out_dir / "tables" / "lots.parquet")],
        ).fetchall()
    }
    assert "pooled" in kinds
    assert con.execute(
        "SELECT cost_total, book_gain FROM read_parquet(?)",
        [str(out_dir / "tables" / "disposals.parquet")],
    ).fetchall() == [(Decimal("40.20"), Decimal("18.80"))]

    # Beancount must explicitly reject pooled inventory rather than fabricating lots.
    with pytest.raises(BeancountRenderError, match="pooled inventory"):
        render_beancount(result, ())


def test_fidelity_and_vanguard_csv_import_and_unverified_reporting(
    tmp_path: Path,
) -> None:
    init_project(tmp_path)
    (tmp_path / "jbt.toml").write_text(
        'entity = "household"\n'
        'default_currency = "USD"\n'
        "\n"
        "[accounts.fidelity]\n"
        'name = "Fidelity"\n'
        'kind = "brokerage"\n'
        'currency = "USD"\n'
        'cash_currencies = ["CAD"]\n'
        "\n"
        "[accounts.vanguard]\n"
        'name = "Vanguard"\n'
        'kind = "brokerage"\n'
        'currency = "USD"\n'
        "\n"
        "[instruments.exmp]\n"
        'name = "Example Equity"\n'
        'aliases = ["ticker:EXMP", "ticker:EXMP:CA"]\n'
        "\n"
        "[instruments.synt]\n"
        'name = "Synthetic Equity"\n'
        'aliases = ["ticker:SYNT"]\n',
        encoding="utf-8",
    )

    f_item = import_paths(
        tmp_path,
        (BROKERAGE_EXAMPLES / "fidelity-history.csv",),
        bindings={"1": "fidelity"},
    ).items[0]
    assert isinstance(f_item, ArchivedItem)
    assert f_item.entry.importer == "fidelity-history"

    v_item = import_paths(
        tmp_path,
        (BROKERAGE_EXAMPLES / "vanguard-history.csv",),
        bindings={"1": "vanguard"},
    ).items[0]
    assert isinstance(v_item, ArchivedItem)
    assert v_item.entry.importer == "vanguard-history"

    result = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert format_decimal(result.account_totals["vanguard", "exmp"]) == "3.5"
    recon = {r.account: r for r in result.reconciliations}
    # Fidelity CSV has no balance points, so it must explicitly report UNVERIFIED.
    assert recon["fidelity"].status == ReconciliationStatus.UNVERIFIED


def _check_disposal_projection(result: BuildResult) -> None:
    first, second = result.book.disposals
    weight = next(w for w in result.book.weights if w.posting == first.change.posting)
    foreign_fee = replace(weight, commodity=SemanticKey("EUR"))
    mixed = replace(result.book, weights=(*result.book.weights, foreign_fee))
    with pytest.raises(ParquetRenderError, match="mixed weight currencies USD and EUR"):
        render_parquet_tables(replace(result, book=mixed), ())
    principal = "1000000000000000000.0000000001"
    zero = ExactDecimal.parse("0")
    sale = replace(
        second,
        cost_principal=ExactDecimal.parse(principal),
        cost_fees=zero,
        proceeds=Money(ExactDecimal.parse("1000000000000000001"), SemanticKey("USD")),
        fees=zero,
    )
    partial = replace(
        first,
        change=replace(first.change, units=ExactDecimal.parse(f"-{principal}")),
        cost_fees=None,
    )
    foreign = replace(
        second, proceeds=Money(second.proceeds.amount, SemanticKey("EUR"))
    )
    book = replace(result.book, disposals=(partial, sale))
    tables = render_parquet_tables(replace(result, book=book), ())
    rows = pq.read_table(pa.BufferReader(tables["tables/disposals.parquet"]))
    assert rows.select(["units", "cost_total", "book_gain"]).to_pydict() == {
        "units": [Decimal(principal), Decimal(1)],
        "cost_total": [None, Decimal(principal)],
        "book_gain": [None, Decimal("0.9999999999")],
    }
    cost, gain = foreign.cost_and_gain()
    assert cost is not None
    assert format_decimal(cost) == "15"
    assert gain is None

    overflow = replace(
        sale,
        cost_principal=ExactDecimal.parse("9" * 28),
        cost_fees=ExactDecimal.parse("1"),
    )
    with pytest.raises(ParquetRenderError, match="precision limit"):
        render_parquet_tables(
            replace(result, book=replace(book, disposals=(overflow,))), ()
        )


def test_beancount_rejects_directive_injection_in_tags_and_paths(
    tmp_path: Path,
) -> None:
    init_project(tmp_path)
    (tmp_path / "jbt.toml").write_text(
        'entity = "alice"\n'
        "[accounts.checking]\n"
        'kind = "checking"\n'
        'currency = "USD"\n'
        'beancount = "Assets:Checking\\nplugin \\"os\\""\n'
        'opening = { date = 2026-01-01, amount = "10.00" }\n',
        encoding="utf-8",
    )
    bad_account = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    with pytest.raises(BeancountRenderError, match="invalid Beancount account path"):
        render_beancount(bad_account, ())

    (tmp_path / "jbt.toml").write_text(
        'entity = "alice"\n'
        "[accounts.checking]\n"
        'kind = "checking"\n'
        'currency = "USD"\n'
        'beancount = "Assets:Checking"\n'
        'opening = { date = 2026-01-01, amount = "10.00" }\n'
        "[categories]\n"
        'food = { type = "expense", beancount = "Expenses:Food" }\n',
        encoding="utf-8",
    )
    (tmp_path / "manual.toml").write_text(
        "[[transaction]]\n"
        'id = "m1"\n'
        "date = 2026-01-02\n"
        'account = "checking"\n'
        'amount = "-5.00"\n'
        'category = "food"\n'
        'narration = "Lunch"\n',
        encoding="utf-8",
    )
    (tmp_path / "rules.toml").write_text(
        "[[rule]]\n"
        'id = "inject-tag"\n'
        'contains = { narration = "Lunch" }\n'
        'set = { tags = ["ok\\nplugin \\"os\\""] }\n',
        encoding="utf-8",
    )
    bad_tag = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    with pytest.raises(BeancountRenderError, match="invalid Beancount tag"):
        render_beancount(bad_tag, ())


def _write_action_project(
    root: Path,
    *,
    opening_lots: str,
    actions_toml: str,
    extra_instruments: str = "",
    measurement: str = "cost",
) -> None:
    (root / "jbt.toml").write_text(
        'entity = "alice"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.broker]\n"
        'name = "Broker"\n'
        'kind = "brokerage"\n'
        'currency = "USD"\n'
        'basis = "trade_date"\n'
        'beancount = "Assets:Broker:Cash"\n'
        'beancount_holdings = { parent = "Assets:Broker:Parent" }\n'
        'opening = { date = 2026-01-01, amount = "100.00" }\n'
        f"opening_lots = [\n{opening_lots}\n]\n"
        "\n"
        "[instruments.parent]\n"
        'name = "Parent Corp"\n'
        f'measurement = "{measurement}"\n'
        'method = "FIFO"\n'
        'inventory = "individual"\n'
        'acquisition_fees = "capitalized"\n'
        'beancount = "PRNT"\n'
        f"{extra_instruments}\n"
        f"{actions_toml}\n",
        encoding="utf-8",
    )


def test_corporate_actions_split_spinoff_and_roc_end_to_end(tmp_path: Path) -> None:
    _write_action_project(
        tmp_path,
        opening_lots=(
            '  { date = 2026-01-01, acquired = 2025-10-06, instrument = "parent", '
            'units = "2", principal = "20.00", fees = "2.00", currency = "USD" }'
        ),
        extra_instruments=(
            "\n[instruments.child]\n"
            'name = "Child Corp"\n'
            'measurement = "cost"\n'
            'method = "FIFO"\n'
            'inventory = "individual"\n'
            'acquisition_fees = "capitalized"\n'
            'beancount = "CHLD"\n'
        ),
        actions_toml=(
            "[[corporate_actions]]\n"
            'id = "jan-split"\n'
            'account = "broker"\n'
            'instrument = "parent"\n'
            'action = "split"\n'
            "date = 2026-01-05\n"
            'reason = "2-for-1 split"\n'
            "outputs = [\n"
            '  { id = "retained", instrument = "parent", '
            'numerator = "2", denominator = "1" }\n'
            "]\n"
            "\n"
            "[[corporate_actions]]\n"
            'id = "jan-spinoff"\n'
            'account = "broker"\n'
            'instrument = "parent"\n'
            'action = "spinoff"\n'
            "date = 2026-01-10\n"
            "outputs = [\n"
            '  { id = "parent", instrument = "parent", numerator = "1", '
            'denominator = "1", basis_fraction = "0.75" },\n'
            '  { id = "child", instrument = "child", numerator = "1", '
            'denominator = "2", basis_fraction = "0.25" },\n'
            "]\n"
            "\n"
            "[[corporate_actions]]\n"
            'id = "jan-roc"\n'
            'account = "broker"\n'
            'instrument = "child"\n'
            'action = "return_of_capital"\n'
            "date = 2026-01-15\n"
            'cash = { currency = "USD", total = "7.00" }\n'
        ),
    )

    result = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert result.ok
    assert format_decimal(result.account_totals["broker", "parent"]) == "4"
    tables = render_parquet_tables(result, ())
    assert "tables/postings.parquet" in tables
    assert format_decimal(result.account_totals["broker", "child"]) == "2"
    assert format_decimal(result.account_totals["broker", "USD"]) == "107"

    out_dir = publish_build(tmp_path, result, beancount=True)
    ledger_text = (out_dir / "ledger.beancount").read_text(encoding="utf-8")
    assert "2-for-1 split" in ledger_text

    # Child received 25% of $20 principal ($5) + $0.50 cap fees; $7 RoC exhausts
    # $5 principal and realizes $2 gain while keeping $0.50 capitalized fee.
    con = duckdb.connect()
    lots = con.execute(
        """
        SELECT commodity_id, SUM(units), SUM(principal), SUM(capitalized_fees)
        FROM read_parquet(?)
        GROUP BY commodity_id
        ORDER BY commodity_id
        """,
        [str(out_dir / "tables" / "lots.parquet")],
    ).fetchall()
    assert lots == [
        (
            "child",
            Decimal("2.0000000000"),
            Decimal("0.0000000000"),
            Decimal("0.5000000000"),
        ),
        (
            "parent",
            Decimal("4.0000000000"),
            Decimal("15.0000000000"),
            Decimal("1.5000000000"),
        ),
    ]

    disposals = con.execute(
        """
        SELECT commodity_id, cost_principal, cost_fees, cost_total, proceeds, book_gain
        FROM read_parquet(?)
        """,
        [str(out_dir / "tables" / "disposals.parquet")],
    ).fetchall()
    assert disposals == [
        (
            "child",
            Decimal("5.0000000000"),
            Decimal("0.0000000000"),
            Decimal("5.0000000000"),
            Decimal("7.0000000000"),
            Decimal("2.0000000000"),
        )
    ]


def test_corporate_actions_reverse_split_cash_in_lieu_and_merger_boot(
    tmp_path: Path,
) -> None:
    _write_action_project(
        tmp_path,
        opening_lots=(
            '  { date = 2026-01-01, acquired = 2025-10-06, instrument = "parent", '
            'units = "3", principal = "30.00", fees = "3.00", currency = "USD" }'
        ),
        extra_instruments=(
            "\n[instruments.acquirer]\n"
            'name = "Acquirer Corp"\n'
            'measurement = "cost"\n'
            'method = "FIFO"\n'
            'inventory = "individual"\n'
            'acquisition_fees = "capitalized"\n'
            'beancount = "ACQR"\n'
        ),
        actions_toml=(
            "[[corporate_actions]]\n"
            'id = "rev-split"\n'
            'account = "broker"\n'
            'instrument = "parent"\n'
            'action = "reverse_split"\n'
            "date = 2026-01-05\n"
            "outputs = [\n"
            '  { id = "consolidated", instrument = "parent", numerator = "1", '
            'denominator = "2", unit_increment = "1" }\n'
            "]\n"
            'cash = { currency = "USD", per_unit = "24.00" }\n'
            "\n"
            "[[corporate_actions]]\n"
            'id = "merger-boot"\n'
            'account = "broker"\n'
            'instrument = "parent"\n'
            'action = "merger"\n'
            "date = 2026-01-12\n"
            "outputs = [\n"
            '  { id = "acquirer", instrument = "acquirer", numerator = "2", '
            'denominator = "1", basis_fraction = "0.75" }\n'
            "]\n"
            'cash = { currency = "USD", total = "10.00" }\n'
        ),
    )

    result = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert result.ok
    # 3 shares -> 1 share + 0.5 frac * $24 = $12 cash;
    # then 1 share -> 2 acquirer + $10 boot.
    assert format_decimal(result.account_totals["broker", "parent"]) == "0"
    assert format_decimal(result.account_totals["broker", "acquirer"]) == "2"
    assert format_decimal(result.account_totals["broker", "USD"]) == "122"

    out_dir = publish_build(tmp_path, result, beancount=True)

    con = duckdb.connect()
    disposals = con.execute(
        """
        SELECT disposed_date, cost_principal, cost_fees, cost_total, proceeds, book_gain
        FROM read_parquet(?)
        ORDER BY disposed_date
        """,
        [str(out_dir / "tables" / "disposals.parquet")],
    ).fetchall()
    # Reverse split releases 1/3 of ($30 + $3) = $11 against $12 cash -> +$1 gain.
    # Merger retains 75% of ($20 + $2) = $16.50, releases $5.50 vs $10 -> +$4.50.
    assert disposals == [
        (
            date(2026, 1, 5),
            Decimal("10.0000000000"),
            Decimal("1.0000000000"),
            Decimal("11.0000000000"),
            Decimal("12.0000000000"),
            Decimal("1.0000000000"),
        ),
        (
            date(2026, 1, 12),
            Decimal("5.0000000000"),
            Decimal("0.5000000000"),
            Decimal("5.5000000000"),
            Decimal("10.0000000000"),
            Decimal("4.5000000000"),
        ),
    ]


def test_quantity_opening_cannot_discard_cost_basis(tmp_path: Path) -> None:
    _write_action_project(
        tmp_path,
        opening_lots=(
            '{ date = 2026-01-01, instrument = "parent", '
            'units = "2", principal = "20" }'
        ),
        measurement="quantity",
        actions_toml="",
    )
    with pytest.raises(ConfigError, match=r"opening_lots\[0\]: quantity-only"):
        load_config(tmp_path)


def test_quantity_only_split_succeeds_in_parquet_and_rejects_beancount(
    tmp_path: Path,
) -> None:
    _write_action_project(
        tmp_path,
        opening_lots='  { date = 2026-01-01, instrument = "parent", units = "2" }',
        measurement="quantity",
        actions_toml=(
            "[[corporate_actions]]\n"
            'id = "qty-split"\n'
            'account = "broker"\n'
            'instrument = "parent"\n'
            'action = "split"\n'
            "date = 2026-01-05\n"
            "outputs = [\n"
            '  { id = "retained", instrument = "parent", '
            'numerator = "2", denominator = "1" }\n'
            "]\n"
        ),
    )

    result = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert result.ok
    assert format_decimal(result.account_totals["broker", "parent"]) == "4"
    action = next(
        e for e in result.book.resolution.events if e.kind == EventKind.CORPORATE_ACTION
    )
    with pytest.raises(CorrectionError, match="edit its declaration"):
        fix_transaction(tmp_path, action.identity.value, narration="Split")
    with pytest.raises(BeancountRenderError, match="quantity-only corporate action"):
        render_beancount(result, ())


@pytest.mark.parametrize(
    ("toml_extra", "match"),
    [
        (
            (
                '[[corporate_actions]]\nid = "a"\naccount = "checking"\n'
                'instrument = "parent"\naction = "split"\ndate = 2026-01-05\n'
            ),
            "must be a brokerage account",
        ),
        (
            (
                '[[corporate_actions]]\nid = "a"\naccount = "broker"\n'
                'instrument = "missing"\naction = "split"\ndate = 2026-01-05\n'
            ),
            "unknown instrument",
        ),
        (
            (
                '[[corporate_actions]]\nid = "a"\naccount = "broker"\n'
                'instrument = "parent"\naction = "redenomination"\n'
                "date = 2026-01-05\n"
            ),
            "unsupported action 'redenomination'",
        ),
        (
            (
                '[[corporate_actions]]\nid = "a"\naccount = "broker"\n'
                'instrument = "parent"\naction = "return_of_capital"\n'
                "date = 2026-01-05\n"
                'cash = { currency = "EUR", total = "5.00" }\n'
            ),
            "not declared on accounts.broker",
        ),
        (
            (
                '[[corporate_actions]]\nid = "a"\naccount = "broker"\n'
                'instrument = "parent"\naction = "split"\ndate = 2026-01-05\n'
                'outputs = [{ id = "r", instrument = "parent", numerator = "2", '
                'denominator = "1", basis_currency = "USD" }]\n'
            ),
            "requires basis_fraction, basis_per_unit, or basis_total",
        ),
        (
            (
                '[[corporate_actions]]\nid = "a"\naccount = "broker"\n'
                'instrument = "parent"\naction = "split"\ndate = 2026-01-05\n'
                'outputs = [{ id = "cash", instrument = "parent", numerator = "2", '
                'denominator = "1" }]\n'
            ),
            "reserved for cash or basis effect keys",
        ),
        (
            (
                '[[corporate_actions]]\nid = "a"\naccount = "broker"\n'
                'instrument = "parent"\naction = "split"\ndate = 2026-01-05\n'
                'bogus = "x"\n'
            ),
            "unknown key",
        ),
        (
            (
                '[[corporate_actions]]\nid = "a"\naccount = "broker"\n'
                'instrument = "parent"\naction = "spinoff"\ndate = 2026-01-05\n'
                'outputs = [{ id = "r", instrument = "parent", numerator = "1", '
                'denominator = "1", basis_fraction = "0.5", basis_total = "10" }]\n'
            ),
            "specify at most one of 'basis_fraction'",
        ),
        (
            (
                '[[corporate_actions]]\nid = "a"\naccount = "broker"\n'
                'instrument = "parent"\naction = "return_of_capital"\n'
                "date = 2026-01-05\n"
                'cash = { currency = "USD", per_unit = "1.00", total = "5.00" }\n'
            ),
            "specify either 'per_unit' or 'total', not both",
        ),
        (
            (
                '[[corporate_actions]]\nid = "a"\naccount = "broker"\n'
                'instrument = "parent"\naction = "split"\ndate = 2026-01-05\n'
            ),
            "specify at least one output or cash effect",
        ),
    ],
)
def test_corporate_action_config_validation_rejects_invalid_entries(
    tmp_path: Path, toml_extra: str, match: str
) -> None:
    (tmp_path / "jbt.toml").write_text(
        'entity = "alice"\n'
        "[accounts.checking]\n"
        'kind = "checking"\n'
        'currency = "USD"\n'
        "[accounts.broker]\n"
        'kind = "brokerage"\n'
        'currency = "USD"\n'
        "[instruments.parent]\n"
        'name = "Parent"\n'
        f"{toml_extra}",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_corporate_action_blocks_when_account_holds_no_units(tmp_path: Path) -> None:
    _write_action_project(
        tmp_path,
        opening_lots="",
        actions_toml=(
            "[[corporate_actions]]\n"
            'id = "empty-split"\n'
            'account = "broker"\n'
            'instrument = "parent"\n'
            'action = "split"\n'
            "date = 2026-01-05\n"
            "outputs = [\n"
            '  { id = "retained", instrument = "parent", '
            'numerator = "2", denominator = "1" }\n'
            "]\n"
        ),
    )

    result = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert not result.ok
    assert any(
        f.blocking and f.code == FindingCode.ACTION_SCOPE
        for f in result.book.resolution.findings
    )


def test_beancount_rejects_non_terminating_unit_cost() -> None:
    with pytest.raises(BeancountRenderError, match="non-terminating unit cost"):
        _exact_unit_cost(ExactDecimal.parse("10.00"), ExactDecimal.parse("3"))
