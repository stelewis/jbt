from __future__ import annotations

import fcntl
import json
from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner

from jbt.app.build import build_project, load_project
from jbt.app.cli import cli
from jbt.app.config import ConfigError, load_config
from jbt.app.corrections import CorrectionError, load_corrections
from jbt.app.formatters import (
    build_json,
    format_build_summary,
    format_review,
    format_show,
    review_json,
)
from jbt.app.imports import ArchivedItem, ArchiveStatus, import_paths
from jbt.app.manifests import ManifestError
from jbt.app.reconcile import ReconciliationStatus
from jbt.app.rules import load_rules
from jbt.app.transfers import TransferError
from jbt.app.vault import (
    VaultError,
    load_sources,
    project_lock,
    publish_outputs,
    vault_path,
)
from jbt.app.workflows import (
    BuildBlockedError,
    fix_transaction,
    init_project,
    link_transfer,
    publish_build,
)
from jbt.checks.coverage import CoverageReason, Period
from jbt.checks.results import CheckStatus
from jbt.domain.numbers import format_decimal
from jbt.domain.quantity import EventState
from jbt.domain.time import TimeRole
from jbt.model.findings import FindingCode
from jbt.sinks.beancount import BeancountRenderError, render_beancount

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "checking-card"


def _write_checking_card_config(root: Path) -> None:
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
        'expenses = { type = "expense", beancount = "Expenses:General" }\n'
        'fees = { type = "expense", beancount = "Expenses:Bank:Fees" }\n',
        encoding="utf-8",
    )
    (root / "rules.toml").write_text(
        "[[rule]]\n"
        'id = "income-rule"\n'
        'equals = { event_kind = "transaction", event_state = "recognized" }\n'
        'in = { review_state = ["unreviewed"] }\n'
        'contains = { description = "Invented income" }\n'
        'set = { category = "income", review = "reviewed" }\n',
        encoding="utf-8",
    )


def test_undated_build_requires_horizon_only_for_dated_decisions(
    tmp_path: Path,
) -> None:
    init_project(tmp_path)
    result = build_project(load_project(tmp_path), as_of=None)
    assert result.ok
    assert build_json(result)["as_of"] is None
    assert "without dated evidence" in format_build_summary(result)

    (tmp_path / "jbt.toml").write_text(
        'entity = "household"\n[accounts.bank]\nkind = "checking"\n'
        'coverage = { cadence = "monthly", start = 2026-01-01 }\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="--as-of"):
        build_project(load_project(tmp_path), as_of=None)
    assert not build_project(load_project(tmp_path), as_of=date(2026, 2, 28)).ok


def test_checking_card_workflow(tmp_path: Path) -> None:
    init_project(tmp_path, entity="household")
    _write_checking_card_config(tmp_path)

    main_item = import_paths(
        tmp_path,
        (EXAMPLES / "main.ofx",),
        bindings={"1": "checking", "2": "card"},
    ).items[0]
    assert isinstance(main_item, ArchivedItem)
    entry_main = main_item.entry
    assert entry_main.importer == "ofx"
    assert entry_main.reference == "checking+card/2026-01-01..2026-01-31"
    assert len(entry_main.bindings) == 2
    assert any("-> checking" in line for line in main_item.notes)
    assert any("-> card" in line for line in main_item.notes)

    prior_item = import_paths(tmp_path, (EXAMPLES / "prior.ofx",)).items[0]
    assert isinstance(prior_item, ArchivedItem)
    assert prior_item.entry.reference == "checking+card/2025-12-31"
    assert set(prior_item.entry.bindings.values()) == {"checking", "card"}
    assert not any("UNBOUND" in line for line in prior_item.notes)

    dup_item = import_paths(tmp_path, (EXAMPLES / "main.ofx",)).items[0]
    assert isinstance(dup_item, ArchivedItem)
    assert dup_item.status == ArchiveStatus.ALREADY_ARCHIVED
    assert dup_item.entry.sha256 == entry_main.sha256

    result = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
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
    assert pending[0].effective_role == TimeRole.INITIATED
    assert pending[0].when == date(2026, 1, 24)

    assert len(result.uncategorized) == 4
    income = next(e for e in result.book.resolution.events if e.matched_rules)
    assert "Review:      reviewed" in format_show(result, income.identity.value)
    summary = format_build_summary(result)
    assert "PASS" in summary
    assert "108" in summary
    assert "6" in summary


def test_guarded_fix_preserves_existing_decisions(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_checking_card_config(tmp_path)
    import_paths(
        tmp_path,
        (EXAMPLES / "main.ofx",),
        bindings={"1": "checking", "2": "card"},
    )
    before = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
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

    after = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert after.ok
    assert len(after.uncategorized) == 3
    fixed = next(
        e for e in after.book.resolution.events if e.identity == target.identity
    )
    assert fixed.narration == "Reviewed expense"
    assert not fixed.is_unclassified

    corr_path = tmp_path / "corrections.json"
    data = json.loads(corr_path.read_text(encoding="utf-8"))
    data[0]["set"]["catgeory"] = "fees"
    original = json.dumps(data).encode()
    corr_path.write_bytes(original)
    with pytest.raises(ManifestError, match=r"set: unknown key.*catgeory"):
        fix_transaction(tmp_path, target.identity.value, category="fees")
    assert corr_path.read_bytes() == original

    del data[0]["set"]["catgeory"]
    data[0]["id"] = "corr-0002"
    corr_path.write_text(json.dumps(data * 2), encoding="utf-8")
    with pytest.raises(ManifestError, match="duplicate id"):
        load_corrections(tmp_path, before.config)
    corr_path.write_text(json.dumps(data), encoding="utf-8")
    added = fix_transaction(tmp_path, target.identity.value, payee="Market")
    assert added.id == "corr-0003"
    assert [c.id for c in load_corrections(tmp_path, before.config)] == [
        "corr-0002",
        "corr-0003",
    ]


def test_init_does_not_overwrite_surviving_decisions(tmp_path: Path) -> None:
    path = tmp_path / "corrections.json"
    path.write_bytes(b'[{"id":"keep"}]')
    with pytest.raises(ConfigError, match="already exists"):
        init_project(tmp_path)
    assert path.read_bytes() == b'[{"id":"keep"}]'
    assert not (tmp_path / "jbt.toml").exists()


def test_closed_inputs_reject_misspelled_policy_and_invalid_references(
    tmp_path: Path,
) -> None:
    path = tmp_path / "jbt.toml"
    path.write_text(
        'entity="alice"\n[accounts.cash]\nkind="checking"\ncoverge={cadence="monthly"}\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=r"accounts.cash: unknown key.*coverge"):
        load_config(tmp_path)
    _write_checking_card_config(tmp_path)
    config = load_config(tmp_path)
    (tmp_path / "rules.toml").write_text(
        '[[rule]]\nid="unused"\nequals={account="checking"}\nset={category="typo"}',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="unknown category 'typo'"):
        load_rules(tmp_path, config)


def test_project_lock_excludes_another_writer(tmp_path: Path) -> None:
    with (
        project_lock(tmp_path),
        (tmp_path / ".jbt.lock").open("rb") as other,
        pytest.raises(BlockingIOError),
    ):
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_failed_staging_or_install_preserves_previous_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "old").write_bytes(b"previous")
    files = {"new": b"replacement"}

    def reject(staging: Path) -> None:
        assert (staging / "new").read_bytes() == b"replacement"
        message = "invalid staged ledger"
        raise BeancountRenderError(message)

    with pytest.raises(BeancountRenderError, match="invalid staged ledger"):
        publish_outputs(tmp_path, files, symlinks={}, validate_staging=reject)
    assert (out / "old").read_bytes() == b"previous"

    rename = Path.rename

    def fail_install(path: Path, target: Path) -> Path:
        if target == out and (path / "new").exists():
            message = "install failed"
            raise OSError(message)
        return rename(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_install)
        with pytest.raises(VaultError, match="install failed"):
            publish_outputs(tmp_path, files, symlinks={}, validate_staging=None)
    assert (out / "old").read_bytes() == b"previous"
    publish_outputs(tmp_path, files, symlinks={}, validate_staging=None)
    assert not (out / "old").exists()
    assert (out / "new").read_bytes() == b"replacement"


def test_corrupt_vault_and_invalid_source_manifest(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_checking_card_config(tmp_path)
    item = import_paths(
        tmp_path,
        (EXAMPLES / "main.ofx",),
        bindings={"1": "checking", "2": "card"},
    ).items[0]
    assert isinstance(item, ArchivedItem)
    vault_path(tmp_path / "vault", item.entry.sha256).write_bytes(b"corrupted")
    with pytest.raises(VaultError, match="corrupt vault object"):
        build_project(load_project(tmp_path), as_of=date(2026, 1, 31))

    (tmp_path / "sources.json").write_text(
        '[{"bindings":{"section":"checking","section":null}}]', encoding="utf-8"
    )
    with pytest.raises(ManifestError, match="duplicate JSON key 'section'"):
        load_sources(tmp_path)

    with pytest.raises(VaultError, match="invalid SHA-256"):
        vault_path(tmp_path / "vault", "../../etc/passwd")


def test_rebind_and_opening_only_unverified(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_checking_card_config(tmp_path)

    # Explicit import without resolving all sections is rejected rather than archived.
    with pytest.raises(VaultError, match="unbound section"):
        import_paths(tmp_path, (EXAMPLES / "prior.ofx",))
    assert load_sources(tmp_path) == ()

    # Import with section 2 ignored, then rebind section 2 to card.
    initial = import_paths(
        tmp_path,
        (EXAMPLES / "prior.ofx",),
        bindings={"1": "checking", "2": None},
    ).items[0]
    assert isinstance(initial, ArchivedItem)
    assert initial.entry.bindings[next(iter(initial.entry.bindings))] == "checking"
    rebound = import_paths(
        tmp_path,
        (EXAMPLES / "prior.ofx",),
        bindings={"1": "checking", "2": "card"},
    ).items[0]
    assert isinstance(rebound, ArchivedItem)
    assert set(rebound.entry.bindings.values()) == {"checking", "card"}
    # Re-importing identical bytes does not duplicate entries.
    dup = import_paths(tmp_path, (EXAMPLES / "prior.ofx",)).items[0]
    assert isinstance(dup, ArchivedItem)
    assert dup.entry.reference == rebound.entry.reference
    assert len(load_sources(tmp_path)) == 1

    # With only the opening-date assertion and no subsequent balance point,
    # both accounts must explicitly report UNVERIFIED rather than being omitted.
    result = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    recon = {(r.account, r.commodity): r for r in result.reconciliations}
    assert recon["checking", "USD"].status == ReconciliationStatus.UNVERIFIED
    assert recon["card", "USD"].status == ReconciliationStatus.UNVERIFIED


def test_ignored_section_does_not_suppress_another_download(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_checking_card_config(tmp_path)
    import_paths(
        tmp_path, (EXAMPLES / "prior.ofx",), bindings={"1": "checking", "2": None}
    )
    import_paths(
        tmp_path, (EXAMPLES / "main.ofx",), bindings={"1": "checking", "2": "card"}
    )
    result = build_project(load_project(tmp_path), as_of=None)
    assert result.ok
    assert format_decimal(result.account_totals["card", "USD"]) == "6"

    import_paths(
        tmp_path, (EXAMPLES / "prior.ofx",), bindings={"1": "checking", "2": "checking"}
    )
    conflict = build_project(load_project(tmp_path), as_of=None)
    assert not conflict.ok
    assert any(
        f.code == FindingCode.AMBIGUOUS_BINDING
        for f in conflict.book.resolution.findings
    )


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


_FID_HEADER = (
    "Run Date,Account,Account Number,Action,Symbol,Description,Type,"
    "Exchange Quantity,Exchange Currency,Currency,Price,Quantity,"
    "Exchange Rate,Commission,Fees,Accrued Interest,Amount,Settlement Date\n"
)


def _fid_buy(run_date: str, settle_date: str) -> str:
    return (
        f"{run_date},Individual,Z1,YOU BOUGHT ACME CORP (ACME) (Cash),"
        f"ACME,ACME CORP,Cash,,,USD,100.00,1,,0.00,0.00,,-100.00,{settle_date}\n"
    )


def _ofx_bank(
    start: str,
    end: str,
    txns: str,
    *,
    bal_amt: str = "100.00",
    bal_dt: str | None = None,
    acct_id: str = "CHK-1",
) -> str:
    dtasof = bal_dt or end
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<?OFX OFXHEADER="200" VERSION="220" SECURITY="NONE" '
        'OLDFILEUID="NONE" NEWFILEUID="NONE"?>\n'
        "<OFX><BANKMSGSRSV1><STMTTRNRS><TRNUID>1</TRNUID>"
        "<STATUS><CODE>0</CODE><SEVERITY>INFO</SEVERITY></STATUS><STMTRS>"
        "<CURDEF>USD</CURDEF>"
        f"<BANKACCTFROM><BANKID>0001</BANKID><ACCTID>{acct_id}</ACCTID>"
        "<ACCTTYPE>CHECKING</ACCTTYPE></BANKACCTFROM>"
        f"<BANKTRANLIST><DTSTART>{start}</DTSTART><DTEND>{end}</DTEND>"
        f"{txns}"
        "</BANKTRANLIST>"
        f"<LEDGERBAL><BALAMT>{bal_amt}</BALAMT><DTASOF>{dtasof}</DTASOF></LEDGERBAL>"
        "</STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>\n"
    )


def test_source_stated_revisions_replace_delete_and_stale_corrections(
    tmp_path: Path,
) -> None:
    init_project(tmp_path)
    (tmp_path / "jbt.toml").write_text(
        'entity = "household"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.checking]\n"
        'name = "Checking"\n'
        'kind = "checking"\n'
        'currency = "USD"\n'
        'opening = { date = 2026-01-01, amount = "100.00" }\n'
        "\n"
        "[accounts.savings]\n"
        'name = "Savings"\n'
        'kind = "savings"\n'
        'currency = "USD"\n'
        'opening = { date = 2026-01-01, amount = "0.00" }\n'
        "\n"
        "[categories]\n"
        'expenses = { type = "expense" }\n',
        encoding="utf-8",
    )

    orig_path = tmp_path / "jan-v1.ofx"
    orig_path.write_text(
        _ofx_bank(
            "20260101",
            "20260201",
            (
                "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260110</DTPOSTED>"
                "<TRNAMT>-20.00</TRNAMT><FITID>orig-1</FITID><NAME>Cafe</NAME></STMTTRN>"
                "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260112</DTPOSTED>"
                "<TRNAMT>-10.00</TRNAMT><FITID>orig-2</FITID>"
                "<NAME>Erroneous Transfer</NAME></STMTTRN>"
            ),
            bal_amt="70.00",
            bal_dt="20260131",
        ),
        encoding="utf-8",
    )
    sav_path = tmp_path / "sav-v1.ofx"
    sav_path.write_text(
        _ofx_bank(
            "20260101",
            "20260201",
            (
                "<STMTTRN><TRNTYPE>CREDIT</TRNTYPE><DTPOSTED>20260112</DTPOSTED>"
                "<TRNAMT>10.00</TRNAMT><FITID>sav-in</FITID>"
                "<NAME>Transfer In</NAME></STMTTRN>"
            ),
            bal_amt="10.00",
            bal_dt="20260131",
            acct_id="SAV-1",
        ),
        encoding="utf-8",
    )
    import_paths(tmp_path, (orig_path,), bindings={"1": "checking"})
    import_paths(tmp_path, (sav_path,), bindings={"1": "savings"})
    initial = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert initial.ok
    assert format_decimal(initial.account_totals["checking", "USD"]) == "70"

    by_desc = {
        e.description: e.identity.value
        for e in initial.book.resolution.events
        if e.description is not None
    }
    fix_transaction(tmp_path, by_desc["Cafe"], category="expenses")
    fix_transaction(tmp_path, by_desc["Erroneous Transfer"], payee="Bank")
    link_transfer(tmp_path, by_desc["Erroneous Transfer"], by_desc["Transfer In"])

    # Revised statement replaces orig-1 (-20 -> -25) and deletes orig-2 (retracted).
    rev_path = tmp_path / "jan-v2.ofx"
    rev_path.write_text(
        _ofx_bank(
            "20260101",
            "20260201",
            (
                "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260110</DTPOSTED>"
                "<TRNAMT>-25.00</TRNAMT><FITID>rev-1</FITID>"
                "<CORRECTFITID>orig-1</CORRECTFITID>"
                "<CORRECTACTION>REPLACE</CORRECTACTION><NAME>Cafe</NAME></STMTTRN>"
                "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260112</DTPOSTED>"
                "<TRNAMT>0.00</TRNAMT><FITID>del-2</FITID>"
                "<CORRECTFITID>orig-2</CORRECTFITID>"
                "<CORRECTACTION>DELETE</CORRECTACTION>"
                "<NAME>Erroneous Transfer</NAME></STMTTRN>"
            ),
            bal_amt="75.00",
            bal_dt="20260201000000[0:GMT]",
        ),
        encoding="utf-8",
    )
    import_paths(tmp_path, (rev_path,))

    revised = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert not revised.ok
    with pytest.raises(BuildBlockedError, match="blocking findings"):
        publish_build(tmp_path, revised, beancount=False)
    assert not (tmp_path / "out").exists()
    # Canonical balance reflects 100 - 25 = 75 (orig-2 is retracted).
    assert format_decimal(revised.account_totals["checking", "USD"]) == "75"
    events_by_id = {e.identity.value: e for e in revised.book.resolution.events}
    assert events_by_id[by_desc["Cafe"]].state == EventState.RECOGNIZED
    assert events_by_id[by_desc["Erroneous Transfer"]].state == EventState.RETRACTED
    stale_by_txn = {s.txn_id: s.reason for s in revised.stale_corrections}
    assert set(stale_by_txn) == {by_desc["Cafe"], by_desc["Erroneous Transfer"]}
    assert "target changed" in stale_by_txn[by_desc["Cafe"]]
    assert "retracted" in stale_by_txn[by_desc["Erroneous Transfer"]]
    assert len(revised.stale_transfers) == 1
    assert "retracted" in revised.stale_transfers[0].reason

    # Authoring new fixes or transfer links against a retracted event is rejected.
    with pytest.raises(CorrectionError, match="retracted"):
        fix_transaction(tmp_path, by_desc["Erroneous Transfer"], category="expenses")
    with pytest.raises(TransferError, match="retracted"):
        link_transfer(tmp_path, by_desc["Erroneous Transfer"], by_desc["Transfer In"])


def test_show_locates_both_downloads_of_a_conflicting_transaction(
    tmp_path: Path,
) -> None:
    init_project(tmp_path)
    _write_checking_card_config(tmp_path)
    for amount in (15, 16):
        path = tmp_path / f"jan-{amount}.ofx"
        path.write_text(
            _ofx_bank(
                "20260101",
                "20260201",
                "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260110</DTPOSTED>"
                f"<TRNAMT>-{amount}</TRNAMT><FITID>same</FITID></STMTTRN>",
                bal_amt=str(100 - amount),
                bal_dt="20260131",
            ),
            encoding="utf-8",
        )
        import_paths(tmp_path, (path,), bindings={"1": "checking"})
    result = build_project(load_project(tmp_path), as_of=None)
    (blocked,) = result.book.resolution.blocked
    shown = format_show(result, blocked.identity.value[-12:])
    for source in result.sources:
        (section,) = source.bindings
        assert f"{source.reference}  section {section}  ofx:" in shown
    with pytest.raises(ValueError, match="blocked transaction"):
        fix_transaction(tmp_path, blocked.identity.value, category="expenses")


def test_keyless_csv_overlap_blocks_and_non_overlapping_passes(
    tmp_path: Path,
) -> None:
    init_project(tmp_path)
    (tmp_path / "jbt.toml").write_text(
        'entity = "investor"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.fid]\n"
        'name = "Fidelity"\n'
        'kind = "brokerage"\n'
        'currency = "USD"\n'
        'basis = "trade_date"\n'
        'opening = { date = 2026-01-01, amount = "1000.00" }\n'
        "\n"
        "[instruments.ACME]\n"
        'name = "Acme Corp"\n'
        'aliases = ["ticker:ACME"]\n'
        'measurement = "cost"\n',
        encoding="utf-8",
    )
    csv1 = tmp_path / "fid-1.csv"
    csv1.write_text(
        _FID_HEADER
        + _fid_buy("01/05/2026", "01/06/2026")
        + _fid_buy("01/20/2026", "01/21/2026"),
        encoding="utf-8",
    )
    csv2_non_overlap = tmp_path / "fid-2.csv"
    csv2_non_overlap.write_text(
        _FID_HEADER + _fid_buy("01/25/2026", "01/26/2026"),
        encoding="utf-8",
    )
    import_paths(tmp_path, (csv1, csv2_non_overlap))
    clean = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert clean.ok
    assert format_decimal(clean.account_totals["fid", "ACME"]) == "3"

    # Overlapping CSV (Jan 15..Jan 22 overlaps csv1's Jan 5..Jan 20 window) must block.
    csv3_overlap = tmp_path / "fid-3.csv"
    csv3_overlap.write_text(
        _FID_HEADER
        + _fid_buy("01/15/2026", "01/16/2026")
        + _fid_buy("01/22/2026", "01/23/2026"),
        encoding="utf-8",
    )
    import_paths(tmp_path, (csv3_overlap,))
    blocked = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert not blocked.ok
    assert any(
        f.code == FindingCode.OVERLAP and f.blocking
        for f in blocked.book.resolution.findings
    )


def test_unbound_section_blocks_while_explicit_ignore_passes(tmp_path: Path) -> None:
    init_project(tmp_path)
    _write_checking_card_config(tmp_path)

    # Explicitly ignoring section 2 imports cleanly and passes build.
    import_paths(
        tmp_path,
        (EXAMPLES / "main.ofx",),
        bindings={"1": "checking", "2": None},
    )
    ignored_res = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert ignored_res.ok
    assert not ignored_res.unbound_sections

    # Defense-in-depth: if sources.json drops a section binding, build must fail closed.
    sources_path = tmp_path / "sources.json"
    raw = json.loads(sources_path.read_text(encoding="utf-8"))
    raw[0]["bindings"] = {k: v for k, v in raw[0]["bindings"].items() if v is not None}
    sources_path.write_text(json.dumps(raw), encoding="utf-8")

    unbound_res = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert not unbound_res.ok
    assert len(unbound_res.unbound_sections) == 1
    assert unbound_res.unbound_sections[0].provider_account == "...CARD"
    assert "Unbound source sections:" in format_build_summary(unbound_res)
    assert "Unbound source sections:" in format_review(unbound_res)


def test_coverage_window_checks_monthly_cycle_and_partial_csv(
    tmp_path: Path,
) -> None:
    init_project(tmp_path)
    (tmp_path / "jbt.toml").write_text(
        'entity = "household"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.checking]\n"
        'name = "Checking"\n'
        'kind = "checking"\n'
        'currency = "USD"\n'
        'opening = { date = 2026-01-01, amount = "100.00" }\n'
        'coverage = { cadence = "monthly", lag_days = 5 }\n'
        "\n"
        "[accounts.card]\n"
        'name = "Card"\n'
        'kind = "card"\n'
        'currency = "USD"\n'
        'opening = { date = 2026-01-16, amount = "0.00" }\n'
        'coverage = { cadence = "monthly_cycle", start = 2026-01-16, '
        "cycle_end_day = 15, tolerance_days = 2, lag_days = 3 }\n"
        "\n"
        "[accounts.fid]\n"
        'name = "Fidelity"\n'
        'kind = "brokerage"\n'
        'currency = "USD"\n'
        'basis = "trade_date"\n'
        'opening = { date = 2026-01-01, amount = "500.00" }\n'
        'coverage = { cadence = "monthly", start = 2026-01-01 }\n'
        "\n"
        "[instruments.ACME]\n"
        'name = "Acme Corp"\n',
        encoding="utf-8",
    )

    jan = tmp_path / "jan.ofx"
    jan.write_text(
        _ofx_bank("20260101", "20260201", "", bal_amt="100.00"), encoding="utf-8"
    )
    mar = tmp_path / "mar.ofx"
    mar.write_text(
        _ofx_bank("20260301", "20260401", "", bal_amt="100.00"), encoding="utf-8"
    )
    card_cycle = tmp_path / "card-feb.ofx"
    # Closes 1 day early (Feb 14 -> exclusive end Feb 15), within tolerance_days = 2.
    card_cycle.write_text(
        _ofx_bank("20260116", "20260215", "", bal_amt="0.00", acct_id="CARD-9"),
        encoding="utf-8",
    )
    fid_csv = tmp_path / "fid-jan.csv"
    fid_csv.write_text(
        _FID_HEADER
        + _fid_buy("01/01/2026", "01/02/2026")
        + _fid_buy("01/31/2026", "02/01/2026"),
        encoding="utf-8",
    )

    import_paths(tmp_path, (jan, mar), bindings={"1": "checking"})
    import_paths(tmp_path, (card_cycle,), bindings={"1": "card"})
    import_paths(tmp_path, (fid_csv,), bindings={"1": "fid"})

    # Through 2026-02-20:
    # - checking Jan is due (2026-02-05) and PASS; Feb not due yet.
    # - card Jan 16..Feb 15 cycle is due (2026-02-20) and PASS (within tolerance).
    # - fid Jan is due (2026-01-31) and FAIL because Fidelity CSV is partial!
    feb_res = build_project(load_project(tmp_path), as_of=date(2026, 2, 20))
    assert not feb_res.ok
    by_acc_start = {(c.account.value, c.period.start): c for c in feb_res.coverage}
    assert by_acc_start["checking", date(2026, 1, 1)].status == CheckStatus.PASS
    assert by_acc_start["card", date(2026, 1, 16)].status == CheckStatus.PASS
    assert by_acc_start["card", date(2026, 1, 16)].reason == CoverageReason.CYCLE
    assert by_acc_start["fid", date(2026, 1, 1)].status == CheckStatus.FAIL

    # Through 2026-04-10: checking Feb is missing -> FAIL with exact gap.
    apr_res = build_project(load_project(tmp_path), as_of=date(2026, 4, 10))
    assert not apr_res.ok
    apr_checking = {
        c.period.start: c for c in apr_res.coverage if c.account.value == "checking"
    }
    assert apr_checking[date(2026, 1, 1)].status == CheckStatus.PASS
    assert apr_checking[date(2026, 2, 1)].status == CheckStatus.FAIL
    assert apr_checking[date(2026, 2, 1)].reason == CoverageReason.INTERVAL_UNION
    assert apr_checking[date(2026, 2, 1)].gaps == (
        Period(date(2026, 2, 1), date(2026, 3, 1)),
    )
    assert apr_checking[date(2026, 3, 1)].status == CheckStatus.PASS
    assert "Coverage gaps:" in format_build_summary(apr_res)
    assert "Coverage gaps:" in format_review(apr_res)
    cov_json = build_json(apr_res)["coverage"]
    assert isinstance(cov_json, list)
    assert any(
        item["account"] == "checking" and item["status"] == "fail" for item in cov_json
    )

    # Importing an empty February OFX closes the gap for checking.
    feb = tmp_path / "feb.ofx"
    feb.write_text(
        _ofx_bank("20260201", "20260301", "", bal_amt="100.00"), encoding="utf-8"
    )
    import_paths(tmp_path, (feb,), bindings={"1": "checking"})
    closed_res = build_project(load_project(tmp_path), as_of=date(2026, 4, 10))
    assert all(
        c.status == CheckStatus.PASS
        for c in closed_res.coverage
        if c.account.value == "checking"
    )
    assert "Note: --as-of not set" not in format_build_summary(closed_res)

    # Without explicit --as-of, summary notes the derived horizon for coverage.
    implicit_res = build_project(load_project(tmp_path), as_of=None)
    assert "Note: --as-of not set" in format_build_summary(implicit_res)


def test_account_opened_closed_lifecycle_checks(tmp_path: Path) -> None:
    init_project(tmp_path)
    (tmp_path / "jbt.toml").write_text(
        'entity = "household"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.checking]\n"
        'name = "Checking"\n'
        'kind = "checking"\n'
        'currency = "USD"\n'
        "opened = 2026-01-05\n"
        "closed = 2026-01-25\n"
        'coverage = { cadence = "monthly", start = 2026-01-05 }\n',
        encoding="utf-8",
    )

    jan = tmp_path / "jan.ofx"
    jan.write_text(
        _ofx_bank(
            "20260101",
            "20260201",
            (
                "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260103</DTPOSTED>"
                "<TRNAMT>-5.00</TRNAMT><FITID>before-open</FITID>"
                "<NAME>Too Early</NAME></STMTTRN>"
                "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260115</DTPOSTED>"
                "<TRNAMT>-10.00</TRNAMT><FITID>in-range</FITID>"
                "<NAME>Valid</NAME></STMTTRN>"
                "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260128</DTPOSTED>"
                "<TRNAMT>-2.00</TRNAMT><FITID>after-close</FITID>"
                "<NAME>Too Late</NAME></STMTTRN>"
            ),
            bal_amt="-17.00",
            bal_dt="20260131",
        ),
        encoding="utf-8",
    )
    import_paths(tmp_path, (jan,))

    res = build_project(load_project(tmp_path), as_of=date(2026, 3, 15))
    assert not res.ok
    # Coverage stops after closed=2026-01-25, so Feb is not expected.
    assert len(res.coverage) == 1
    assert res.coverage[0].status == CheckStatus.PASS
    # Both out-of-lifetime transactions fail lifecycle checks.
    assert len(res.lifecycle_violations) == 2
    assert {v.when for v in res.lifecycle_violations} == {
        date(2026, 1, 3),
        date(2026, 1, 28),
    }
    assert "Lifecycle violations:" in format_build_summary(res)
    assert "Lifecycle violations:" in format_review(res)
    lv_json = build_json(res)["lifecycle_violations"]
    assert isinstance(lv_json, list)
    assert len(lv_json) == 2

    # Account config rejects opened > closed.
    (tmp_path / "jbt.toml").write_text(
        'entity = "household"\n'
        "[accounts.checking]\n"
        'kind = "checking"\n'
        "opened = 2026-02-01\n"
        "closed = 2026-01-01\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="cannot be after closed"):
        load_config(tmp_path)


def test_beancount_emits_close_directive_after_closed_date(tmp_path: Path) -> None:
    init_project(tmp_path)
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
        "opened = 2026-01-01\n"
        "closed = 2026-01-25\n"
        'opening = { date = 2026-01-01, amount = "10.00" }\n'
        "\n"
        "[categories]\n"
        'expenses = { type = "expense", beancount = "Expenses:General" }\n',
        encoding="utf-8",
    )
    (tmp_path / "rules.toml").write_text(
        "[[rule]]\n"
        'id = "exp"\n'
        'contains = { description = "Final" }\n'
        'set = { category = "expenses" }\n',
        encoding="utf-8",
    )
    jan = tmp_path / "jan.ofx"
    jan.write_text(
        _ofx_bank(
            "20260101",
            "20260201",
            (
                "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260120</DTPOSTED>"
                "<TRNAMT>-10.00</TRNAMT><FITID>final-1</FITID>"
                "<NAME>Final</NAME></STMTTRN>"
            ),
            bal_amt="0.00",
            bal_dt="20260125",
        ),
        encoding="utf-8",
    )
    import_paths(tmp_path, (jan,))

    res = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert res.ok
    ledger = render_beancount(res, ())
    assert "2026-01-26 balance Assets:Bank:Checking  0 USD" in ledger
    assert "2026-01-26 close Assets:Bank:Checking" in ledger
    assert ledger.index("2026-01-26 balance") < ledger.index("2026-01-26 close")


@pytest.mark.parametrize(
    ("coverage_toml", "match"),
    [
        ('cadence = "monthly", opened = 2026-01-01', "unknown key"),
        ('cadence = "monthly"', "required when account has no opening date"),
        ('cadence = "monthly", start = 2026-01-01, lag_days = -1', "non-negative"),
        ('cadence = "monthly_cycle", start = 2026-01-01', "cycle_end_day"),
        (
            'cadence = "monthly", start = 2026-01-01, tolerance_days = 2',
            "only valid for monthly_cycle",
        ),
        ('cadence = "irregular", start = 2026-01-01', "periods"),
    ],
)
def test_coverage_config_validation(
    tmp_path: Path, coverage_toml: str, match: str
) -> None:
    (tmp_path / "jbt.toml").write_text(
        'entity = "household"\n'
        "[accounts.checking]\n"
        'kind = "checking"\n'
        f"coverage = {{ {coverage_toml} }}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match=match):
        load_config(tmp_path)


def test_source_checks_catch_corrupt_export_even_when_masked_by_manual_toml(
    tmp_path: Path,
) -> None:
    (tmp_path / "jbt.toml").write_text(
        'entity = "household"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.checking]\n"
        'name = "Checking"\n'
        'kind = "checking"\n'
        'currency = "USD"\n'
        'opening = { date = 2026-01-01, amount = "100.00" }\n'
        "\n"
        "[categories]\n"
        'expenses = { type = "expense" }\n',
        encoding="utf-8",
    )
    jan = tmp_path / "jan.ofx"
    jan.write_text(
        _ofx_bank("20260101", "20260201", "", bal_amt="100.00", bal_dt="20260131"),
        encoding="utf-8",
    )
    # Feb OFX is missing a -$10 transaction (claims bal=90 with no rows).
    feb = tmp_path / "feb.ofx"
    feb.write_text(
        _ofx_bank("20260201", "20260301", "", bal_amt="90.00", bal_dt="20260228"),
        encoding="utf-8",
    )
    # manual.toml supplies the missing -$10, masking it from model reconciliation.
    (tmp_path / "manual.toml").write_text(
        "[[transaction]]\n"
        'id = "patch-1"\n'
        "date = 2026-02-15\n"
        'account = "checking"\n'
        'amount = "-10.00"\n'
        'category = "expenses"\n'
        'narration = "Manual patch"\n',
        encoding="utf-8",
    )
    import_paths(tmp_path, (jan, feb), bindings={"1": "checking"})

    res = build_project(load_project(tmp_path), as_of=date(2026, 2, 28))
    assert all(r.status == ReconciliationStatus.OK for r in res.reconciliations)
    assert not res.ok
    failed_sources = [c for c in res.source_checks if c.status == CheckStatus.FAIL]
    assert len(failed_sources) == 1
    assert failed_sources[0].source_ref == "checking/2026-02-01..2026-02-28"
    assert failed_sources[0].difference is not None
    assert format_decimal(failed_sources[0].difference) == "10"
    assert "Source check failures:" in format_build_summary(res)
    assert "Source check failures:" in format_review(res)
    payload = review_json(res)
    assert isinstance(payload["source_check_failures"], list)
    assert len(payload["source_check_failures"]) == 1


def test_init_vault_and_inbox_config_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))

    init_project(workspace, vault="~/Sync/finances-vault", inbox="~/Downloads")
    expected_vault = fake_home / "Sync" / "finances-vault"
    expected_inbox = fake_home / "Downloads"
    assert expected_vault.is_dir()
    assert expected_inbox.is_dir()
    assert not (workspace / "vault").exists()
    cfg = load_config(workspace)
    assert cfg.vault_dir == expected_vault
    assert cfg.inbox_dir == expected_inbox
    assert "vault/\n" in (workspace / ".gitignore").read_text(encoding="utf-8")


def test_multi_institution_ofx_disambiguation_and_masked_hints(tmp_path: Path) -> None:
    init_project(tmp_path)
    (tmp_path / "jbt.toml").write_text(
        'entity = "alice"\n'
        'default_currency = "USD"\n'
        'timezone = "Etc/UTC"\n'
        "\n"
        "[accounts.bofa_checking]\n"
        'name = "BofA Checking"\n'
        'kind = "checking"\n'
        'currency = "USD"\n'
        "\n"
        "[accounts.chase_savings]\n"
        'name = "Chase Savings"\n'
        'kind = "savings"\n'
        'currency = "USD"\n',
        encoding="utf-8",
    )
    # Same raw ACCTID across two institutions/types must NOT collide in binding memory.
    bofa_ofx = _ofx_bank(
        "20260101", "20260201", "", bal_amt="100.00", acct_id="9988774821"
    )
    chase_ofx = bofa_ofx.replace(
        "<BANKID>0001</BANKID><ACCTID>9988774821</ACCTID><ACCTTYPE>CHECKING</ACCTTYPE>",
        "<BANKID>021000021</BANKID><ACCTID>9988774821</ACCTID><ACCTTYPE>SAVINGS</ACCTTYPE>",
    )
    bofa_file = tmp_path / "stmt.ofx"
    bofa_file.write_text(bofa_ofx, encoding="utf-8")
    chase_file = tmp_path / "stmt-chase.ofx"
    chase_file.write_text(chase_ofx, encoding="utf-8")

    bofa_item = import_paths(
        tmp_path, (bofa_file,), bindings={"1": "bofa_checking"}
    ).items[0]
    assert isinstance(bofa_item, ArchivedItem)
    assert bofa_item.entry.reference == "bofa_checking/2026-01-01..2026-01-31"

    # Importing Chase with the same ACCTID must be rejected as unbound, never misbound.
    with pytest.raises(VaultError, match="unbound section"):
        import_paths(tmp_path, (chase_file,))

    # Same-window re-download with different bytes gets a deterministic hash suffix.
    bofa_revised = tmp_path / "stmt-v2.ofx"
    bofa_revised.write_text(
        bofa_ofx.replace("<BALAMT>100.00</BALAMT>", "<BALAMT>105.00</BALAMT>"),
        encoding="utf-8",
    )
    rev_item = import_paths(tmp_path, (bofa_revised,)).items[0]
    assert isinstance(rev_item, ArchivedItem)
    assert rev_item.entry.reference == (
        f"bofa_checking/2026-01-01..2026-01-31-{rev_item.entry.sha256[:6]}"
    )

    # Raw account number must never appear in sources.json; only masked last-4 hint.
    raw_manifest = (tmp_path / "sources.json").read_text(encoding="utf-8")
    assert "9988774821" not in raw_manifest
    assert "...4821" in raw_manifest


def test_failed_manifest_write_keeps_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    init_project(tmp_path)
    _write_checking_card_config(tmp_path)
    original = tmp_path / "download.ofx"
    data = (EXAMPLES / "prior.ofx").read_bytes()
    original.write_bytes(data)
    replace = Path.replace

    def fail_manifest(path: Path, target: Path) -> Path:
        if target == tmp_path / "sources.json":
            message = "manifest write failed"
            raise OSError(message)
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_manifest)
    with pytest.raises(OSError, match="manifest write failed"):
        import_paths(
            tmp_path, (original,), bindings={"1": "checking", "2": "card"}, clean=True
        )
    assert original.read_bytes() == data
    assert load_sources(tmp_path) == ()


def test_inbox_import_dry_run_skip_and_clean(tmp_path: Path) -> None:
    runner = CliRunner()
    inbox = tmp_path / "inbox"
    init_project(tmp_path, inbox="inbox")
    _write_checking_card_config(tmp_path)
    (tmp_path / "jbt.toml").write_text(
        (tmp_path / "jbt.toml")
        .read_text(encoding="utf-8")
        .replace(
            'timezone = "Etc/UTC"\n',
            'timezone = "Etc/UTC"\ninbox = "inbox"\n',
        ),
        encoding="utf-8",
    )
    import_paths(
        tmp_path,
        (EXAMPLES / "main.ofx",),
        bindings={"1": "checking", "2": "card"},
    )

    (inbox / "stmt-prior.ofx").write_bytes((EXAMPLES / "prior.ofx").read_bytes())
    (inbox / "other-entity.ofx").write_text(
        _ofx_bank("20260101", "20260201", "", bal_amt="50.00", acct_id="OTHER-9999"),
        encoding="utf-8",
    )
    (inbox / "notes.txt").write_text("ignore me", encoding="utf-8")
    (inbox / ".DS_Store").write_bytes(b"\x00")
    (inbox / "broken.ofx").write_text("<OFX>not-valid", encoding="utf-8")

    dry = runner.invoke(
        cli, ["import", "--root", str(tmp_path), "--dry-run", "--clean"]
    )
    assert dry.exit_code == 2
    assert len(load_sources(tmp_path)) == 1
    assert (inbox / "stmt-prior.ofx").exists()

    real = runner.invoke(
        cli, ["import", "--root", str(tmp_path), "--no-prompt", "--clean"]
    )
    assert real.exit_code == 2
    assert len(load_sources(tmp_path)) == 2
    assert not (inbox / "stmt-prior.ofx").exists()
    assert (inbox / "other-entity.ofx").exists()
    assert (inbox / "notes.txt").exists()
    assert (inbox / ".DS_Store").exists()
    assert (inbox / "broken.ofx").exists()

    (inbox / "broken.ofx").unlink()
    (inbox / "dup.ofx").write_bytes((EXAMPLES / "main.ofx").read_bytes())
    again = runner.invoke(
        cli, ["import", "--root", str(tmp_path), "--clean"], input="skip\n"
    )
    assert again.exit_code == 0
    assert not (inbox / "dup.ofx").exists()
    assert (inbox / "other-entity.ofx").exists()
