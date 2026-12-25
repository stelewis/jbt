"""Workspace workflow orchestration without CLI transport coupling."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from jbt.app.build import BuildResult, run_build
from jbt.app.config import (
    CONFIG_FILENAME,
    ConfigError,
    ProjectConfig,
    load_config,
    starter_config,
)
from jbt.app.corrections import (
    CORRECTIONS_FILENAME,
    Correction,
    CorrectionError,
    SplitItem,
    append_correction,
    load_corrections,
    next_correction_id,
    snapshot_expected,
    validate_splits,
)
from jbt.app.extract import extract_bytes, resolve_importer
from jbt.app.manual import (
    ManualTransaction,
    append_manual_transaction,
    build_manual_event,
    load_manual_transactions,
)
from jbt.app.rules import RULES_FILENAME, starter_rules
from jbt.app.transfers import (
    TransferLink,
    append_transfer,
    load_transfers,
    next_transfer_id,
    validate_transfer_pair,
)
from jbt.app.vault import (
    SOURCES_FILENAME,
    SourceEntry,
    VaultError,
    detect_importer,
    load_sources,
    now_utc_iso,
    project_lock,
    publish_outputs_atomic,
    remembered_bindings,
    resolve_vault_dir,
    save_sources,
    store_bytes,
    write_text_atomic,
)
from jbt.domain.inventory import MeasurementKind
from jbt.domain.quantity import EventState
from jbt.observations.model import BalanceAssertion, Transaction

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import date
    from pathlib import Path

    from jbt.model.events import Event
    from jbt.observations.model import Extraction

type BindPrompter = Callable[[int, str, str, tuple[str, ...]], str | None]

_GITIGNORE_FILENAME = ".gitignore"
_STARTER_GITIGNORE = "vault/\nout/\n.jbt.lock\n.out-staging-*\n.out-previous\n"


def init_project(
    root: Path,
    *,
    entity: str = "personal",
    vault_dir: Path | None = None,
) -> None:
    """Create a starter jbt workspace with config, rules, .gitignore, and vault."""
    starter = starter_config(entity)
    root.mkdir(parents=True, exist_ok=True)
    config_path = root / CONFIG_FILENAME
    if config_path.exists():
        message = f"{config_path} already exists"
        raise ConfigError(message)
    resolve_vault_dir(root, vault_dir).mkdir(parents=True, exist_ok=True)
    write_text_atomic(config_path, starter)
    write_text_atomic(root / RULES_FILENAME, starter_rules())
    write_text_atomic(root / SOURCES_FILENAME, "[]\n")
    write_text_atomic(root / CORRECTIONS_FILENAME, "[]\n")
    gitignore_path = root / _GITIGNORE_FILENAME
    if not gitignore_path.exists():
        write_text_atomic(gitignore_path, _STARTER_GITIGNORE)


def _resolve_section_target(
    index: int,
    sec_id: str,
    provider_id: str,
    provided: Mapping[str, str | None],
    remembered: Mapping[str, str | None],
) -> tuple[bool, str | None]:
    if sec_id in provided:
        return True, provided[sec_id]
    if str(index) in provided:
        return True, provided[str(index)]
    if provider_id in remembered:
        return True, remembered[provider_id]
    return False, None


def _bind_sections(
    ext: Extraction,
    *,
    config: ProjectConfig,
    provided: Mapping[str, str | None],
    remembered: Mapping[str, str | None],
    existing_bindings: Mapping[str, str | None] | None = None,
    prompter: BindPrompter | None = None,
) -> tuple[dict[str, str | None], dict[str, str], list[str]]:
    known_accounts = config.account_map()
    account_keys = tuple(sorted(known_accounts))
    bindings: dict[str, str | None] = {}
    section_ids: dict[str, str] = {}
    notes: list[str] = []
    single_default = (
        config.accounts[0].key
        if len(ext.sections) == 1 and len(config.accounts) == 1
        else None
    )

    for index, section in enumerate(ext.sections, start=1):
        sec_id = section.ref.section_id
        provider_id = section.ref.account or sec_id
        section_ids[sec_id] = provider_id
        matched, target = _resolve_section_target(
            index, sec_id, provider_id, provided, remembered
        )
        if not matched and existing_bindings and sec_id in existing_bindings:
            matched, target = True, existing_bindings[sec_id]
        if not matched and single_default is not None:
            matched, target = True, single_default
        if not matched and prompter is not None and account_keys:
            target = prompter(index, sec_id, provider_id, account_keys)
            matched = True

        if matched:
            if target is not None and target not in known_accounts:
                message = (
                    f"unknown account {target!r} for section {sec_id}; "
                    f"declared accounts: {', '.join(account_keys)}"
                )
                raise ConfigError(message)
            bindings[sec_id] = target

        txn_count = sum(
            1
            for r in ext.records
            if r.section.section_id == sec_id and isinstance(r.payload, Transaction)
        )
        bal_count = sum(
            1
            for r in ext.records
            if r.section.section_id == sec_id
            and isinstance(r.payload, BalanceAssertion)
        )
        status = (
            f"-> {target}"
            if matched and target is not None
            else "-> ignored"
            if matched
            else "UNBOUND (pass --bind)"
        )
        notes.append(
            f"  section {index} ({sec_id}, account={provider_id}): "
            f"{txn_count} txns, {bal_count} balances {status}"
        )
    return bindings, section_ids, notes


def import_file(
    root: Path,
    source_path: Path,
    *,
    importer: str | None = None,
    scope: str | None = None,
    reference: str | None = None,
    bindings: Mapping[str, str | None] | None = None,
    prompter: BindPrompter | None = None,
    vault_dir: Path | None = None,
) -> tuple[SourceEntry, list[str]]:
    """Archive a raw file, extract it, and apply remembered or explicit bindings."""
    config = load_config(root)
    with source_path.open("rb") as handle:
        head = handle.read(2048)
    resolved_importer = importer or detect_importer(source_path, head)
    if resolved_importer is None:
        message = (
            f"could not auto-detect importer for {source_path.name}; "
            "pass --importer (ofx, ibkr-flex, fidelity-history, vanguard-history)"
        )
        raise VaultError(message)
    max_bytes = resolve_importer(resolved_importer).maximum_bytes
    if source_path.stat().st_size > max_bytes:
        message = (
            f"{source_path.name} exceeds {resolved_importer} maximum size "
            f"({max_bytes} bytes)"
        )
        raise VaultError(message)
    data = source_path.read_bytes()
    resolved_scope = scope or resolved_importer
    resolved_ref = reference or source_path.stem
    provided = bindings or {}

    with project_lock(root):
        entries = load_sources(root)
        digest = store_bytes(root, data, vault_dir=vault_dir)
        for idx, existing in enumerate(entries):
            if existing.reference == resolved_ref and existing.sha256 != digest:
                message = (
                    f"reference {resolved_ref!r} already exists with different bytes; "
                    "pass a new --reference"
                )
                raise VaultError(message)
            if existing.sha256 == digest:
                if not provided:
                    return existing, [f"already imported as {existing.reference!r}"]
                extracted = extract_bytes(
                    data,
                    importer_name=existing.importer or resolved_importer,
                )
                updated_bindings, section_ids, notes = _bind_sections(
                    extracted,
                    config=config,
                    provided=provided,
                    remembered=remembered_bindings(
                        entries, scope=existing.scope or resolved_scope
                    ),
                    existing_bindings=existing.bindings,
                    prompter=prompter,
                )
                updated = replace(
                    existing, bindings=updated_bindings, section_ids=section_ids
                )
                new_entries = (*entries[:idx], updated, *entries[idx + 1 :])
                save_sources(root, new_entries)
                return updated, notes

        extracted = extract_bytes(
            data,
            importer_name=resolved_importer,
        )
        resolved_bindings, section_ids, notes = _bind_sections(
            extracted,
            config=config,
            provided=provided,
            remembered=remembered_bindings(entries, scope=resolved_scope),
            prompter=prompter,
        )
        entry = SourceEntry(
            reference=resolved_ref,
            sha256=digest,
            original_name=source_path.name,
            importer=resolved_importer,
            scope=resolved_scope,
            imported_at=now_utc_iso(),
            bindings=resolved_bindings,
            section_ids=section_ids,
        )
        save_sources(root, (*entries, entry))
        return entry, notes


def find_event(result: BuildResult, txn_id: str) -> Event:
    """Resolve an exact or unambiguous suffix transaction ID in a BuildResult."""
    matches = [
        e
        for e in result.book.resolution.events
        if e.identity.value == txn_id or e.identity.value.endswith(txn_id)
    ]
    if not matches:
        message = f"transaction {txn_id!r} not found in current build"
        raise ValueError(message)
    if len(matches) > 1:
        message = f"ambiguous transaction id {txn_id!r}; pass the full id"
        raise ValueError(message)
    return matches[0]


def fix_transaction(  # noqa: PLR0913
    root: Path,
    txn_id: str,
    *,
    category: str | None = None,
    payee: str | None = None,
    narration: str | None = None,
    splits: tuple[SplitItem, ...] = (),
    reason: str = "manual correction",
    as_of: date | None = None,
    vault_dir: Path | None = None,
) -> Correction:
    """Append a guarded correction targeting a resolved transaction ID."""
    if category is None and payee is None and narration is None and not splits:
        message = "specify at least one of --category, --payee, --narration, or --split"
        raise ValueError(message)
    if category is not None and splits:
        message = "specify either --category or --split, not both"
        raise ValueError(message)
    with project_lock(root):
        result = run_build(root, as_of=as_of, vault_dir=vault_dir)
        known_cats = result.config.category_map()
        if category is not None and category not in known_cats:
            message = f"unknown category {category!r}; declare it in {CONFIG_FILENAME}"
            raise ConfigError(message)
        target = find_event(result, txn_id)
        if target.state == EventState.RETRACTED:
            message = f"cannot fix retracted transaction {target.identity.value}"
            raise CorrectionError(message)
        if splits:
            for sp in splits:
                if sp.category not in known_cats:
                    message = (
                        f"unknown category {sp.category!r}; "
                        f"declare it in {CONFIG_FILENAME}"
                    )
                    raise ConfigError(message)
            validate_splits(target, splits)
        existing = load_corrections(root)
        correction = Correction(
            id=next_correction_id(existing),
            txn_id=target.identity.value,
            reason=reason,
            created_at=now_utc_iso(),
            expected=snapshot_expected(target),
            category=category,
            payee=payee,
            narration=narration,
            splits=splits,
        )
        append_correction(root, correction)
        return correction


def link_transfer(
    root: Path,
    outgoing_id: str,
    incoming_id: str,
    *,
    reason: str = "internal transfer",
    as_of: date | None = None,
    vault_dir: Path | None = None,
) -> TransferLink:
    """Link an outgoing and incoming transaction as a conserving internal transfer."""
    with project_lock(root):
        result = run_build(root, as_of=as_of, vault_dir=vault_dir)
        out_event = find_event(result, outgoing_id)
        in_event = find_event(result, incoming_id)
        cost_instruments = frozenset(
            inst.key
            for inst in result.config.instruments
            if inst.measurement == MeasurementKind.COST
        )
        validate_transfer_pair(out_event, in_event, cost_instruments=cost_instruments)
        existing = load_transfers(root)
        link = TransferLink(
            id=next_transfer_id(existing),
            outgoing_txn_id=out_event.identity.value,
            incoming_txn_id=in_event.identity.value,
            reason=reason,
            created_at=now_utc_iso(),
            expected_outgoing=snapshot_expected(out_event),
            expected_incoming=snapshot_expected(in_event),
        )
        append_transfer(root, link)
        return link


def add_manual_transaction(
    root: Path,
    item: ManualTransaction,
) -> ManualTransaction:
    """Validate and atomically append a manual transaction under project lock."""
    with project_lock(root):
        config = load_config(root)
        existing = load_manual_transactions(root)
        existing_ids = {entry.id for entry in existing}
        resolved_id = item.id or f"manual-{len(existing) + 1:04d}"
        if resolved_id in existing_ids:
            message = f"duplicate manual transaction id {resolved_id!r}"
            raise ConfigError(message)
        resolved = replace(item, id=resolved_id)
        build_manual_event(config, resolved)
        append_manual_transaction(root, resolved)
        return resolved


def publish_build(
    root: Path,
    result: BuildResult,
    *,
    beancount: bool | None = None,
) -> Path:
    """Write Parquet tables and optional Beancount ledger atomically to out/."""
    # Defer sink imports so non-publishing commands avoid pyarrow startup cost.
    from jbt.sinks.beancount import render_beancount  # noqa: PLC0415
    from jbt.sinks.parquet import render_parquet_tables  # noqa: PLC0415

    files = render_parquet_tables(result)
    has_bc_paths = bool(result.config.accounts) and all(
        acc.beancount is not None for acc in result.config.accounts
    )
    should_render = (
        beancount
        if beancount is not None
        else (has_bc_paths and result.ok and not result.uncategorized)
    )
    if should_render:
        files["ledger.beancount"] = render_beancount(result).encode("utf-8")
    return publish_outputs_atomic(root, files)
