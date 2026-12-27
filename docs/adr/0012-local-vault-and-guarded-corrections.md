---
id: 0012
title: "Local Vault Custody, Staged Publication, and Guarded Corrections"
status: accepted
date: 2026-12-24
tags: [custody, publication, corrections, durability]
supersedes: null
superseded_by: null
---

## Context

Original statements and human decisions may be irreplaceable. Generated reports are not: a single user can rerun the build after an interruption. Protect the inputs and publish complete outputs without requiring continuous availability to concurrent readers.

Editing generated ledger or table files loses human decisions on the next rebuild. Storing record-specific overrides inside standing configuration mixes two different lifecycles and forces CLI commands to rewrite hand-maintained policy. At the same time, applying an old override by identifier alone is unsafe: if a re-imported or revised source changes the underlying transaction facts, silently reattaching the prior edit corrupts the record.

## Decision

### Track standing inputs and manual entries in Git-friendly TOML

Standing configuration, policy, and human-authored entries live in human-readable, Git-tracked TOML files:

- `jbt.toml` owns entity metadata, accounts, instruments, opening inventories, booking policies, and sink paths.
- `rules.toml` owns ordered, repeatable classification and enrichment rules.
- `manual.toml` (optional, appended by `jbt add`) owns human-authored transactions for cash or accounts without downloadable feeds.

Git tracks configuration, rules, manual entries, source bindings, corrections, and transfer links as ordinary text diffs rather than introducing a separate compiled-project or generation-manifest layer.

### Preserve raw evidence in a SHA-256 verified vault

Imported sources and attachments are copied byte-for-byte into `vault/<sha256>` using a temporary file, `fsync` and atomic rename. Originals stay in place by default. With `--clean`, first persist the manifest entry, verify the archived bytes, then check that the original still matches before removing it. The project lock does not coordinate with other programs writing to the inbox.

`sources.json` records each archived source's canonical reference, SHA-256 digest, original filename, selected importer, import timestamp, confirmed section-to-account bindings, and masked section hints (never raw account numbers). Every build reads raw bytes from `vault/<sha256>` and verifies the SHA-256 digest before extraction. A missing or corrupt vault object fails the build explicitly rather than silently skipping the source or falling back to surviving files.

### Serialize writes and stage complete outputs

All mutating operations (`import`, `attach`, `add`, `fix`, `link`, `build`) acquire an exclusive advisory lock on `.jbt.lock` so concurrent processes cannot interleave vault updates, file appends, or output publication.

Only a build without blocking findings may publish. Render the tables, document links and optional ledger in a sibling directory. Validate links and the staged ledger before touching `out/`. Move the previous output aside, rename the staged directory into place and discard the previous output. If installation fails, attempt to restore the previous directory and report the failure.

### Record human overrides and document attachments in append-only guarded manifests

Record-targeted human edits and supporting document links live in Git-tracked, append-only JSON files separate from standing policy in `jbt.toml` and `rules.toml`:

- `corrections.json` (`jbt fix`) records category assignments, conserving category splits, payee/narration overrides, and tags for a target `txn_id`.
- `transfers.json` (`jbt link`) records conserving internal cash-transfer links pairing an outgoing `txn_id` and an incoming `txn_id`.
- `documents.json` (`jbt attach`) records supporting documents (`statement`, `receipt`, `invoice`, `tax`, `notice`, `contract`) archived in `vault/<sha256>` and linked to one or more transactions, accounts, or the entity.

Each entry carries a stable ID, human reason, creation timestamp, and an `expected` guard snapshot of the reviewed source-derived facts:

- `date`
- `amount`
- `commodity`
- `description`

Before applying a correction or transfer link during a build, `jbt` checks both that each target `txn_id` resolves in the merged event set and that every guarded field still matches the event's pre-correction facts. If a target is missing, any guarded fact has changed, or conservation no longer holds, the entry is not applied; it is surfaced explicitly as a stale correction or stale transfer for operator review.

## Consequences

- Raw evidence is immutable and tamper-evident on every read, while `out/` can always be deleted and rebuilt deterministically from `vault/` and the Git-tracked inputs.
- Standing policy (`jbt.toml`, `rules.toml`) stays clean and human-edited, while `fix` only appends to `corrections.json`.
- A re-import that alters a transaction's date, amount, commodity, or description never silently inherits an old override; the operator sees the exact stale correction and decides how to resolve it.
- A blocked build or staging failure leaves previous output intact. The two renames are not atomic together: `out/` may briefly disappear, and an interrupted replacement can leave it absent. Read after a successful build; rerun after interruption. Continuous readers would need a different contract.
- Historical comparison and auditability rely on Git history of the text inputs together with the retained `vault/` archive rather than a dedicated descriptor-pinned replay subsystem.

## Alternatives considered

### Edit generated Beancount files directly

Manual edits in `out/ledger.beancount` are overwritten on rebuild and cannot propagate consistently to the analytical Parquet tables.

### Store record-specific overrides inside `jbt.toml` or `rules.toml`

CLI correction commands would have to rewrite hand-maintained configuration files, conflating standing household policy with one-off record decisions and obscuring review history.

### Guard corrections by `txn_id` alone

An importer upgrade, revised statement, or reused provider key can change the facts under an existing identifier. Checking expected source facts (`date`, `amount`, `commodity`, `description`) prevents silent misapplication.

### Retain per-attempt review directories and wheel-pinned replay descriptors

Maintaining immutable attempt directories, sealed review reports, digest-pinned `--attempt` CLI flags, and wheel-pinned replay manifests adds substantial operational ceremony and storage complexity for a single-user local workflow whose inputs are already versioned in Git and verified in `vault/`.

### Write output files directly into `out/`

Updating `out/ledger.beancount` and `out/tables/*.parquet` in place risks exposing truncated files or a ledger that disagrees with the Parquet tables if a build fails mid-write.

## Related

- [Correction identity](0001-correction-identity.md)
- [Canonical economic identity](0008-canonical-economic-identity.md)
- [Architecture](../developer/architecture.md)
- [Target architecture](../design/target-architecture.md)
