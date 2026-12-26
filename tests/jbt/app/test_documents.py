from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import duckdb
import pytest
from beancount import loader
from click.testing import CliRunner

from jbt.app.build import run_build
from jbt.app.cli import cli
from jbt.app.documents import (
    DocumentError,
    DocumentKind,
    DocumentPeriod,
    load_documents,
)
from jbt.app.formatters import build_json, format_build_summary, format_review
from jbt.app.vault import VaultError, vault_path
from jbt.app.workflows import (
    AttachRequest,
    attach_document,
    import_paths,
    init_project,
    publish_build,
)

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "checking-card"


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
        'opening = { date = 2026-01-01, amount = "100.00" }\n'
        "\n"
        "[accounts.card]\n"
        'name = "Card"\n'
        'kind = "card"\n'
        'currency = "USD"\n'
        'opening = { date = 2026-01-01, amount = "0.00" }\n'
        "\n"
        "[categories]\n"
        'income = { type = "income" }\n'
        'expenses = { type = "expense" }\n',
        encoding="utf-8",
    )
    import_paths(
        root,
        (EXAMPLES / "main.ofx",),
        bindings={"1": "checking", "2": "card"},
    )


def test_attach_txn_account_entity_dry_run_clean_and_idempotent(
    tmp_path: Path,
) -> None:
    _setup_workspace(tmp_path)
    build_res = run_build(tmp_path, as_of=date(2026, 1, 31))
    txn = next(
        e
        for e in build_res.book.resolution.events
        if e.description == "Invented expense"
    )

    receipt = tmp_path / "receipt.pdf"
    receipt.write_bytes(b"%PDF-1.4 synthetic receipt")

    # Dry-run with --clean mutates nothing.
    dry = attach_document(
        tmp_path,
        receipt,
        AttachRequest(
            kind=DocumentKind.RECEIPT,
            txn_ids=(txn.identity.value[-12:],),
            as_of=date(2026, 1, 31),
            dry_run=True,
            clean=True,
        ),
    )
    assert dry.dry_run
    assert dry.cleaned
    assert dry.entry.when == txn.when
    assert dry.entry.slug == "invented-expense"
    assert load_documents(tmp_path) == ()
    assert receipt.exists()

    # Real attach archives to vault/, records account-guarded target, and cleans source.
    real = attach_document(
        tmp_path,
        receipt,
        AttachRequest(
            kind=DocumentKind.RECEIPT,
            txn_ids=(txn.identity.value[-12:],),
            as_of=date(2026, 1, 31),
            clean=True,
        ),
    )
    assert not real.already_attached
    assert real.cleaned
    assert not receipt.exists()
    assert vault_path(tmp_path / "vault", real.entry.sha256).exists()

    # Re-attaching identical bytes & metadata is idempotent.
    receipt.write_bytes(b"%PDF-1.4 synthetic receipt")
    dup = attach_document(
        tmp_path,
        receipt,
        AttachRequest(
            kind=DocumentKind.RECEIPT,
            txn_ids=(txn.identity.value,),
            as_of=date(2026, 1, 31),
        ),
    )
    assert dup.already_attached
    assert dup.entry.id == real.entry.id
    assert len(load_documents(tmp_path)) == 1

    # CLI account attachment with --period and entity attachment with --date.
    runner = CliRunner()
    stmt_pdf = tmp_path / "jan-stmt.pdf"
    stmt_pdf.write_bytes(b"%PDF-1.4 jan statement")
    res_acc = runner.invoke(
        cli,
        [
            "attach",
            str(stmt_pdf),
            "--root",
            str(tmp_path),
            "--kind",
            "statement",
            "--account",
            "checking",
            "--period",
            "2026-01-01..2026-01-31",
            "--clean",
        ],
    )
    assert res_acc.exit_code == 0
    assert "doc-0002" in res_acc.output
    assert not stmt_pdf.exists()

    tax_pdf = tmp_path / "return.pdf"
    tax_pdf.write_bytes(b"%PDF-1.4 tax return")
    res_ent = runner.invoke(
        cli,
        [
            "attach",
            str(tax_pdf),
            "--root",
            str(tmp_path),
            "--kind",
            "tax",
            "--entity",
            "--date",
            "2026-04-15",
            "--slug",
            "2025-return",
        ],
    )
    assert res_ent.exit_code == 0

    after = run_build(tmp_path, as_of=date(2026, 4, 30))
    assert after.ok
    assert len(after.documents) == 3
    assert not after.stale_documents

    # Historical build excludes future documents without false stale failures.
    historical = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert historical.ok
    assert len(historical.documents) == 2
    assert not historical.stale_documents


def test_stale_document_guard_and_vault_integrity(tmp_path: Path) -> None:
    _setup_workspace(tmp_path)
    build_res = run_build(tmp_path, as_of=date(2026, 1, 31))
    txn = next(
        e
        for e in build_res.book.resolution.events
        if e.description == "Invented expense"
    )
    receipt = tmp_path / "receipt.pdf"
    receipt.write_bytes(b"%PDF-1.4 receipt")
    attached = attach_document(
        tmp_path,
        receipt,
        AttachRequest(
            kind=DocumentKind.RECEIPT,
            txn_ids=(txn.identity.value,),
            as_of=date(2026, 1, 31),
        ),
    )

    # Mutating the guarded account in documents.json must flag a stale document.
    docs_path = tmp_path / "documents.json"
    raw = json.loads(docs_path.read_text(encoding="utf-8"))
    raw[0]["targets"][0]["expected"]["account"] = "other-account"
    docs_path.write_text(json.dumps(raw), encoding="utf-8")

    stale_run = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert not stale_run.ok
    assert len(stale_run.stale_documents) == 1
    assert "account:" in stale_run.stale_documents[0].reason
    assert "Stale documents:" in format_build_summary(stale_run)
    assert "Stale documents:" in format_review(stale_run)
    stale_json = build_json(stale_run)["stale_documents"]
    assert isinstance(stale_json, list)
    assert len(stale_json) == 1

    # Corrupting the vault blob must fail even a historical build before doc.when.
    vault_path(tmp_path / "vault", attached.entry.sha256).write_bytes(b"corrupt")
    with pytest.raises(VaultError, match="corrupt vault object"):
        run_build(tmp_path, as_of=date(2025, 12, 31))


def test_clean_refuses_to_delete_vault_objects_and_schema_rejects_bad_inputs(
    tmp_path: Path,
) -> None:
    _setup_workspace(tmp_path)
    doc = tmp_path / "notice.pdf"
    doc.write_bytes(b"%PDF-1.4 notice")
    attached = attach_document(
        tmp_path,
        doc,
        AttachRequest(
            kind=DocumentKind.NOTICE,
            accounts=("checking",),
            when=date(2026, 1, 20),
            period=DocumentPeriod(date(2026, 1, 1), date(2026, 1, 31)),
        ),
    )
    vault_blob = vault_path(tmp_path / "vault", attached.entry.sha256)

    # Attempting --clean against a file inside vault/ must fail and keep the blob.
    with pytest.raises(VaultError, match="refusing to clean vault object"):
        attach_document(
            tmp_path,
            vault_blob,
            AttachRequest(
                kind=DocumentKind.NOTICE,
                accounts=("checking",),
                when=date(2026, 1, 20),
                period=DocumentPeriod(date(2026, 1, 1), date(2026, 1, 31)),
                clean=True,
            ),
        )
    assert vault_blob.exists()

    # Same protection for jbt import --clean.
    source_blob = vault_path(tmp_path / "vault", run_build(tmp_path).sources[0].sha256)
    with pytest.raises(VaultError, match="refusing to clean vault object"):
        import_paths(tmp_path, (source_blob,), importer="ofx", clean=True)
    assert source_blob.exists()

    # Attaching without targets or with an invalid slug is rejected.
    with pytest.raises(DocumentError, match="at least one target"):
        attach_document(
            tmp_path,
            doc,
            AttachRequest(kind=DocumentKind.NOTICE, when=date(2026, 1, 20)),
        )
    with pytest.raises(DocumentError, match="invalid slug"):
        attach_document(
            tmp_path,
            doc,
            AttachRequest(
                kind=DocumentKind.NOTICE,
                accounts=("checking",),
                when=date(2026, 1, 20),
                slug="../escape",
            ),
        )

    # Unknown JSON keys in documents.json are rejected fail-closed.
    (tmp_path / "documents.json").write_text(
        '[{"id": "doc-0001", "extra": 1}]', encoding="utf-8"
    )
    with pytest.raises(DocumentError, match="unexpected key"):
        load_documents(tmp_path)


def test_unified_vault_projection_beancount_directives_and_parquet(
    tmp_path: Path,
) -> None:
    init_project(tmp_path, entity="alice")
    (tmp_path / "jbt.toml").write_text(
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
        'opening = { date = 2026-01-01, amount = "0.00" }\n'
        "\n"
        "[categories]\n"
        'income = { type = "income", beancount = "Income:General" }\n'
        'expenses = { type = "expense", beancount = "Expenses:General" }\n',
        encoding="utf-8",
    )
    (tmp_path / "rules.toml").write_text(
        "[[rule]]\n"
        'id = "inc"\n'
        'contains = { description = "Invented income" }\n'
        'set = { category = "income" }\n'
        "\n"
        "[[rule]]\n"
        'id = "exp"\n'
        'contains = { description = "Invented expense" }\n'
        'set = { category = "expenses" }\n',
        encoding="utf-8",
    )
    import_paths(
        tmp_path,
        (EXAMPLES / "main.ofx",),
        bindings={"1": "checking", "2": "card"},
    )
    pre = run_build(tmp_path, as_of=date(2026, 1, 31))
    txn = next(
        e for e in pre.book.resolution.events if e.description == "Invented expense"
    )

    # Attach: receipt, multi-account PDF statement, colliding PDF, and entity tax.
    receipt = tmp_path / "rcpt.pdf"
    receipt.write_bytes(b"%PDF-1.4 receipt-1")
    attach_document(
        tmp_path,
        receipt,
        AttachRequest(
            kind=DocumentKind.RECEIPT,
            txn_ids=(txn.identity.value,),
            slug="coffee",
            as_of=date(2026, 1, 31),
        ),
    )

    combo_pdf = tmp_path / "combo.pdf"
    combo_pdf.write_bytes(b"%PDF-1.4 combined-statement")
    attach_document(
        tmp_path,
        combo_pdf,
        AttachRequest(
            kind=DocumentKind.STATEMENT,
            accounts=("checking", "card"),
            period=DocumentPeriod(date(2026, 1, 1), date(2026, 1, 31)),
        ),
    )

    # Distinct bytes claiming the same checking statement path get a hash suffix.
    revised_pdf = tmp_path / "combo-v2.pdf"
    revised_pdf.write_bytes(b"%PDF-1.4 revised-statement")
    rev = attach_document(
        tmp_path,
        revised_pdf,
        AttachRequest(
            kind=DocumentKind.STATEMENT,
            accounts=("checking",),
            period=DocumentPeriod(date(2026, 1, 1), date(2026, 1, 31)),
        ),
    )

    tax_pdf = tmp_path / "return.pdf"
    tax_pdf.write_bytes(b"%PDF-1.4 annual-tax")
    attach_document(
        tmp_path,
        tax_pdf,
        AttachRequest(
            kind=DocumentKind.TAX,
            entity=True,
            when=date(2026, 1, 31),
            slug="2025-return",
        ),
    )

    result = run_build(tmp_path, as_of=date(2026, 1, 31))
    assert result.ok
    out_dir = publish_build(tmp_path, result, beancount=True)

    # Unified out/documents/ contains both the OFX source and all document symlinks.
    src_link = out_dir / "documents" / "checking+card" / "2026-01-01..2026-01-31.ofx"
    chk_stmt = (
        out_dir / "documents" / "checking" / "2026-01-01..2026-01-31_statement.pdf"
    )
    chk_rev = (
        out_dir
        / "documents"
        / "checking"
        / f"2026-01-01..2026-01-31_statement-{rev.entry.sha256[:6]}.pdf"
    )
    card_stmt = out_dir / "documents" / "card" / "2026-01-01..2026-01-31_statement.pdf"
    ent_tax = out_dir / "documents" / "_entity" / "2026-01-31_tax_2025-return.pdf"
    for link in (src_link, chk_stmt, chk_rev, card_stmt, ent_tax):
        assert link.is_symlink()
        assert not link.readlink().is_absolute()
        assert link.exists()
    assert chk_stmt.read_bytes() == b"%PDF-1.4 combined-statement"
    assert chk_rev.read_bytes() == b"%PDF-1.4 revised-statement"

    # Staged & published ledger validates cleanly with Beancount load_file.
    ledger_path = out_dir / "ledger.beancount"
    _, errors, _ = loader.load_file(str(ledger_path))
    assert errors == []
    ledger_text = ledger_path.read_text(encoding="utf-8")
    assert 'document: "documents/' in ledger_text
    assert (
        '2026-01-31 document Assets:Bank:Checking "documents/checking/' in ledger_text
    )
    assert '2026-01-31 document Liabilities:Card "documents/card/' in ledger_text
    expected_custom = (
        '2026-01-31 custom "document" '
        '"documents/_entity/2026-01-31_tax_2025-return.pdf"'
    )
    assert expected_custom in ledger_text

    # Parquet documents.parquet has 5 rows (1 txn + 2 combo + 1 rev + 1 entity).
    con = duckdb.connect()
    rows = con.execute(
        """
        SELECT doc_id, target_type, target_id, projected_path
        FROM read_parquet(?)
        ORDER BY doc_id, target_id
        """,
        [str(out_dir / "tables" / "documents.parquet")],
    ).fetchall()
    assert len(rows) == 5
    assert any(r[1] == "entity" and r[3].endswith("2025-return.pdf") for r in rows)


def test_external_vault_uses_absolute_symlinks_and_rejects_vault_in_out(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    ext_vault = tmp_path / "external-vault"
    init_project(workspace, entity="alice", vault=str(ext_vault))
    (workspace / "jbt.toml").write_text(
        'entity = "alice"\n'
        f'vault = "{ext_vault}"\n'
        "[accounts.checking]\n"
        'kind = "checking"\n'
        'currency = "USD"\n',
        encoding="utf-8",
    )
    pdf = tmp_path / "cert.pdf"
    pdf.write_bytes(b"%PDF-1.4 cert")
    attach_document(
        workspace,
        pdf,
        AttachRequest(
            kind=DocumentKind.TAX,
            accounts=("checking",),
            when=date(2026, 3, 31),
            slug="interest",
        ),
    )
    res = run_build(workspace, as_of=date(2026, 3, 31))
    out_dir = publish_build(workspace, res, beancount=False)
    link = out_dir / "documents" / "checking" / "2026-03-31_tax_interest.pdf"
    assert link.is_symlink()
    assert link.readlink().is_absolute()
    assert link.read_bytes() == b"%PDF-1.4 cert"

    # Vault configured inside out/ must be rejected before atomic swap.
    bad_ws = tmp_path / "bad-workspace"
    init_project(bad_ws, entity="alice")
    (bad_ws / "jbt.toml").write_text(
        'entity = "alice"\nvault = "out/vault"\n', encoding="utf-8"
    )
    bad_res = run_build(bad_ws, as_of=date(2026, 3, 31))
    with pytest.raises(VaultError, match="cannot reside inside"):
        publish_build(bad_ws, bad_res, beancount=False)
