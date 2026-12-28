from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from pathlib import Path

import duckdb
import pytest

from jbt.app.build import build_project, load_project
from jbt.app.documents import (
    AccountTarget,
    DocumentKind,
    DocumentPeriod,
    plan_vault_projection,
    validate_documents,
)
from jbt.app.imports import import_paths
from jbt.app.vault import VaultError, clean_archived_source, store_bytes, vault_path
from jbt.app.workflows import (
    AttachRequest,
    attach_document,
    init_project,
    publish_build,
)

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "checking-card"


def test_supporting_documents_projection_beancount_parquet_and_guards(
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
    pre = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    (txn,) = (e for e in pre.book.resolution.events if e.when == date(2026, 1, 3))

    # Transaction receipt (auto-dated/slugged + --clean), multi-account PDF, collision,
    # and a future-dated entity tax return.
    receipt = tmp_path / "rcpt.pdf"
    receipt.write_bytes(b"%PDF-1.4 receipt-1")
    rcpt_res = attach_document(
        tmp_path,
        receipt,
        AttachRequest(
            kind=DocumentKind.RECEIPT,
            txn_ids=(txn.identity.value[-12:],),
            as_of=date(2026, 1, 31),
            clean=True,
        ),
    )
    assert not receipt.exists()
    assert rcpt_res.entry.slug == "invented-expense"

    # A receipt may predate the posted transaction it supports.
    earlier = date(2026, 1, 2)
    account = AccountTarget("card")
    receipt_entry = replace(
        rcpt_res.entry, when=earlier, targets=(*rcpt_res.entry.targets, account)
    )
    active, stale = validate_documents(pre.config, (receipt_entry,), (), as_of=earlier)
    assert not stale
    assert active[0].targets == (account,)
    active, stale = validate_documents(pre.config, (receipt_entry,), (), as_of=None)
    assert not active
    assert stale[0].doc_id == receipt_entry.id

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
            when=date(2026, 4, 15),
            slug="2025-return",
        ),
    )

    # Historical build excludes the April tax doc without false stale errors.
    jan_res = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert jan_res.ok
    assert len(jan_res.documents) == 3

    # Full build projects sources + all documents, validates Beancount & Parquet.
    full_res = build_project(load_project(tmp_path), as_of=date(2026, 4, 30))
    assert full_res.ok
    out_dir = publish_build(tmp_path, full_res, beancount=True)

    _check_projected_documents(out_dir, txn.identity.value, rev.entry.sha256)

    # Account-guard mismatch flags stale_documents; corrupt blob fails even pre-date.
    docs_path = tmp_path / "documents.json"
    raw = json.loads(docs_path.read_text(encoding="utf-8"))
    raw[0]["targets"][0]["expected"]["account"] = "other-account"
    docs_path.write_text(json.dumps(raw), encoding="utf-8")
    stale_res = build_project(load_project(tmp_path), as_of=date(2026, 1, 31))
    assert not stale_res.ok
    assert len(stale_res.stale_documents) == 1

    vault_path(tmp_path / "vault", rcpt_res.entry.sha256).write_bytes(b"corrupt")
    with pytest.raises(VaultError, match="corrupt vault object"):
        build_project(load_project(tmp_path), as_of=date(2025, 12, 31))


def _check_projected_documents(out_dir: Path, txn_id: str, revised_digest: str) -> None:
    links = (
        out_dir / "documents" / "checking+card" / "2026-01-01..2026-01-31.ofx",
        out_dir / "documents/card/2026-01-03_receipt_invented-expense.pdf",
        out_dir / "documents" / "checking" / "2026-01-01..2026-01-31_statement.pdf",
        out_dir
        / "documents"
        / "checking"
        / f"2026-01-01..2026-01-31_statement-{revised_digest[:6]}.pdf",
        out_dir / "documents" / "card" / "2026-01-01..2026-01-31_statement.pdf",
        out_dir / "documents" / "_entity" / "2026-04-15_tax_2025-return.pdf",
    )
    for link in links:
        assert link.is_symlink()
        assert not link.readlink().is_absolute()
        assert link.exists()

    ledger_path = out_dir / "ledger.beancount"
    ledger_text = ledger_path.read_text(encoding="utf-8")
    assert (
        '2026-01-31 document Assets:Bank:Checking "documents/checking/' in ledger_text
    )
    assert '2026-04-15 custom "document" "documents/_entity/' in ledger_text

    con = duckdb.connect()
    rows = con.execute(
        "SELECT target_type, target_id, projected_path, sha256 FROM read_parquet(?)",
        [str(out_dir / "tables" / "documents.parquet")],
    ).fetchall()
    assert len(rows) == 5
    assert {out_dir / path for _, _, path, _ in rows} == set(links[1:])
    assert [(kind, target) for kind, target, _, _ in rows if kind == "transaction"] == [
        ("transaction", txn_id)
    ]
    for kind, _, path, digest in rows:
        assert (out_dir / path).resolve() == vault_path(
            out_dir.parent / "vault", digest
        )
        assert f'"{path}"' in ledger_text
        if kind == "transaction":
            assert f'document: "{path}"' in ledger_text


def test_vault_clean_and_projection_boundary_guards(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    ext_vault = tmp_path / "external-vault"
    init_project(workspace, entity="alice", vault=str(ext_vault))
    (workspace / "jbt.toml").write_text(
        f'entity = "alice"\nvault = "{ext_vault}"\n'
        '[accounts.checking]\nkind = "checking"\ncurrency = "USD"\n',
        encoding="utf-8",
    )

    digest = store_bytes(ext_vault, b"%PDF-1.4 cert")
    blob = vault_path(ext_vault, digest)
    with pytest.raises(VaultError, match="refusing to clean vault object"):
        clean_archived_source(
            blob,
            vault_dir=ext_vault,
            digest=digest,
            dry_run=False,
            already_in_vault=True,
        )
    assert blob.exists()

    changed = tmp_path / "download.pdf"
    changed.write_bytes(b"%PDF-1.4 next")
    with pytest.raises(VaultError, match="changed original"):
        clean_archived_source(
            changed,
            vault_dir=ext_vault,
            digest=digest,
            dry_run=False,
            already_in_vault=True,
        )
    assert changed.read_bytes() == b"%PDF-1.4 next"

    pdf = tmp_path / "cert.pdf"
    pdf.write_bytes(b"%PDF-1.4 cert")
    blob.unlink()
    blob.symlink_to(pdf)
    with pytest.raises(VaultError, match="must not be a symlink"):
        store_bytes(ext_vault, pdf.read_bytes())
    blob.unlink()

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
    res = build_project(load_project(workspace), as_of=date(2026, 3, 31))
    proj = plan_vault_projection(workspace, res.config, res.sources, res.documents)
    link_target = proj.symlinks["documents/checking/2026-03-31_tax_interest.pdf"]
    assert link_target.is_absolute()

    bad_ws = tmp_path / "bad"
    init_project(bad_ws, entity="alice")
    for directory in ("vault", "inbox"):
        (bad_ws / "jbt.toml").write_text(
            f'entity = "alice"\n{directory} = "out/{directory}"\n', encoding="utf-8"
        )
        bad_res = build_project(load_project(bad_ws), as_of=date(2026, 3, 31))
        with pytest.raises(VaultError, match="cannot reside inside"):
            plan_vault_projection(bad_ws, bad_res.config, (), ())
