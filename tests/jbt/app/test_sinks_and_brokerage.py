from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from beancount import loader

from jbt.app.build import run_build
from jbt.app.reconcile import ReconciliationStatus
from jbt.app.workflows import import_file, init_project, publish_build
from jbt.domain.ids import SemanticKey
from jbt.domain.inventory import Money
from jbt.domain.numbers import format_decimal
from jbt.model.booking.records import Components
from jbt.sinks.beancount import BeancountRenderError, render_beancount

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
        'opening = { date = 2026-01-01, from_source = "prior" }\n'
        "\n"
        "[accounts.card]\n"
        'name = "Card"\n'
        'kind = "card"\n'
        'currency = "USD"\n'
        'beancount = "Liabilities:Card"\n'
        'opening = { date = 2026-01-01, from_source = "prior" }\n'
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
    import_file(
        tmp_path,
        CHECKING_EXAMPLES / "main.ofx",
        scope="bank-feed",
        bindings={"1": "checking", "2": "card"},
    )
    import_file(tmp_path, CHECKING_EXAMPLES / "prior.ofx", scope="bank-feed")

    result = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert result.ok
    assert not result.uncategorized

    out_dir = publish_build(tmp_path, result, beancount=True)
    ledger_path = out_dir / "ledger.beancount"
    assert ledger_path.exists()
    ledger_text = ledger_path.read_text(encoding="utf-8")
    _, errors, _ = loader.load_string(ledger_text)
    assert errors == []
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


def _write_ibkr_config(root: Path, *, inventory: str = "individual") -> None:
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
        'opening = { date = 2026-01-05, from_source = "flex-opening" }\n'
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
        'aliases = [{ scope = "ibkr-feed", token = "conid:70001" }]\n'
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

    import_file(
        tmp_path,
        BROKERAGE_EXAMPLES / "flex-opening.xml",
        scope="ibkr-feed",
        bindings={"1": "ibkr"},
    )
    import_file(
        tmp_path,
        BROKERAGE_EXAMPLES / "flex-activity.xml",
        scope="ibkr-feed",
    )

    result = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert result.ok
    assert format_decimal(result.account_totals["ibkr", "USD"]) == "114"
    assert format_decimal(result.account_totals["ibkr", "example"]) == "2"

    recon = {(r.account, r.commodity): r for r in result.reconciliations}
    assert recon["ibkr", "USD"].status == ReconciliationStatus.OK
    assert recon["ibkr", "example"].status == ReconciliationStatus.OK

    out_dir = publish_build(tmp_path, result, beancount=True)
    ledger_text = (out_dir / "ledger.beancount").read_text(encoding="utf-8")
    _, errors, _ = loader.load_string(ledger_text)
    assert errors == []
    # Opening lot unit cost = (20 + 2) / 2 = 11 USD; Jan 5 lot = 15 USD.
    assert "{11 USD, 2025-10-06}" in ledger_text
    assert "{15 USD, 2026-01-05}" in ledger_text

    # Query remaining lot basis and realized disposals in DuckDB.
    con = duckdb.connect()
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


def test_ibkr_flex_average_cost_pool_and_beancount_rejection(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_ibkr_config(tmp_path, inventory="pooled")

    import_file(
        tmp_path,
        BROKERAGE_EXAMPLES / "flex-opening.xml",
        scope="ibkr-feed",
        bindings={"1": "ibkr"},
    )
    import_file(
        tmp_path,
        BROKERAGE_EXAMPLES / "flex-activity.xml",
        scope="ibkr-feed",
    )

    result = run_build(tmp_path, as_of=date(2026, 1, 31))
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

    # Beancount must explicitly reject pooled inventory rather than fabricating lots.
    with pytest.raises(BeancountRenderError, match="pooled inventory"):
        render_beancount(result)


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

    f_entry, _ = import_file(
        tmp_path,
        BROKERAGE_EXAMPLES / "fidelity-history.csv",
        bindings={"1": "fidelity"},
    )
    assert f_entry.importer == "fidelity-history"

    v_entry, _ = import_file(
        tmp_path,
        BROKERAGE_EXAMPLES / "vanguard-history.csv",
        bindings={"1": "vanguard"},
    )
    assert v_entry.importer == "vanguard-history"

    result = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert format_decimal(result.account_totals["vanguard", "exmp"]) == "3.5"
    recon = {r.account: r for r in result.reconciliations}
    # Fidelity CSV has no balance points, so it must explicitly report UNVERIFIED.
    assert recon["fidelity"].status == ReconciliationStatus.UNVERIFIED


def test_disposals_parquet_preserves_null_for_unknown_basis(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_ibkr_config(tmp_path, inventory="individual")
    import_file(
        tmp_path,
        BROKERAGE_EXAMPLES / "flex-opening.xml",
        scope="ibkr-feed",
        bindings={"1": "ibkr"},
    )
    import_file(
        tmp_path,
        BROKERAGE_EXAMPLES / "flex-activity.xml",
        scope="ibkr-feed",
    )

    result = run_build(tmp_path, as_of=date(2026, 1, 31))
    d0, d1 = result.book.disposals[:2]
    unknown_basis = replace(
        d0,
        change=replace(
            d0.change,
            components=Components(
                principal=None, capitalized_fee=None, expensed_fee=None
            ),
        ),
    )
    cross_ccy = replace(
        d1,
        proceeds=Money(d1.proceeds.amount, SemanticKey("EUR")),
    )
    patched = replace(
        result, book=replace(result.book, disposals=(unknown_basis, cross_ccy))
    )

    out_dir = publish_build(tmp_path, patched, beancount=False)
    con = duckdb.connect()
    rows = con.execute(
        """
        SELECT cost_principal, cost_total, proceeds_currency, book_gain
        FROM read_parquet(?)
        ORDER BY proceeds_currency DESC
        """,
        [str(out_dir / "tables" / "disposals.parquet")],
    ).fetchall()
    assert rows[0] == (None, None, "USD", None)
    assert rows[1][2] == "EUR"
    assert rows[1][3] is None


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
    bad_account = run_build(tmp_path, as_of=date(2026, 1, 31))
    with pytest.raises(BeancountRenderError, match="invalid Beancount account path"):
        render_beancount(bad_account)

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
    bad_tag = run_build(tmp_path, as_of=date(2026, 1, 31))
    with pytest.raises(BeancountRenderError, match="invalid Beancount tag"):
        render_beancount(bad_tag)
