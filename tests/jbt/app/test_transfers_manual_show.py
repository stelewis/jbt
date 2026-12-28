from __future__ import annotations

from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from jbt.app.build import build_project, load_project
from jbt.app.cli import cli
from jbt.app.corrections import CorrectionError
from jbt.app.formatters import format_show
from jbt.app.manual import SplitItem, manual_events
from jbt.app.transfers import TransferError, validate_transfer_pair
from jbt.app.workflows import (
    fix_transaction,
    init_project,
    link_transfer,
    publish_build,
)
from jbt.domain.ids import SemanticKey
from jbt.domain.numbers import ExactDecimal, format_decimal
from jbt.domain.quantity import EventState
from jbt.model.events import EventKind
from jbt.model.resolution import Resolution
from jbt.model.rules import enrich

if TYPE_CHECKING:
    from pathlib import Path

    from jbt.app.config import ProjectConfig
    from jbt.model.events import Event


def _setup_workspace(root: Path) -> None:
    init_project(root, entity="alice")
    (root / "jbt.toml").write_text(
        'entity = "alice"\n'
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
        "\n"
        "[accounts.cash]\n"
        'name = "Cash Wallet"\n'
        'kind = "checking"\n'
        'currency = "USD"\n'
        'beancount = "Assets:Cash"\n'
        'opening = { date = 2026-01-01, amount = "50.00" }\n'
        "\n"
        "[categories]\n"
        'groceries = { type = "expense", beancount = "Expenses:Food:Groceries" }\n'
        'household = { type = "expense", beancount = "Expenses:Household" }\n',
        encoding="utf-8",
    )


def test_rules_match_original_split_facts_and_claim_fields_in_order(
    tmp_path: Path,
) -> None:
    _setup_workspace(tmp_path)
    (tmp_path / "manual.toml").write_text(
        """[[transaction]]
id = "receipt"
date = 2026-01-10
account = "cash"
amount = "-12"
payee = "Market"
splits = [{category="household", amount="5"}, {category="household", amount="7"}]
""",
        encoding="utf-8",
    )
    (tmp_path / "rules.toml").write_text(
        """[[rule]]
id = "seven"
equals = {amount="7.00"}
set = {payee="Market", category="household", tags=["first"]}
[[rule]]
id = "both"
equals = {payee="Market"}
set = {payee="Other", category="groceries", narration="Sale", tags=["first","second"]}
[[rule]]
id = "not-original"
contains = {narration="Sale"}
set = {tags=["wrong"]}
""",
        encoding="utf-8",
    )
    project = load_project(tmp_path)
    events = manual_events(project.config, tmp_path)
    (event,) = enrich(Resolution(events, (), ()), project.rules).events
    assert (event.payee, event.narration, event.tags) == (
        "Market",
        "Sale",
        ("first", "second"),
    )
    assert [key.value for key in event.matched_rules] == ["seven", "both"]
    assert [leg.category for leg in event.legs[1:]] == [
        SemanticKey("groceries"),
        SemanticKey("household"),
    ]


def test_manual_add_conserving_split_and_show(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    runner = CliRunner()

    # Add a cash expense via CLI with a newline in narration, then split it.
    res = runner.invoke(
        cli,
        [
            "add",
            "--root",
            str(tmp_path),
            "--date",
            "2026-01-10",
            "--account",
            "cash",
            "--amount",
            "-25.00",
            "--payee",
            "Market",
            "--narration",
            "Weekly shop\nreceipt #1",
        ],
    )
    assert res.exit_code == 0

    # Invalid category in `jbt add` fails immediately without writing manual.toml.
    bad = runner.invoke(
        cli,
        [
            "add",
            "--root",
            str(tmp_path),
            "--date",
            "2026-01-11",
            "--account",
            "cash",
            "--amount",
            "-5.00",
            "--category",
            "nonexistent",
        ],
    )
    assert bad.exit_code == 2

    before = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert before.ok
    assert format_decimal(before.account_totals["cash", "USD"]) == "25"
    assert len(before.uncategorized) == 1
    txn_id = before.uncategorized[0].identity.value

    # Non-conserving split is rejected immediately.
    with pytest.raises(CorrectionError, match="splits sum"):
        fix_transaction(
            tmp_path,
            txn_id[-12:],
            splits=(
                SplitItem("groceries", ExactDecimal.parse("15.00")),
                SplitItem("household", ExactDecimal.parse("5.00")),
            ),
        )

    # Conserving split succeeds and renders valid Beancount.
    res = runner.invoke(
        cli,
        [
            "fix",
            txn_id[-12:],
            "--root",
            str(tmp_path),
            "--split",
            "groceries=18.00",
            "--split",
            "household=7.00",
            "--reason",
            "Split receipt",
        ],
    )
    assert res.exit_code == 0

    after = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert after.ok
    assert not after.uncategorized

    out_dir = publish_build(tmp_path, after, beancount=True)
    ledger = (out_dir / "ledger.beancount").read_text(encoding="utf-8")
    assert "Expenses:Food:Groceries" in ledger
    assert "Expenses:Household" in ledger

    # `jbt show` displays postings and applied corrections.
    shown = format_show(after, txn_id[-12:])
    assert "Market" in shown
    assert "category:groceries" in shown
    assert "category:household" in shown
    assert "corr-0001" in shown


def _check_ineligible_payments(
    config: ProjectConfig, out_txn: Event, in_txn: Event
) -> None:
    accounts = config.account_map()
    for invalid in (
        replace(in_txn, state=EventState.PENDING),
        replace(in_txn, kind=EventKind.OPENING),
    ):
        with pytest.raises(TransferError, match="cannot link"):
            validate_transfer_pair(out_txn, invalid, accounts=accounts)

    def shares(event: Event) -> Event:
        legs = tuple(replace(leg, commodity=SemanticKey("FUND")) for leg in event.legs)
        return replace(event, legs=legs)

    with pytest.raises(TransferError, match="cash position"):
        validate_transfer_pair(shares(out_txn), shares(in_txn), accounts=accounts)


def test_internal_transfer_link_and_conservation(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    (tmp_path / "manual.toml").write_text(
        "[[transaction]]\n"
        'id = "pay-card-out"\n'
        "date = 2026-01-15\n"
        'account = "checking"\n'
        'amount = "-40.00"\n'
        'narration = "Card payment"\n'
        "\n"
        "[[transaction]]\n"
        'id = "pay-card-in"\n'
        "date = 2026-01-16\n"
        'account = "card"\n'
        'amount = "40.00"\n'
        'narration = "Payment received"\n',
        encoding="utf-8",
    )

    before = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert len(before.uncategorized) == 2
    out_txn = next(
        e
        for e in before.uncategorized
        if any(leg.account and leg.account.value == "checking" for leg in e.legs)
    )
    in_txn = next(
        e
        for e in before.uncategorized
        if any(leg.account and leg.account.value == "card" for leg in e.legs)
    )

    _check_ineligible_payments(before.config, out_txn, in_txn)

    # Reversed direction (positive first) is rejected.
    with pytest.raises(TransferError, match="outgoing"):
        link_transfer(tmp_path, in_txn.identity.value, out_txn.identity.value)

    fix_transaction(tmp_path, out_txn.identity.value, category="groceries")
    with pytest.raises(TransferError, match="conflicts with classification"):
        link_transfer(tmp_path, out_txn.identity.value, in_txn.identity.value)
    corrections = tmp_path / "corrections.json"
    classified = corrections.read_bytes()
    corrections.unlink()

    link = link_transfer(
        tmp_path,
        out_txn.identity.value[-12:],
        in_txn.identity.value[-12:],
        reason="January card payoff",
    )
    assert link.id == "xfer-0001"
    corrections.write_bytes(classified)
    with pytest.raises(TransferError, match="conflicts with classification"):
        load_project(tmp_path)
    corrections.unlink()
    with pytest.raises(TransferError, match="conflicts with classification"):
        fix_transaction(tmp_path, in_txn.identity.value, category="groceries")
    assert not corrections.exists()

    # Double-linking an already-linked transaction is rejected.
    with pytest.raises(TransferError, match="already linked"):
        link_transfer(
            tmp_path,
            out_txn.identity.value[-12:],
            in_txn.identity.value[-12:],
        )

    after = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert after.ok
    assert not after.uncategorized
    assert format_decimal(after.account_totals["checking", "USD"]) == "60"
    assert format_decimal(after.account_totals["card", "USD"]) == "40"

    out_dir = publish_build(tmp_path, after, beancount=True)
    ledger = (out_dir / "ledger.beancount").read_text(encoding="utf-8")
    assert "Assets:Transfers:In-Transit" in ledger

    fix = fix_transaction(tmp_path, out_txn.identity.value, payee="Bank")
    project = load_project(tmp_path)
    assert build_project(project, as_of=date(2026, 1, 14)).ok
    between = build_project(project, as_of=date(2026, 1, 15))
    assert between.ok
    assert [e.payee for e in between.uncategorized] == ["Bank"]

    # Reassigning a manual entry preserves its ID and amount, not its review.
    path = tmp_path / "manual.toml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            'account = "checking"', 'account = "cash"'
        ),
        encoding="utf-8",
    )
    changed = build_project(load_project(tmp_path), as_of=None)
    assert not changed.ok
    assert [s.transfer_id for s in changed.stale_transfers] == [link.id]
    assert [s.correction_id for s in changed.stale_corrections] == [fix.id]
    assert len(changed.uncategorized) == 2
