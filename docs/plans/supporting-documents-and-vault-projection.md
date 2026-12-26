---
title: Supporting Documents and Unified Vault Projection
date_created: 2026-12-26
---

# Implementation Plan: Supporting Documents and Unified Vault Projection

Add strict, typed custody for non-statement financial evidence (receipts, invoices, tax certificates, PDF statements, notices, contracts) in a Git-tracked `documents.json` manifest backed by the existing `vault/<sha256>` archive, and project **all** archived evidence (`sources.json` and `documents.json`) into a unified, human-navigable symlink tree under `out/documents/`.

Supporting documents are never unattached blobs: every document must substantiate at least one transaction (`txn_id` with an expected-facts guard), account, or entity. Because `out/documents/` is a pure build projection derived from structured metadata, updating slugs, kinds, or Beancount account paths automatically updates the browsable archive and outputs on the next `jbt build`. (Renaming an account's stable `key` in `jbt.toml` is an explicit identity change that surfaces stale account targets in `jbt build` / `jbt review` for deliberate update in `documents.json`.)

## Architecture and design

### 1. Strict separation: `sources.json` vs. `documents.json`

`sources.json` owns **extracted feeds** (files processed by an importer to emit observations). `documents.json` owns **supporting documents** (files archived for custody and auditability without emitting transactions). Both reference immutable byte objects in `vault/<sha256>`.

Keeping `documents.json` separate preserves [ADR 0012](../adr/0012-local-vault-and-guarded-corrections.md)'s pattern (append-only, Git-tracked JSON manifests with expected-facts guards on `txn_id` targets) and keeps `SourceEntry` free of nullable union fields. If a supporting document later gains an importer (e.g. a PDF parser), the exact bytes are already in `vault/<sha256>` and can be bound in `sources.json` without re-acquisition.

### 2. `documents.json` schema and attachment targets

Each entry in `documents.json` has a closed, validated schema:

```json
[
  {
    "id": "doc-0001",
    "sha256": "<64-hex>",
    "original_name": "dentist-receipt.pdf",
    "kind": "receipt",
    "date": "2026-01-14",
    "period": null,
    "slug": "dentist",
    "attached_at": "2026-01-15T09:30:00Z",
    "targets": [
      {
        "type": "transaction",
        "txn_id": "evt:...",
        "expected": {
          "date": "2026-01-14",
          "account": "chase-card",
          "amount": "-120.00",
          "commodity": "USD",
          "description": "BRIGHT SMILE DENTAL"
        }
      }
    ]
  }
]
```

| Field | Contract |
| --- | --- |
| `id` | Stable sequential ID (`doc-0001`, `doc-0002`, ...) matching `corr-0001` / `xfer-0001`. |
| `sha256` | Validated SHA-256 hex digest of the immutable object in `vault/<sha256>`. |
| `original_name` | Original filename; supplies the sanitized file extension (`^[.][a-z0-9]{1,12}$`, lowercased, or empty string if absent/invalid) for projection. |
| `kind` | Closed `DocumentKind` enum: `statement`, `receipt`, `invoice`, `tax`, `notice`, `contract`. |
| `date` | Canonical ISO date (`YYYY-MM-DD`). For a single transaction target, inferred from the target event's effective date if omitted. Required explicitly when attaching to multiple targets at once, or for account/entity targets unless `period` is given (in which case `date` defaults to `period.end`). |
| `period` | Optional `{"start": "YYYY-MM-DD", "end": "YYYY-MM-DD"}` (inclusive civil dates, `start <= end`), primarily for periodic PDF statements or annual tax certificates. |
| `slug` | Optional lowercase kebab-case identifier (`^[a-z0-9]+(?:-[a-z0-9]+)*$`, max 64 chars). For a single-transaction attachment where `--slug` is omitted, derived from sanitized payee/narration; optional for `statement` kind. |
| `targets` | Non-empty list of typed targets: `transaction` (`txn_id` + `expected` guard), `account` (`account` key), or `entity` (record-wide). Reject empty or duplicate `targets`. |

**Transaction target constraints and guard:**

- `--txn` accepts only `EventKind.TRANSACTION` events with at least one `LegKind.POSITION` leg and state != `RETRACTED` (rejecting zero-leg corporate actions and retracted events).
- The `expected` guard records `date`, `account` (the primary position leg's account key), `amount`, `commodity`, and `description`. Guarding `account` prevents a source rebinding from silently moving a receipt to a different account.
- Linked internal transfers are currently two separate events (outgoing and incoming); each side can be attached independently or together via repeated `--txn`.

**Duplicate byte behavior:**

- Re-running `jbt attach` with the same `sha256` and identical `(kind, date, period, slug, targets)` is idempotent (returns the existing `DocumentEntry`).
- Attaching identical bytes in a genuinely different context (e.g. a shared policy/contract PDF or multi-installment invoice attached with a different date or target) creates a distinct `DocumentEntry` referencing the same immutable `vault/<sha256>` blob, matching [target-architecture.md](../design/target-architecture.md)'s rule that a blob identifies bytes rather than an attachment occurrence.

### 3. Vault custody, `--as-of` horizon, and stale-link checks during `jbt build`

Every `jbt build` validates `documents.json`:

1. **Vault integrity:** Calls `read_verified_bytes(vault_dir, doc.sha256)` for every referenced document (regardless of `--as-of`). Missing or corrupt blobs raise `VaultError` and fail the build explicitly, matching `sources.json`.
2. **Horizon filtering (`--as-of`):**
   - Documents with `doc.date > as_of` are out of horizon for that historical build: they are excluded from historical outputs (projection, Beancount, Parquet) and do not produce false stale-target errors.
   - For a document with `doc.date <= as_of`, any `transaction` target whose `expected.date > as_of` is likewise treated as out of horizon rather than missing.
3. **Target validation (in-horizon stale-link detection):**
   - `account` target: `account` key must exist in `jbt.toml`. Otherwise record a `StaleDocument` finding.
   - `transaction` target: `txn_id` must exist in `book.resolution.events`, must be `EventKind.TRANSACTION` with a position leg, must not be `RETRACTED`, and must match `expected` (`date`, `account`, `amount`, `commodity`, `description`). Otherwise record a `StaleDocument` finding.
   - `entity` target: always valid for the current workspace entity.
4. **Blocking policy:** `stale_documents` blocks `BuildResult.ok` (identical to `stale_corrections` and `stale_transfers`) and surfaces in `format_build_summary`, `format_review`, and `--json` outputs.

### 4. Canonical naming and unified `out/documents/` symlink projection

All in-horizon archived files—both extracted feeds from `sources.json` and supporting documents from `documents.json`—are projected into `out/documents/` as **symlinks** to `vault/<sha256>`.

Every target resolves to one safe folder component (`_safe_segment(account_key)` or `_entity`), and every `DocumentEntry` has one canonical filename `<date-or-period>_<kind>[_<slug>]<ext>`, so each `(doc_id, target)` pair maps to **one** deterministic `projected_path`:

| Origin | Derived relative path under `out/documents/` | Example |
| --- | --- | --- |
| `sources.json` (single account) | `<account>/<span-or-date><ext>` | `chase-checking/2026-01-01..2026-01-31.ofx` |
| `sources.json` (2–3 accounts) | `<acc1>+<acc2>/<span-or-date><ext>` | `checking+card/2026-01-01..2026-01-31.ofx` |
| `sources.json` (>3 accounts) | `<importer>/<span-or-date><ext>` | `ofx/2026-01-01..2026-01-31.ofx` |
| `documents.json` (`account` target) | `<account>/<date-or-period>_<kind>[_<slug>]<ext>` | `vanguard/2026-03-31_tax_1099-div.pdf` |
| `documents.json` (`transaction` target) | `<expected.account>/<date-or-period>_<kind>[_<slug>]<ext>` | `chase-card/2026-01-14_receipt_dentist.pdf` |
| `documents.json` (`entity` target) | `_entity/<date-or-period>_<kind>[_<slug>]<ext>` | `_entity/2026-04-15_tax_2025-return.pdf` |

**Multi-target documents:** When a document targets multiple accounts (e.g. a combined Checking+Savings PDF statement, or an invoice paid from two accounts), project one symlink under each distinct target folder pointing to the same `vault/<sha256>` object.

**Collisions, deduplication, and path safety:**

- Sanitize each path segment so it cannot contain `/`, `\`, or `..` (rejecting unsafe segments with `VaultError`). Sanitize extensions to `^[.][a-z0-9]{1,12}$` (empty string if missing or invalid).
- Process all projection candidates in deterministic sorted order. If two entries produce the exact same `(dest_path, sha256)` (e.g. two target transactions in the same account, or a file present in both `sources.json` and `documents.json` with matching path), deduplicate to a single symlink.
- If two **distinct** `sha256` digests claim the same path, disambiguate deterministically with `-<sha256[:6]>`, falling back to `-<sha256[:12]>` and finally `-<sha256>` (full digest) before `<ext>`.
- **Lexical staging safety:** Validate every staged file and symlink destination **lexically** (relative path, no `.` or `..` parts, no duplicate destinations between `files` and `symlinks`, no symlinked parent directories inside staging) rather than calling `.resolve()` on a path that might already be a symlink.
- **Symlink targets and vault boundary:** Reject a configured `vault_dir` that lies inside `root / "out"` (preventing data loss during atomic `out/` replacement). Use relative symlink targets when `vault_dir` is inside `root` (so relocating the workspace preserves links), and `vault_obj.resolve()` when `vault_dir` is outside `root` (e.g. `~/Sync/vault`).
- **Atomic staging:** Extend `publish_outputs_atomic` in [vault.py](../../src/jbt/app/vault.py) to accept `symlinks: Mapping[str, Path] = ()` and an optional `validate_staging: Callable[[Path], None] | None = None` hook invoked after staging all files and symlinks and before the atomic `out/` rename. Verify every staged symlink target exists on disk before swap.

### 5. Sink contracts (Beancount and Parquet)

#### Beancount (`out/ledger.beancount`)

Empirical checks against the installed `beancount` loader established:

- `YYYY-MM-DD document <Account> "documents/..."` checks **filesystem existence** relative to the ledger file, is **permitted after `close`**, and is **rejected before `open`**.
- `document: "documents/..."` transaction metadata and `YYYY-MM-DD custom "document" "documents/..."` both validate cleanly with zero errors.

Therefore, [beancount.py](../../src/jbt/sinks/beancount.py) renders in-horizon documents (respecting `beancount_start`, excluding documents dated before `beancount_start`):

- **Account mapping:** Account-attached documents map to `accounts.<key>.beancount` (the account's primary Beancount path, not `beancount_holdings`). Include document-referenced account paths in `used_accounts` so document-only accounts receive an `open` directive. If a referenced account has no `beancount` path configured, raise `BeancountRenderError` (matching existing account/category behavior).
- **Transaction-attached document:** emit `document: "documents/..."` metadata on the transaction (if multiple documents attach to one transaction, emit `document-1:`, `document-2:`, ... in deterministic `doc.id` order).
- **Account-attached document:** emit `YYYY-MM-DD document <BeancountAccount> "documents/..."` when `doc.date >= account_open_date` (which covers both active and post-close documents). If `doc.date < account_open_date` (e.g. a pre-opening letter when `opened` is explicitly later), emit `YYYY-MM-DD custom "document" <BeancountAccount> "documents/..."`.
- **Entity-attached document:** emit `YYYY-MM-DD custom "document" "documents/_entity/..."`.
- **Validation boundary:** `render_beancount` continues to run in-memory `loader.load_string` (filtering only `DocumentError` when validating without a filesystem root), and `publish_build` runs `loader.load_file(staging / "ledger.beancount")` inside the `validate_staging` hook whenever Beancount output is generated, alongside an independent check that every planned symlink resolves to an existing vault object.

#### Parquet (`out/tables/documents.parquet`)

Add a 9th table (`tables/documents.parquet`) in [parquet.py](../../src/jbt/sinks/parquet.py) with one row per `(doc_id, target)` pair (in-horizon documents only):
`entity_id`, `doc_id`, `sha256`, `kind`, `doc_date`, `period_start`, `period_end`, `slug`, `target_type`, `target_id`, `projected_path`, `original_name`.

Because each target maps to a single folder and each `DocumentEntry` has a single canonical filename, `projected_path` is strictly 1-to-1 per `(doc_id, target)` row.

### 6. CLI workflow (`jbt attach`) and cleanup safety

Add a dedicated `jbt attach <file>` command (keeping `jbt import` focused on automatic batch ingestion):

```bash
jbt attach receipt.pdf --txn a1b2c3d4 --kind receipt --slug dentist --clean
jbt attach 1099.pdf --account vanguard --date 2026-03-31 --kind tax --slug 1099-div --clean
jbt attach jan.pdf --account checking --period 2026-01-01..2026-01-31 --kind statement --clean
jbt attach return.pdf --entity --date 2026-04-15 --kind tax --slug 2025-return --clean
```

- Repeatable `--txn` and `--account` options plus `--entity` flag; require at least one target.
- Supports `--dry-run` (previews canonical projected path and target guard without writing) and `--clean` (deletes original only after verified `vault/<sha256>` custody and committed `documents.json`).
- **Vault-object cleanup guard:** Both `jbt attach --clean` and `jbt import --clean` refuse to unlink any source path that resolves inside `config.vault_dir.resolve()`, preventing accidental deletion of an archived vault blob.
- Acquires `project_lock(root)` for all mutations.

## Tasks

### Slice 1: `documents.json` custody, `jbt attach`, and build/review checks

1. Create `src/jbt/app/documents.py`: `DocumentKind`, `DocumentTarget`, `DocumentEntry`, `StaleDocument`, `DocumentError`, `load_documents`, `save_documents`, `next_document_id`, `sanitize_slug`, `validate_documents` (reusing `snapshot_expected` / guard comparison from [corrections.py](../../src/jbt/app/corrections.py)).
2. Add `attach_document` orchestration in [workflows.py](../../src/jbt/app/workflows.py) (lock, verify target via `run_build` when `--txn` is used, store bytes in `vault/<sha256>`, commit `documents.json`, optional verified `--clean`).
3. Wire `documents.json` vault verification and `stale_documents` into [build.py](../../src/jbt/app/build.py) (`BuildResult.documents`, `BuildResult.stale_documents`, `BuildResult.ok`) and [formatters.py](../../src/jbt/app/formatters.py).
4. Add `jbt attach` command to [cli.py](../../src/jbt/app/cli.py).
5. Add focused contract tests in `tests/jbt/app/test_documents.py` covering attachment to `--txn`/`--account`/`--entity`, guard staleness on modified/retracted transactions, corrupt/missing vault blob failure, idempotency, and `--dry-run`/`--clean`.

### Slice 2: Unified `out/documents/` symlink projection and sink integration

1. Extend `publish_outputs_atomic` in [vault.py](../../src/jbt/app/vault.py) to stage symlinks atomically with `_safe_staging_path` validation and optional pre-swap callback for `loader.load_file` validation.
2. Add deterministic projection planner (`plan_vault_projection`) in `src/jbt/app/documents.py` covering both `sources.json` and `documents.json` (including collision disambiguation and multi-target projection).
3. Update [beancount.py](../../src/jbt/sinks/beancount.py) to render `document:` transaction metadata, `document` directives for account docs, and `custom "document"` for entity/pre-open docs; validate staged `ledger.beancount` via `loader.load_file` in `publish_build`.
4. Add `tables/documents.parquet` to [parquet.py](../../src/jbt/sinks/parquet.py).
5. Update [docs/user/quickstart.md](../user/quickstart.md), [docs/adr/0012-local-vault-and-guarded-corrections.md](../adr/0012-local-vault-and-guarded-corrections.md), [docs/design/analysis-boundary.md](../design/analysis-boundary.md), and [docs/developer/deferred-scope.md](../developer/deferred-scope.md).
6. Add focused tests for unified `out/documents/` symlink resolution, Beancount `load_file` validation (active, post-close, pre-open, entity, and transaction metadata), and DuckDB querying of `documents.parquet`.

## Verification

- `uv run --locked pytest -q tests/jbt/app/` (and full `uv run --locked pytest -q` at slice completion)
- `uv run --locked prek run -a` (`ruff format`, `ruff check`, `ty`, `Bandit`, `cspell`, `uv-lock`, secrets)
- Verify `out/documents/` symlinks resolve cleanly for both in-workspace `vault/` and external `vault = "~/..."`
- Verify Beancount `loader.load_file` passes with zero errors on staged `out/ledger.beancount` containing account `document` directives, transaction `document:` metadata, and entity `custom "document"` directives
