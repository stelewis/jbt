from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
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
