from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner

from jbt.app.build import run_build
from jbt.app.cli import cli
from jbt.app.corrections import CorrectionError, load_corrections
from jbt.app.formatters import format_build_summary
from jbt.app.reconcile import ReconciliationStatus
from jbt.app.vault import VaultError, load_sources, vault_path
from jbt.app.workflows import fix_transaction, import_file, init_project
from jbt.domain.numbers import format_decimal
from jbt.domain.quantity import EventState

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "checking-card"


def _write_checking_card_config(
    root: Path, *, opening_mode: str = "from_source"
) -> None:
    if opening_mode == "from_source":
        checking_open = 'opening = { date = 2026-01-01, from_source = "prior" }'
        card_open = 'opening = { date = 2026-01-01, from_source = "prior" }'
    else:
        checking_open = 'opening = { date = 2026-01-01, amount = "100.00" }'
        card_open = 'opening = { date = 2026-01-01, amount = "0.00" }'
    (root / "jbt.toml").write_text(
        'entity = "household"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.checking]\n"
        'name = "Checking"\n'
        'kind = "checking"\n'
        'currency = "USD"\n'
        'beancount = "Assets:Bank:Checking"\n'
        f"{checking_open}\n"
        "\n"
        "[accounts.card]\n"
        'name = "Card"\n'
        'kind = "card"\n'
        'currency = "USD"\n'
        'beancount = "Liabilities:Card"\n'
        f"{card_open}\n"
        "\n"
        "[categories]\n"
        'income = { type = "income", beancount = "Income:General" }\n'
        'expenses = { type = "expense", beancount = "Expenses:General" }\n'
        'fees = { type = "expense", beancount = "Expenses:Bank:Fees" }\n',
        encoding="utf-8",
    )
    (root / "rules.toml").write_text(
        "[[rule]]\n"
        'id = "income-rule"\n'
        'contains = { description = "Invented income" }\n'
        'set = { category = "income" }\n',
        encoding="utf-8",
    )


def test_checking_card_workflow(tmp_path: Path) -> None:
    init_project(tmp_path, entity="household")
    _write_checking_card_config(tmp_path)

    entry_main, notes_main = import_file(
        tmp_path,
        EXAMPLES / "main.ofx",
        scope="bank-feed",
        bindings={"1": "checking", "2": "card"},
    )
    assert entry_main.importer == "ofx"
    assert len(entry_main.bindings) == 2
    assert any("-> checking" in line for line in notes_main)
    assert any("-> card" in line for line in notes_main)

    entry_prior, notes_prior = import_file(
        tmp_path,
        EXAMPLES / "prior.ofx",
        scope="bank-feed",
    )
    assert set(entry_prior.bindings.values()) == {"checking", "card"}
    assert not any("UNBOUND" in line for line in notes_prior)

    entry_dup, dup_notes = import_file(
        tmp_path,
        EXAMPLES / "main.ofx",
        scope="bank-feed",
    )
    assert entry_dup.sha256 == entry_main.sha256
    assert any("already imported" in line for line in dup_notes)

    result = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert result.ok
    assert format_decimal(result.account_totals["checking", "USD"]) == "108"
    assert format_decimal(result.account_totals["card", "USD"]) == "6"

    recon_map = {(r.account, r.commodity): r for r in result.reconciliations}
    assert recon_map["checking", "USD"].status == ReconciliationStatus.OK
    assert recon_map["card", "USD"].status == ReconciliationStatus.OK

    pending = [
        e for e in result.book.resolution.events if e.state == EventState.PENDING
    ]
    assert len(pending) == 1

    assert len(result.uncategorized) == 4
    summary = format_build_summary(result)
    assert "PASS" in summary
    assert "108" in summary
    assert "6" in summary


def test_guarded_fix_and_stale_detection(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_checking_card_config(tmp_path, opening_mode="explicit")
    import_file(
        tmp_path,
        EXAMPLES / "main.ofx",
        scope="bank-feed",
        bindings={"1": "checking", "2": "card"},
    )
    before = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert len(before.uncategorized) == 4
    target = before.uncategorized[0]

    corr = fix_transaction(
        tmp_path,
        target.identity.value[-12:],
        category="expenses",
        narration="Reviewed expense",
        reason="Checked bank receipt",
        as_of=date(2026, 1, 31),
    )
    assert corr.id == "corr-0001"

    after = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert after.ok
    assert len(after.uncategorized) == 3
    fixed = next(
        e for e in after.book.resolution.events if e.identity == target.identity
    )
    assert fixed.narration == "Reviewed expense"
    assert not fixed.is_unclassified

    corr_path = tmp_path / "corrections.json"
    data = json.loads(corr_path.read_text(encoding="utf-8"))
    data[0]["expected"]["amount"] = "-999.00"
    corr_path.write_text(json.dumps(data), encoding="utf-8")

    stale_run = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert not stale_run.ok
    assert len(stale_run.stale_corrections) == 1
    assert stale_run.stale_corrections[0].correction_id == "corr-0001"


def test_reconciliation_fail_and_unverified_are_explicit(tmp_path: Path) -> None:
    init_project(tmp_path)
    (tmp_path / "jbt.toml").write_text(
        'entity = "household"\n'
        "[accounts.checking]\n"
        'kind = "checking"\n'
        'currency = "USD"\n'
        'opening = { date = 2026-01-01, amount = "90.00" }\n'
        "[accounts.cash]\n"
        'kind = "checking"\n'
        'currency = "USD"\n',
        encoding="utf-8",
    )
    import_file(
        tmp_path,
        EXAMPLES / "main.ofx",
        scope="bank-feed",
        bindings={"1": "checking", "2": None},
    )
    result = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert not result.ok
    recon = {r.account: r for r in result.reconciliations}
    assert recon["checking"].status == ReconciliationStatus.FAIL
    assert recon["checking"].difference is not None
    assert format_decimal(recon["checking"].difference) == "-10"
    assert recon["cash"].status == ReconciliationStatus.UNVERIFIED


def test_vault_and_correction_boundary_errors(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_checking_card_config(tmp_path, opening_mode="explicit")
    entry, _ = import_file(
        tmp_path,
        EXAMPLES / "main.ofx",
        scope="bank-feed",
        bindings={"1": "checking", "2": "card"},
    )
    vault_path(tmp_path, entry.sha256).write_bytes(b"corrupted")
    with pytest.raises(VaultError, match="corrupt vault object"):
        run_build(tmp_path, as_of=date(2026, 1, 31))

    (tmp_path / "sources.json").write_text('[{"bad": 1}]', encoding="utf-8")
    with pytest.raises(VaultError, match="reference"):
        load_sources(tmp_path)

    with pytest.raises(VaultError, match="invalid SHA-256"):
        vault_path(tmp_path, "../../etc/passwd")

    (tmp_path / "corrections.json").write_text('[{"bad": 1}]', encoding="utf-8")
    with pytest.raises(CorrectionError, match=r"corrections\.json\[0\]\.set"):
        load_corrections(tmp_path)


def test_rebind_and_opening_only_unverified(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_checking_card_config(tmp_path, opening_mode="from_source")

    # Import prior.ofx with no bindings first, then rebind via a second import.
    unbound, _ = import_file(tmp_path, EXAMPLES / "prior.ofx", scope="bank-feed")
    assert not unbound.bindings
    rebound, _ = import_file(
        tmp_path,
        EXAMPLES / "prior.ofx",
        scope="bank-feed",
        bindings={"1": "checking", "2": "card"},
    )
    assert set(rebound.bindings.values()) == {"checking", "card"}
    # Re-importing identical bytes under another reference does not duplicate entries.
    dup, _ = import_file(
        tmp_path, EXAMPLES / "prior.ofx", scope="bank-feed", reference="other"
    )
    assert dup.reference == rebound.reference
    assert len(load_sources(tmp_path)) == 1

    # With only the opening-date assertion and no subsequent balance point,
    # both accounts must explicitly report UNVERIFIED rather than being omitted.
    result = run_build(tmp_path, as_of=date(2026, 1, 31))
    recon = {(r.account, r.commodity): r for r in result.reconciliations}
    assert recon["checking", "USD"].status == ReconciliationStatus.UNVERIFIED
    assert recon["card", "USD"].status == ReconciliationStatus.UNVERIFIED


def test_cli_interactive_import_and_json_build(tmp_path: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(cli, ["init", "--root", str(tmp_path), "--entity", "family"])
    assert res.exit_code == 0
    _write_checking_card_config(tmp_path)

    # Interactive prompt binds both sections without needing --bind flags!
    res = runner.invoke(
        cli,
        [
            "import",
            "--root",
            str(tmp_path),
            "--scope",
            "bank-feed",
            str(EXAMPLES / "main.ofx"),
        ],
        input="checking\ncard\n",
    )
    assert res.exit_code == 0
    assert "-> checking" in res.output
    assert "-> card" in res.output

    # Second import remembers both bindings with zero prompts.
    res = runner.invoke(
        cli,
        [
            "import",
            "--root",
            str(tmp_path),
            "--scope",
            "bank-feed",
            "--no-prompt",
            str(EXAMPLES / "prior.ofx"),
        ],
    )
    assert res.exit_code == 0

    res = runner.invoke(
        cli,
        ["build", "--root", str(tmp_path), "--as-of", "2026-01-31", "--json"],
    )
    assert res.exit_code == 0
    payload = json.loads(res.output)
    assert payload["ok"] is True
    assert payload["accounts"]["checking:USD"] == "108"
    assert payload["accounts"]["card:USD"] == "6"
